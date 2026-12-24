import re
from functools import wraps
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import hashlib
import os
import secrets

from flask import Flask, flash, redirect, render_template, request, url_for, abort, session, Response
from sqlalchemy import create_engine, func, or_
from sqlalchemy.orm import sessionmaker

from dca_rebuild.config import DATABASE_URL
from dca_rebuild.category_metadata import get_category_meta
from dca_rebuild.nomination_service import add_nomination
from dca_rebuild.models import (
    Base,
    DCACategory,
    DCACategorySuggestionSubmission,
    DCANewCategorySuggestion,
    DCANewCategoryVote,
    DCACategoryBallot,
    DCAReturnCategoryVote,
    DCAEdition,
    LFAArchiveSubmission,
    LFARecord,
    BetaFeatureFlag,
    BetaFeedback,
    BetaChangelog,
    NewsletterSubscriber,
    DCACategoryDraftSelection,
    DCANominee,
    DCANominationSubmission,
    DCANominationContact,
    LedgerPageView,
    VaultBattleOutcome, VaultBattleOutcomeHistory, VaultBattleVote,
)
from dca_rebuild.models import LedgerEra
from dca_rebuild.lfa_2026_data import LFA_2026_WINNERS
from dca_rebuild.traffic_classification import classify_traffic
from dca_rebuild.email_verification import verified_nominator_hash
from dca_rebuild.analytics_engagement import VaultPageEngagement, VaultAnalyticsIdentityLink
from dca_rebuild.visitor_directory import VisitorNumber, ensure_number, display_number, mark_authenticated, clear_authenticated
from dca_rebuild.visitor_actions import VisitorAction, DailyTrafficAggregate
from dca_rebuild.request_policy import CrawlerDailyCount, record_crawler, install_request_policy

app = Flask(__name__)
app.secret_key = (
    os.environ.get("DCA_SECRET_KEY")
    or os.environ.get("SECRET_KEY")
    or "local-dev-secret"
)

engine = create_engine(DATABASE_URL)
VisitorNumber.__table__.create(bind=engine, checkfirst=True)
VisitorAction.__table__.create(bind=engine, checkfirst=True)
DailyTrafficAggregate.__table__.create(bind=engine, checkfirst=True)
install_request_policy(app)


@app.context_processor
def ledger_template_globals():
    if session.get("ledger_admin_authenticated"):
        if "dca_moderation_csrf" not in session:
            session["dca_moderation_csrf"] = secrets.token_urlsafe(32)
    from dca_rebuild.email_verification import verification_enabled
    return {
        "vault_email_verification_available": verification_enabled() and "dca_verify_email" in app.view_functions,
        "current_year": datetime.utcnow().year,
        "dca_moderation_csrf": session.get(
            "dca_moderation_csrf", ""
        ),
    }

Base.metadata.create_all(engine)


def ensure_ledger_traffic_columns():
    """Preserve all existing analytics rows, marking historical source unknown."""
    from sqlalchemy import inspect, text as sql_text

    table = "ledger_page_views"
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns(table)}
    with engine.begin() as connection:
        if "traffic_type" not in existing:
            connection.execute(sql_text(
                "ALTER TABLE ledger_page_views ADD COLUMN traffic_type "
                "VARCHAR(24) NOT NULL DEFAULT 'unclassified'"
            ))
        if "traffic_source" not in existing:
            connection.execute(sql_text(
                "ALTER TABLE ledger_page_views ADD COLUMN traffic_source VARCHAR(100)"
            ))
        connection.execute(sql_text(
            "CREATE INDEX IF NOT EXISTS ix_lpv_traffic_type_viewed_at "
            "ON ledger_page_views (traffic_type, viewed_at)"
        ))


ensure_ledger_traffic_columns()

# Existing production databases predate the private nomination-email field.
# Add only the nullable column; never recreate, drop, or rewrite entries.
def ensure_dca_nomination_email_column():
    from sqlalchemy import inspect, text as sql_text

    table_name = DCANominationSubmission.__tablename__
    inspector = inspect(engine)
    if table_name not in inspector.get_table_names():
        return
    existing = {col["name"] for col in inspector.get_columns(table_name)}
    if "submitter_email" not in existing:
        with engine.begin() as connection:
            connection.execute(sql_text(
                f'ALTER TABLE "{table_name}" ADD COLUMN submitter_email VARCHAR(320)'
            ))


ensure_dca_nomination_email_column()

# Existing databases need additive columns; create_all does not alter existing
# tables. Keep one-off gatherings intact and safely default them to "none".
def ensure_vault_gathering_recurrence_columns():
    from sqlalchemy import inspect, text as sql_text
    table = "vault_gathering_submissions"
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns(table)}
    additions = (
        ("recurrence_rule", "VARCHAR(16) NOT NULL DEFAULT 'none'"),
        ("recurrence_weekdays", "VARCHAR(32)"),
        ("recurrence_until", "VARCHAR(10)"),
    )
    with engine.begin() as connection:
        for column, definition in additions:
            if column not in existing:
                connection.execute(sql_text(
                    f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}'
                ))


ensure_vault_gathering_recurrence_columns()
SessionLocal = sessionmaker(bind=engine)



@app.route("/privacy/analytics", methods=["GET", "POST"])
def analytics_preferences():
    """A public opt-in page. Email submitted for awards/newsletters is NOT consent."""
    import hmac
    from flask import make_response
    from dca_rebuild.email_verification import verified_nominator_hash
    token = session.setdefault("lfv_privacy_form_token", secrets.token_urlsafe(24))
    visitor_id = request.cookies.get("lf_ledger_visitor", "")
    valid_id = len(visitor_id) == 32 and all(c in "0123456789abcdef" for c in visitor_id)
    verified_hash = verified_nominator_hash()
    with SessionLocal() as db:
        link = db.get(VaultAnalyticsIdentityLink,visitor_id) if valid_id else None
    if request.method == "POST":
        if not hmac.compare_digest(token,request.form.get("csrf_token","")):
            abort(400)
        action=request.form.get("action")
        if action in ("shared","personal"):
            from flask import make_response
            response=make_response(redirect(url_for("analytics_preferences"),code=303))
            if action=="shared":
                response.set_cookie("lfv_shared_browser","1",max_age=365*86400,secure=request.is_secure,httponly=True,samesite="Lax",path="/")
                for cookie in ("lf_ledger_visitor","lf_visitor_id","lfv_engagement_consent","lfv_engagement_token"):
                    response.delete_cookie(cookie,path="/")
                session.pop("ledger_analytics_visitor_id",None)
                session.pop("lfv_engagement_token",None)
            else:
                response.delete_cookie("lfv_shared_browser",path="/")
            return response
        if request.cookies.get("lfv_shared_browser") == "1" or action not in ("enable","disable") or not valid_id:
            abort(400)
        response=make_response(redirect(url_for("analytics_preferences"),code=303))
        if action == "disable":
            with SessionLocal.begin() as db:
                db.query(VaultPageEngagement).filter_by(visitor_id=visitor_id).delete()
                db.query(VaultAnalyticsIdentityLink).filter_by(visitor_id=visitor_id).delete()
            session.pop("lfv_engagement_token",None)
            response.delete_cookie("lfv_engagement_consent",path="/")
            response.delete_cookie("lfv_engagement_token",path="/")
        else:
            if request.form.get("agree") != "yes":
                abort(400)
            wants_link=request.form.get("link_email")=="yes"
            if wants_link and not verified_hash:
                abort(403)
            with SessionLocal.begin() as db:
                if wants_link:
                    if not db.get(DCANominationContact,verified_hash):
                        abort(403)
                    existing=db.get(VaultAnalyticsIdentityLink,visitor_id)
                    if existing:
                        existing.submitter_hash=verified_hash
                        existing.linked_at=datetime.utcnow()
                    else:
                        db.add(VaultAnalyticsIdentityLink(
                            visitor_id=visitor_id,submitter_hash=verified_hash))
                else:
                    db.query(VaultAnalyticsIdentityLink).filter_by(visitor_id=visitor_id).delete()
            session.permanent=True
            beacon_token=session.setdefault("lfv_engagement_token",secrets.token_urlsafe(24))
            for key,value in (
                ("lfv_engagement_consent","1"),
                ("lfv_engagement_token",beacon_token),
            ):
                response.set_cookie(key,value,max_age=30*86400,
                    secure=request.is_secure,httponly=False,samesite="Lax",path="/")
        response.headers["Cache-Control"]="no-store"
        return response
    response=make_response(render_template("analytics_preferences.html",
        csrf_token=token,
        shared_browser=request.cookies.get("lfv_shared_browser")=="1",
        opted_in=request.cookies.get("lfv_engagement_consent")=="1",
        email_verified=bool(verified_hash),
        email_linked=bool(link and verified_hash and
                          link.submitter_hash==verified_hash)))
    response.headers["Cache-Control"]="no-store"
    return response


@app.post("/analytics/engagement")
def analytics_engagement():
    """Track only a voluntary browser's visible and focused active seconds."""
    import hmac
    from urllib.parse import urlparse
    if request.cookies.get("lfv_engagement_consent")!="1":
        abort(403)
    expected=session.get("lfv_engagement_token") or ""
    if not expected or not hmac.compare_digest(expected,request.form.get("token","")):
        abort(403)
    origin=request.headers.get("Origin")
    if origin and urlparse(origin).netloc != request.host:
        abort(403)
    if request.content_length and request.content_length>4096:
        abort(413)
    kind,_=classify_traffic(request.headers.get("User-Agent"))
    if kind!="human":
        abort(403)
    visitor=request.cookies.get("lf_ledger_visitor","")
    instance=request.form.get("instance","")
    path=request.form.get("path","")
    if (len(visitor)!=32 or len(instance)!=32
       or any(ch not in "0123456789abcdef" for ch in visitor+instance)
       or not path.startswith("/") or len(path)>500
       or path.startswith(("/admin","/analytics","/privacy"))):
        abort(400)
    try:
        seconds=int(request.form.get("seconds",""))
    except ValueError:
        abort(400)
    if not 1<=seconds<=14400:
        abort(400)
    now=datetime.utcnow()
    with SessionLocal.begin() as db:
        existing=db.query(VaultPageEngagement).filter_by(page_instance=instance).first()
        if existing:
            if existing.visitor_id!=visitor or existing.path!=path:
                abort(409)
            existing.active_seconds=max(existing.active_seconds,seconds)
            existing.updated_at=now
        else:
            db.add(VaultPageEngagement(
                visitor_id=visitor,page_instance=instance,path=path,
                active_seconds=seconds,created_at=now,updated_at=now))
        db.query(VaultPageEngagement).filter(
            VaultPageEngagement.created_at<now-timedelta(days=180)
        ).delete(synchronize_session=False)
    return ("",204)


# Public analytics only. Browser-session identifier, not a user identity.
LEDGER_ANALYTICS_SESSION_KEY = "ledger_analytics_visitor_id"


@app.after_request
def record_ledger_page_view(response):
    if request.method != "GET" or response.status_code != 200:
        return response

    if request.path.startswith((
        "/admin", "/static", "/health", "/favicon", "/editorial-share", "/analytics", "/privacy"
    )):
        return response

    if "text/html" not in response.content_type.lower():
        return response

    if request.headers.get("Sec-Purpose") == "prefetch":
        return response

    traffic_type, traffic_source = classify_traffic(
        request.headers.get("User-Agent"),
        is_admin=bool(session.get("ledger_admin_authenticated")),
    )

    if traffic_type != "human" or request.cookies.get("lfv_shared_browser") == "1":
        return response
    else:
        # First-party browser identity survives new Flask sessions.
        visitor_id = request.cookies.get("lf_ledger_visitor", "")
        valid = len(visitor_id) == 32 and all(c in "0123456789abcdef" for c in visitor_id)
        if not valid:
            visitor_id = session.get(LEDGER_ANALYTICS_SESSION_KEY, "")
            valid = len(visitor_id) == 32 and all(c in "0123456789abcdef" for c in visitor_id)
        if not valid:
            visitor_id = secrets.token_hex(16)
        if session.get(LEDGER_ANALYTICS_SESSION_KEY) != visitor_id:
            session[LEDGER_ANALYTICS_SESSION_KEY] = visitor_id
        if request.cookies.get("lf_ledger_visitor") != visitor_id:
            response.set_cookie(
                "lf_ledger_visitor", visitor_id, max_age=365 * 24 * 60 * 60,
                secure=request.is_secure, httponly=True, samesite="Lax", path="/",
            )

    db = SessionLocal()
    try:
        now = datetime.utcnow()
        previous = (
            db.query(LedgerPageView)
            .filter_by(visitor_id=visitor_id, traffic_type=traffic_type)
            .order_by(LedgerPageView.viewed_at.desc())
            .first()
        )

        new_visit = (
            previous is None
            or now - previous.viewed_at >= timedelta(minutes=30)
        )

        number = ensure_number(db, visitor_id)
        if request.cookies.get("lfv_engagement_consent") == "1" and db.get(VaultAnalyticsIdentityLink, visitor_id) and verified_nominator_hash():
            mark_authenticated(db, visitor_id)
        # Ignore immediate reloads of the same page.
        recent = db.query(LedgerPageView).filter_by(visitor_id=visitor_id, path=request.path[:500], traffic_type=traffic_type).order_by(LedgerPageView.viewed_at.desc()).first()
        if recent and now - recent.viewed_at < timedelta(seconds=30):
            db.commit()
            return response
        db.add(LedgerPageView(
            visitor_id=visitor_id,
            path=request.path[:500],
            viewed_at=now,
            is_new_visit=new_visit,
            traffic_type=traffic_type,
            traffic_source=traffic_source,
        ))
        db.commit()
    except Exception:
        db.rollback()
        app.logger.exception("Public analytics recording failed")
    finally:
        db.close()

    return response



def private_hash(value):
    salt = (
        os.environ.get("DCA_HASH_SALT")
        or os.environ.get("SECRET_KEY")
        or "local-dev-salt"
    )
    return hashlib.sha256(f"{salt}:{value}".encode()).hexdigest()


def client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or ""


def latest_dca_nominations(limit=6):
    """Latest public-facing 2026 submission activity, both Top 25 and write-ins.

    Show the nominee and category only. No voter email, hash or submitted
    justification leaves the private nomination ledger.
    """
    from dca_rebuild.phase9e import CategoryStage9E, writein_category_label
    with SessionLocal() as db:
        edition = db.query(DCAEdition).filter_by(year=2026).first()
        if not edition:
            return []
        rows = (
            db.query(DCANominationSubmission, DCANominee, DCACategory)
            .join(DCANominee, DCANominationSubmission.nominee_id == DCANominee.id)
            .join(DCACategory, DCANominee.category_id == DCACategory.id)
            .join(CategoryStage9E,
                  (CategoryStage9E.category_id == DCACategory.id)
                  & (CategoryStage9E.edition_id == edition.id))
            .filter(
                DCANominationSubmission.edition_id == edition.id,
                DCANominee.moderation_status.in_(("pending", "approved")),
                CategoryStage9E.stage.in_(("top25", "write_in", "qualified")),
            )
            .order_by(
                DCANominationSubmission.submitted_at.desc(),
                DCANominationSubmission.id.desc(),
            )
            .limit(limit)
            .all()
        )
        return [
            dict(category=writein_category_label(category.name),
                 nominee=nominee.name)
            for submission, nominee, category in rows
        ]


@app.route("/")
def index():
    return render_template(
        "ledger_home.html",
        home_lfa_2026_winners=_lfa_2026_results(),
        home_dca_latest_nominations=latest_dca_nominations(),
    )


# ============================================================
# LITEFEET LEDGER — DCA RETURNING VOTER
# ============================================================

DCA_VOTER_SESSION_KEY = "dca_round1_last_submission_id"
DCA_ROUND_COOLDOWN_HOURS = 24


def dca_round1_remaining_seconds(submission):
    if not submission or not submission.submitted_at:
        return 0

    created_at = submission.submitted_at

    if created_at.tzinfo is not None:
        created_at = created_at.replace(tzinfo=None)

    unlock_at = created_at + timedelta(
        hours=DCA_ROUND_COOLDOWN_HOURS
    )

    return max(
        0,
        int(
            (
                unlock_at - datetime.utcnow()
            ).total_seconds()
        ),
    )


def dca_round1_session_submission(db):
    submission_id = session.get(
        DCA_VOTER_SESSION_KEY
    )

    if not submission_id:
        return None

    try:
        submission_id = int(submission_id)
    except (TypeError, ValueError):
        session.pop(
            DCA_VOTER_SESSION_KEY,
            None
        )
        return None

    submission = db.get(
        DCACategorySuggestionSubmission,
        submission_id,
    )

    if not submission:
        session.pop(
            DCA_VOTER_SESSION_KEY,
            None
        )
        return None

    if dca_round1_remaining_seconds(
        submission
    ) <= 0:
        session.pop(
            DCA_VOTER_SESSION_KEY,
            None
        )
        return None

    return submission



# ============================================================
# LITEFEET LEDGER — DCA EMAIL ELIGIBILITY
# ============================================================

DCA_EMAIL_SESSION_KEY = "dca_round1_verified_email"


@app.route(
    "/awards/dancers-choice/category-suggestions/check-email",
    methods=["POST"],
)
def dca_round1_check_email():
    email = (
        request.form.get("email") or ""
    ).strip().lower()

    if not email or "@" not in email:
        flash("Enter a valid email address.")

        return redirect(
            url_for("round1")
        )

    db = SessionLocal()

    try:
        current = (
            db.query(DCAEdition)
            .filter_by(year=2026)
            .first()
        )

        if not current:
            abort(404)

        now = datetime.utcnow()
        email_hash = private_hash(email)

        last = (
            db.query(DCACategorySuggestionSubmission)
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == current.id,
                DCACategorySuggestionSubmission.email_hash
                == email_hash,
            )
            .order_by(
                DCACategorySuggestionSubmission
                .submitted_at.desc()
            )
            .first()
        )

        if (
            last
            and now
            < last.submitted_at
            + timedelta(
                hours=DCA_ROUND_COOLDOWN_HOURS
            )
        ):
            session[
                DCA_VOTER_SESSION_KEY
            ] = last.id

            session.pop(
                DCA_EMAIL_SESSION_KEY,
                None,
            )

            return redirect(
                url_for("round1")
            )

        session.pop(
            DCA_VOTER_SESSION_KEY,
            None,
        )

        session[
            DCA_EMAIL_SESSION_KEY
        ] = email

        return redirect(
            url_for("round1")
        )

    finally:
        db.close()


DCA_CATEGORY_DEADLINE = datetime(
    2026, 11, 1, 0, 0,
    tzinfo=ZoneInfo("America/New_York"),
)


def dca_categories_closed():
    return datetime.now(ZoneInfo("America/New_York")) >= DCA_CATEGORY_DEADLINE




def dca_new_category_groups(db, edition_id):
    """Visible suggestions grouped by normalized name and admin merges.

    Votes follow merged aliases, including votes cast before the merge.
    Rejected canonical groups are hidden from public results.
    """
    suggestions = (db.query(DCANewCategorySuggestion)
        .join(DCACategorySuggestionSubmission,
              DCANewCategorySuggestion.submission_id ==
              DCACategorySuggestionSubmission.id)
        .filter(DCACategorySuggestionSubmission.edition_id == edition_id)
        .order_by(DCANewCategorySuggestion.id).all())
    by_id = {s.id: s for s in suggestions}

    def canonical(s):
        seen = set()
        while s.moderation_status == "merged" and s.merged_into_id in by_id:
            if s.id in seen:
                break
            seen.add(s.id)
            s = by_id[s.merged_into_id]
        return s

    groups = {}
    id_to_key = {}
    for s in suggestions:
        target = canonical(s)
        if s.moderation_status == "rejected" or target.moderation_status == "rejected":
            continue
        key = " ".join(target.category_name.casefold().split())
        if not key:
            continue
        group = groups.setdefault(key, {
            "id": target.id, "name": target.category_name, "description": target.description or s.description,
            "count": 0, "yes": 0, "no": 0,
            "ids": set(), "status": target.moderation_status,
        })
        if not group["description"] and s.description:
            group["description"] = s.description
        group["count"] += 1
        group["ids"].add(s.id)
        id_to_key[s.id] = key

    if id_to_key:
        votes = (db.query(DCANewCategoryVote)
            .join(DCACategorySuggestionSubmission,
                  DCANewCategoryVote.submission_id ==
                  DCACategorySuggestionSubmission.id)
            .filter(DCACategorySuggestionSubmission.edition_id == edition_id,
                    DCANewCategoryVote.suggestion_id.in_(list(id_to_key)))
            .order_by(DCANewCategoryVote.id).all())
        # One vote per group per submission, even after aliases are merged.
        seen_votes = set()
        for vote in votes:
            key = id_to_key[vote.suggestion_id]
            unique = (vote.submission_id, key)
            if unique in seen_votes:
                continue
            seen_votes.add(unique)
            groups[key]["yes" if vote.supports else "no"] += 1

    result = []
    for group in groups.values():
        total = group["yes"] + group["no"]
        group["total"] = total
        group["yes_percent"] = round(group["yes"] * 100 / total) if total else 0
        group["no_percent"] = 100 - group["yes_percent"] if total else 0
        group["default_selected"] = group["yes"] > group["no"]
        result.append(group)
    return sorted(result, key=lambda g: (-g["yes"], g["name"].casefold()))

@app.route("/awards/dancers-choice/category-suggestions", methods=["GET", "POST"])
def round1():
    db = SessionLocal()

    try:
        returning_submission = (
            dca_round1_session_submission(db)
        )

        returning_seconds = (
            dca_round1_remaining_seconds(
                returning_submission
            )
            if returning_submission
            else 0
        )

        verified_email = session.get(
            DCA_EMAIL_SESSION_KEY
        )

        if returning_submission:
            verified_email = None
            session.pop(
                DCA_EMAIL_SESSION_KEY,
                None,
            )
        historical = db.query(DCAEdition).filter_by(year=2023).first()
        current = db.query(DCAEdition).filter_by(year=2026).first()

        categories = (
            db.query(DCACategory)
            .filter(DCACategory.edition_id == (historical.id if historical else -1))
            .order_by(DCACategory.name.asc())
            .all()
        )

        if request.method == "POST":
            if dca_categories_closed():
                flash("Category suggestions closed October 31, 2026.")
                return redirect(url_for("round1"))
            email = (
                session.get(DCA_EMAIL_SESSION_KEY)
                or ""
            ).strip().lower()

            if not email or "@" not in email:
                flash("Enter a valid email address.")
                return redirect(url_for("round1"))

            email_hash = private_hash(email)
            ip_hash = private_hash(client_ip())
            now = datetime.utcnow()

            last = (
                db.query(DCACategorySuggestionSubmission)
                .filter(
                    DCACategorySuggestionSubmission.edition_id == current.id,
                    or_(
                        DCACategorySuggestionSubmission.email_hash == email_hash,
                        DCACategorySuggestionSubmission.ip_hash == ip_hash,
                    ),
                )
                .order_by(DCACategorySuggestionSubmission.submitted_at.desc())
                .first()
            )

            if last and now < last.submitted_at + timedelta(hours=24):
                next_allowed = last.submitted_at + timedelta(hours=24)
                remaining = next_allowed - now
                hours = int(remaining.total_seconds() // 3600)
                minutes = int((remaining.total_seconds() % 3600) // 60)

                session[
                    DCA_VOTER_SESSION_KEY
                ] = last.id

                session.pop(
                    DCA_EMAIL_SESSION_KEY,
                    None,
                )

                return redirect(
                    url_for("round1")
                )

            method = request.form.get("category_count_preference")

            if method not in {"top_25", "threshold", "all"}:
                flash("Choose how you think the final category list should be decided.")
                return redirect(url_for("round1"))
            votes = {}

            for category in categories:
                answer = request.form.get(f"category_{category.id}")

                # Skipping a category means no vote.
                if answer in {"yes", "no"}:
                    votes[category.id] = answer == "yes"
            submission = DCACategorySuggestionSubmission(
            email_address=verified_email,
                edition_id=current.id,
                email_hash=email_hash,
                ip_hash=ip_hash,
                visitor_key=secrets.token_hex(16),
                submitted_at=now,
                category_count_preference=method,
            )

            db.add(submission)
            db.flush()

            for category_id, answer in votes.items():
                db.add(
                    DCAReturnCategoryVote(
                        submission_id=submission.id,
                        category_id=category_id,
                        bring_back=answer,
                    )
                )

            for group in dca_new_category_groups(db, current.id):
                answer = request.form.get(f"new_category_vote_{group['id']}")
                if answer in {"yes", "no"}:
                    db.add(DCANewCategoryVote(
                        submission_id=submission.id,
                        suggestion_id=group["id"],
                        supports=(answer == "yes"),
                    ))

            seen = set()

            raw_names = request.form.getlist("new_category")
            raw_descriptions = request.form.getlist("new_category_description")
            for index, raw in enumerate(raw_names):
                name = " ".join(raw.strip().split())
                description = " ".join(
                    (raw_descriptions[index] if index < len(raw_descriptions) else "").split()
                )
                if len(name) > 250 or len(description) > 300:
                    flash("Category names must be 250 characters or fewer and descriptions 300 or fewer.")
                    db.rollback()
                    return redirect(url_for("round1"))

                if not name:
                    continue

                normalized = name.lower()

                if normalized in seen:
                    continue

                seen.add(normalized)

                db.add(
                    DCANewCategorySuggestion(
                        submission_id=submission.id,
                        category_name=name,
                        normalized_name=normalized,
                        description=description or None,
                    )
                )

            db.commit()
            session[DCA_VOTER_SESSION_KEY] = submission.id
            session.pop(
                DCA_EMAIL_SESSION_KEY,
                None,
            )

            return render_template("round1_success.html")

        award_categories = []
        suggested_categories = []

        for category in categories:
            meta = get_category_meta(category.name)

            item = {
                "category": category,
                "meta": meta,
            }

            # A category belongs in the official 2023 section only
            # when an official 2023 winner record exists.
            if meta.get("winners"):
                award_categories.append(item)
            else:
                suggested_categories.append(item)

        return render_template(
            "round1.html",
            categories=categories,
            award_categories=award_categories,
            suggested_categories=suggested_categories,
            returning_submission=returning_submission,
            returning_seconds=returning_seconds,
            verified_email=verified_email,
            categories_closed=dca_categories_closed(),
            new_category_groups=dca_new_category_groups(db, current.id),
        )

    finally:
        db.close()



# ============================================================
# DCA ROUND 2 — CATEGORY VOTING
# ============================================================

@app.route(
    "/awards/dancers-choice/category-voting",
    methods=["GET"],
)
def round2():
    db = SessionLocal()
    round1_is_closed = dca_categories_closed()

    try:
        historical = (
            db.query(DCAEdition)
            .filter_by(year=2023)
            .first()
        )

        current = (
            db.query(DCAEdition)
            .filter_by(year=2026)
            .first()
        )

        if not historical or not current:
            return render_template(
                "round2.html",
                category_items=[],
                approved_suggestions=[],
                method_results=[],
                round1_submission_count=0,
                round1_winner=None,
                round1_method_tied=False,
                round1_is_closed=round1_is_closed,
            )

        categories = (
            db.query(DCACategory)
            .filter(
                DCACategory.edition_id == historical.id
            )
            .order_by(DCACategory.name.asc())
            .all()
        )

        round1_submission_count = (
            db.query(
                DCACategorySuggestionSubmission
            )
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == current.id
            )
            .count()
        )

        # ----------------------------------------------------
        # RETURNING CATEGORY LIVE RESULTS
        # ----------------------------------------------------

        vote_rows = (
            db.query(
                DCAReturnCategoryVote.category_id,
                DCAReturnCategoryVote.bring_back,
                func.count(
                    DCAReturnCategoryVote.id
                ),
            )
            .join(
                DCACategorySuggestionSubmission,
                DCACategorySuggestionSubmission.id
                == DCAReturnCategoryVote.submission_id,
            )
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == current.id
            )
            .group_by(
                DCAReturnCategoryVote.category_id,
                DCAReturnCategoryVote.bring_back,
            )
            .all()
        )

        vote_map = {}

        for category_id, bring_back, count in vote_rows:
            if category_id not in vote_map:
                vote_map[category_id] = {
                    "keep": 0,
                    "remove": 0,
                }

            if bring_back:
                vote_map[category_id]["keep"] = count
            else:
                vote_map[category_id]["remove"] = count

        category_items = []

        for category in categories:
            counts = vote_map.get(
                category.id,
                {
                    "keep": 0,
                    "remove": 0,
                },
            )

            keep_count = counts["keep"]
            remove_count = counts["remove"]
            total = keep_count + remove_count

            if total:
                keep_percent = round(
                    (keep_count / total) * 100
                )
                remove_percent = 100 - keep_percent
            else:
                keep_percent = 0
                remove_percent = 0

            # We deliberately do NOT assign an elimination
            # threshold here. That rule has not been finalized.
            if total == 0:
                status = "No recorded votes" if round1_is_closed else "Waiting for community votes"
            elif keep_count > remove_count:
                status = "More KEEP votes" if round1_is_closed else "Currently favored to return"
            elif remove_count > keep_count:
                status = "More REMOVE votes" if round1_is_closed else "Currently trailing"
            else:
                status = "Tied votes" if round1_is_closed else "Currently tied"

            category_items.append({
                "category": category,
                "meta": get_category_meta(
                    category.name
                ),
                "keep_count": keep_count,
                "remove_count": remove_count,
                "total": total,
                "keep_percent": keep_percent,
                "remove_percent": remove_percent,
                "status": status,
            })

        # Most-supported categories first.
        category_items.sort(
            key=lambda item: (
                -item["keep_percent"],
                -item["keep_count"],
                item["category"].name.lower(),
            )
        )

        # ----------------------------------------------------
        # APPROVED / MODERATED NEW CATEGORY SUGGESTIONS
        # ----------------------------------------------------

        approved_suggestions = dca_new_category_groups(db, current.id)

        # ----------------------------------------------------
        # ROUND 1 CATEGORY-COUNT PREFERENCE
        # ----------------------------------------------------

        raw_method_counts = dict(
            db.query(
                DCACategorySuggestionSubmission
                .category_count_preference,
                func.count(
                    DCACategorySuggestionSubmission.id
                ),
            )
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == current.id
            )
            .group_by(
                DCACategorySuggestionSubmission
                .category_count_preference
            )
            .all()
        )

        method_labels = {
            "top_25": "Top 25",
            "threshold": "Threshold",
            "all": "All Categories",
        }

        method_results = []

        for key in [
            "top_25",
            "threshold",
            "all",
        ]:
            count = raw_method_counts.get(key, 0)

            if round1_submission_count:
                percent = round(
                    count
                    / round1_submission_count
                    * 100
                )
            else:
                percent = 0

            method_results.append({
                "key": key,
                "label": method_labels[key],
                "count": count,
                "percent": percent,
            })

        round1_winner = None
        round1_method_tied = False

        if raw_method_counts:
            highest = max(
                raw_method_counts.values()
            )

            winners = [
                key
                for key, count
                in raw_method_counts.items()
                if count == highest
            ]

            if len(winners) == 1:
                round1_winner = (
                    method_labels[winners[0]]
                )
            else:
                round1_method_tied = True
                round1_winner = (
                    ("Tied in Round 1" if round1_is_closed else "Currently tied")
                )

        return render_template(
            "round2.html",
            category_items=category_items,
            approved_suggestions=approved_suggestions,
            method_results=method_results,
            round1_submission_count=round1_submission_count,
            round1_winner=round1_winner,
            round1_method_tied=round1_method_tied,
            round1_is_closed=round1_is_closed,
        )

    finally:
        db.close()


def admin_login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get("ledger_admin_authenticated"):
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)

    return wrapped_view



# ============================================================
# DCA ROUND 1 ADMIN MODERATION
# ============================================================

@app.route(
    "/admin/dca/round1/suggestion/<int:suggestion_id>",
    methods=["POST"],
)
@admin_login_required
def moderate_round1_suggestion(suggestion_id):
    expected = session.get("dca_moderation_csrf", "")
    provided = request.form.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected, provided):
        abort(400, description="Invalid moderation token")

    decision = request.form.get("decision", "").strip()
    name = " ".join(request.form.get("category_name", "").split())
    description = " ".join(request.form.get("category_description", "").split())
    merge_raw = request.form.get("merge_target_id", "").strip()
    if not name or len(name) > 250:
        abort(400, description="Invalid category name")
    if len(description) > 500:
        abort(400, description="Description must be 500 characters or fewer")
    if decision not in {"update", "approved", "rejected", "merged"}:
        abort(400, description="Invalid moderation decision")

    db = SessionLocal()
    try:
        suggestion = db.get(DCANewCategorySuggestion, suggestion_id)
        if suggestion is None:
            abort(404)
        target = None
        if decision == "merged":
            try:
                target_id = int(merge_raw)
            except (TypeError, ValueError):
                abort(400, description="Select a merge target")
            if target_id == suggestion_id:
                abort(400, description="Cannot merge into itself")
            target = db.get(DCANewCategorySuggestion, target_id)
            if (target is None or target.moderation_status in {"merged", "rejected"}
                    or target.submission.edition_id != suggestion.submission.edition_id):
                abort(400, description="Invalid merge target")

        suggestion.category_name = name
        suggestion.normalized_name = " ".join(name.casefold().split())
        suggestion.description = description or None
        if decision != "update":
            suggestion.moderation_status = decision
            suggestion.merged_into_id = target.id if target else None
        db.commit()
        flash(f'"{name}" saved.')
        return redirect(url_for("admin_round1"))
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()



# ============================================================
# DCA ROUND 1 — PRIVATE EMAIL COLUMN COMPATIBILITY
# ============================================================

def ensure_dca_round1_email_column():
    """
    Preserve normalized Round 1 email addresses privately
    for admin participation reporting.

    Historical hash-only submissions remain valid.
    """

    from sqlalchemy import inspect, text as sql_text

    table_name = (
        DCACategorySuggestionSubmission.__tablename__
    )

    inspector = inspect(engine)

    if table_name not in inspector.get_table_names():
        return

    columns = {
        column["name"]
        for column in inspector.get_columns(table_name)
    }

    if "email_address" in columns:
        return

    with engine.begin() as connection:
        connection.execute(
            sql_text(
                f'ALTER TABLE "{table_name}" '
                'ADD COLUMN email_address VARCHAR(320)'
            )
        )


ensure_dca_round1_email_column()


def ensure_dca_suggestion_description_column():
    from sqlalchemy import inspect, text as sql_text
    table = DCANewCategorySuggestion.__tablename__
    inspector = inspect(engine)
    if table in inspector.get_table_names():
        names = {c["name"] for c in inspector.get_columns(table)}
        if "description" not in names:
            with engine.begin() as connection:
                connection.execute(sql_text(
                    f'ALTER TABLE "{table}" ADD COLUMN description TEXT'
                ))


ensure_dca_suggestion_description_column()


# ============================================================
# DCA ROUND 1 — CURRENT ADMIN DASHBOARD
# ============================================================

def admin_round1_old():

    db = SessionLocal()

    try:
        edition = (
            db.query(DCAEdition)
            .filter_by(year=2026)
            .first()
        )

        historical = (
            db.query(DCAEdition)
            .filter_by(year=2023)
            .first()
        )

        submission_count = (
            db.query(DCACategorySuggestionSubmission)
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == edition.id
            )
            .count()
        )

        threshold = submission_count

        suggestions = (
            db.query(DCANewCategorySuggestion)
            .join(
                DCACategorySuggestionSubmission,
                DCANewCategorySuggestion.submission_id
                == DCACategorySuggestionSubmission.id,
            )
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == edition.id
            )
            .order_by(
                DCANewCategorySuggestion.category_name.asc()
            )
            .all()
        )

        suggestion_count = len(suggestions)

        categories = (
            db.query(DCACategory)
            .filter(
                DCACategory.edition_id == historical.id
            )
            .order_by(DCACategory.name.asc())
            .all()
        )

        return_results = []

        for category in categories:

            yes_count = (
                db.query(DCAReturnCategoryVote)
                .join(
                    DCACategorySuggestionSubmission,
                    DCAReturnCategoryVote.submission_id
                    == DCACategorySuggestionSubmission.id,
                )
                .filter(
                    DCACategorySuggestionSubmission.edition_id
                    == edition.id,
                    DCAReturnCategoryVote.category_id
                    == category.id,
                    DCAReturnCategoryVote.bring_back.is_(True),
                )
                .count()
            )

            no_count = (
                db.query(DCAReturnCategoryVote)
                .join(
                    DCACategorySuggestionSubmission,
                    DCAReturnCategoryVote.submission_id
                    == DCACategorySuggestionSubmission.id,
                )
                .filter(
                    DCACategorySuggestionSubmission.edition_id
                    == edition.id,
                    DCAReturnCategoryVote.category_id
                    == category.id,
                    DCAReturnCategoryVote.bring_back.is_(False),
                )
                .count()
            )

            return_results.append({
                "name": category.name,
                "yes": yes_count,
                "no": no_count,
            })


        method_counts = dict(
            db.query(
                DCACategorySuggestionSubmission.category_count_preference,
                func.count(
                    DCACategorySuggestionSubmission.id
                ),
            )
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == edition.id
            )
            .group_by(
                DCACategorySuggestionSubmission.category_count_preference
            )
            .all()
        )

        method_labels = {
            "top_25": "Top 25",
            "threshold": f"Threshold: {threshold} Votes",
            "all": "All Categories",
        }

        merge_targets = suggestions

        return render_template(
            "admin_round1.html",
            submission_count=submission_count,
            suggestion_count=suggestion_count,
            threshold=threshold,
            return_results=return_results,
            suggestions=suggestions,
            method_counts=method_counts,
            method_labels=method_labels,
            merge_targets=merge_targets,
        )

    finally:
        db.close()

# ============================================================
# DCA ROUND 1 ADMIN DASHBOARD
# ============================================================



# ============================================================
# LITEFEET LEDGER — ADMIN AUTHENTICATION
# ============================================================

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if session.get("ledger_admin_authenticated"):
        return redirect(url_for("admin_dashboard"))

    error = None

    if request.method == "POST":
        username = (
            request.form.get("username", "")
            .strip()
        )

        password = request.form.get("password", "")

        expected_username = os.environ.get(
            "ADMIN_USERNAME",
            ""
        )

        expected_password = os.environ.get(
            "ADMIN_PASSWORD",
            ""
        )

        username_ok = (
            expected_username
            and secrets.compare_digest(
                username,
                expected_username,
            )
        )

        password_ok = (
            expected_password
            and secrets.compare_digest(
                password,
                expected_password,
            )
        )

        if username_ok and password_ok:
            session.clear()
            session["ledger_admin_authenticated"] = True
            from dca_rebuild.email_verification import start_site_session
            start_site_session()

            return redirect(
                url_for("admin_dashboard")
            )

        error = "Invalid username or password."

    return render_template(
        "admin_login.html",
        error=error,
    )


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


@app.route("/admin/dca/returning-category/<int:category_id>/description", methods=["POST"])
@admin_login_required
def update_dca_returning_category_description(category_id):
    expected = session.get("dca_moderation_csrf", "")
    supplied = request.form.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected, supplied):
        abort(400, description="Invalid moderation token")
    description = " ".join(request.form.get("category_description", "").split())
    if len(description) > 500:
        abort(400, description="Description must be 500 characters or fewer")
    db = SessionLocal()
    try:
        category = db.get(DCACategory, category_id)
        historical = db.query(DCAEdition).filter_by(year=2023).first()
        if not category or not historical or category.edition_id != historical.id:
            abort(404)
        category.description = description or None
        db.commit()
        flash(f'Description saved for "{category.name}".')
        return redirect(url_for("admin_round1"))
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@app.route("/admin/round1/archive", endpoint="admin_round1_archive")
@admin_login_required
def admin_round1_archive():

    db = SessionLocal()

    try:
        edition = (
            db.query(DCAEdition)
            .filter_by(year=2026)
            .first()
        )

        historical = (
            db.query(DCAEdition)
            .filter_by(year=2023)
            .first()
        )

        submission_count = (
            db.query(DCACategorySuggestionSubmission)
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == edition.id
            )
            .count()
        )

        voter_rows = (
            db.query(
                DCACategorySuggestionSubmission.email_address,
                DCACategorySuggestionSubmission.email_hash,
            )
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == edition.id
            )
            .order_by(
                DCACategorySuggestionSubmission.submitted_at.desc()
            )
            .all()
        )

        voter_activity_map = {}
        historical_unknown_count = 0

        for email_address, email_hash in voter_rows:
            if email_address:
                key = email_address.strip().lower()

                if key not in voter_activity_map:
                    voter_activity_map[key] = {
                        "email": key,
                        "count": 0,
                    }

                voter_activity_map[key]["count"] += 1
            else:
                historical_unknown_count += 1

        voter_activity = sorted(
            voter_activity_map.values(),
            key=lambda row: (
                -row["count"],
                row["email"],
            ),
        )


        threshold = submission_count

        suggestions = (
            db.query(DCANewCategorySuggestion)
            .join(
                DCACategorySuggestionSubmission,
                DCANewCategorySuggestion.submission_id
                == DCACategorySuggestionSubmission.id,
            )
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == edition.id
            )
            .order_by(
                DCANewCategorySuggestion.category_name.asc()
            )
            .all()
        )

        suggestion_count = len(suggestions)

        categories = (
            db.query(DCACategory)
            .filter(
                DCACategory.edition_id == historical.id
            )
            .order_by(DCACategory.name.asc())
            .all()
        )

        return_results = []

        for category in categories:

            yes_count = (
                db.query(DCAReturnCategoryVote)
                .join(
                    DCACategorySuggestionSubmission,
                    DCAReturnCategoryVote.submission_id
                    == DCACategorySuggestionSubmission.id,
                )
                .filter(
                    DCACategorySuggestionSubmission.edition_id
                    == edition.id,
                    DCAReturnCategoryVote.category_id
                    == category.id,
                    DCAReturnCategoryVote.bring_back.is_(True),
                )
                .count()
            )

            no_count = (
                db.query(DCAReturnCategoryVote)
                .join(
                    DCACategorySuggestionSubmission,
                    DCAReturnCategoryVote.submission_id
                    == DCACategorySuggestionSubmission.id,
                )
                .filter(
                    DCACategorySuggestionSubmission.edition_id
                    == edition.id,
                    DCAReturnCategoryVote.category_id
                    == category.id,
                    DCAReturnCategoryVote.bring_back.is_(False),
                )
                .count()
            )

            return_results.append({
                "id": category.id,
                "description": category.description,
                "name": category.name,
                "yes": yes_count,
                "no": no_count,
            })


        method_counts = dict(
            db.query(
                DCACategorySuggestionSubmission.category_count_preference,
                func.count(
                    DCACategorySuggestionSubmission.id
                ),
            )
            .filter(
                DCACategorySuggestionSubmission.edition_id
                == edition.id
            )
            .group_by(
                DCACategorySuggestionSubmission.category_count_preference
            )
            .all()
        )

        method_labels = {
            "top_25": "Top 25",
            "threshold": f"Threshold: {threshold} Votes",
            "all": "All Categories",
        }

        merge_targets = suggestions



        shortlist = []
        for category in categories:
            votes = next(
                (r for r in return_results if r["name"] == category.name),
                None,
            )
            yes = votes["yes"] if votes else 0
            no = votes["no"] if votes else 0
            shortlist.append({
                "key": f"returning:{category.id}",
                "name": category.name,
                "source": "RETURNING",
                "yes": yes,
                "no": no,
                "default_selected": yes > no,
                "description": category.description,
            })

        for group in dca_new_category_groups(db, edition.id):
            shortlist.append({
                "key": f"new:{group['id']}",
                "name": group["name"],
                "source": "NEW",
                "yes": group["yes"],
                "no": group["no"],
                "default_selected": group["default_selected"],
                "description": group["description"],
            })

        saved_rows = db.query(DCACategoryDraftSelection).filter_by(
            edition_id=edition.id
        ).all()
        saved_map = {row.category_key: row.selected for row in saved_rows}

        for item in shortlist:
            item["selected"] = saved_map.get(
                item["key"], item["default_selected"]
            )


        # Read-only final review of currently eligible draft selections.
        final_review = [
            item for item in shortlist if item["selected"]
        ]

        name_counts = {}
        for item in final_review:
            normalized = " ".join(
                item["name"].casefold().split()
            )
            name_counts[normalized] = (
                name_counts.get(normalized, 0) + 1
            )

        for item in final_review:
            normalized = " ".join(
                item["name"].casefold().split()
            )
            item["duplicate_warning"] = (
                name_counts[normalized] > 1
            )

        final_review_has_duplicates = any(
            item["duplicate_warning"] for item in final_review
        )


        # Finalization readiness: diagnostics only, no writes.
        eligible_keys = {item["key"] for item in shortlist}
        stale_selected = sorted(
            key for key, selected in saved_map.items()
            if selected and key not in eligible_keys
        )
        selected_returning = sum(
            item["source"] == "RETURNING"
            for item in final_review
        )
        selected_new = sum(
            item["source"] == "NEW"
            for item in final_review
        )
        readiness_issues = []
        if not final_review:
            readiness_issues.append("No categories selected.")
        if final_review_has_duplicates:
            readiness_issues.append(
                "Duplicate selected category names."
            )
        if stale_selected:
            readiness_issues.append(
                "Saved selections no longer eligible: "
                + ", ".join(stale_selected)
            )
        missing_descriptions = [
            item["name"] for item in final_review
            if not (item.get("description") or "").strip()
        ]
        if missing_descriptions:
            readiness_issues.append(
                f"{len(missing_descriptions)} selected categories need descriptions."
            )
        if not dca_categories_closed():
            readiness_issues.append("Round 1 is still open until October 31.")
        finalization_readiness = {
            "returning": selected_returning,
            "new": selected_new,
            "stale": stale_selected,
            "issues": readiness_issues,
            "locked": True,
        }

        current_ballot = db.query(DCACategoryBallot).filter_by(edition_id=edition.id).first()
        ballot_prepared = current_ballot is not None
        ballot_opened = bool(current_ballot and (current_ballot.is_open or current_ballot.opened_at))
        ballot_category_count = db.query(DCACategory).filter_by(
            edition_id=edition.id, status="round2_ballot"
        ).count()

        # Phase 9C: returning categories and ALL new moderation records in
        # one searchable table; never fabricate vote totals for ungrouped rows.
        current_shortlist = {item["key"]: item for item in shortlist}
        category_rows = []
        for item in shortlist:
            if item["source"] != "RETURNING":
                continue
            category_rows.append({
                "key": item["key"], "name": item["name"],
                "source": "RETURNING", "yes": item["yes"], "no": item["no"],
                "description": item["description"], "selected": item["selected"],
                "can_include": True, "status": "returning",
                "category_id": int(item["key"].split(":", 1)[1]),
                "suggestion_id": None,
            })
        for suggestion in suggestions:
            key = f"new:{suggestion.id}"
            shortlisted = current_shortlist.get(key)
            category_rows.append({
                "key": key, "name": suggestion.category_name,
                "source": "NEW",
                "yes": shortlisted["yes"] if shortlisted else None,
                "no": shortlisted["no"] if shortlisted else None,
                "description": suggestion.description,
                "selected": shortlisted["selected"] if shortlisted else False,
                "can_include": bool(shortlisted),
                "status": suggestion.moderation_status,
                "category_id": None, "suggestion_id": suggestion.id,
            })
        category_rows.sort(key=lambda row: (row["name"].casefold(), row["key"]))

        # A curated, saved first 25 may launch before final category-method voting.
        # This order is only a suggestion; the administrator chooses exactly 25.
        first25_candidates = [item for item in shortlist if item["selected"]]
        first25_candidates.sort(key=lambda item: (
            -(item["yes"] or 0), -((item["yes"] or 0) - (item["no"] or 0)),
            item["name"].casefold(),
        ))
        first25_complete = [item for item in first25_candidates
                            if (item.get("description") or "").strip()]
        first25_default_keys = {item["key"] for item in first25_candidates[:25]}
        first25_official_count = db.query(DCACategory).filter_by(
            edition_id=edition.id, status="official"
        ).count()
        first25_publish_locked = bool(first25_official_count or edition.phase == "nominations" or ballot_opened)
        return render_template(
            "admin_round1.html",
            submission_count=submission_count,
            suggestion_count=suggestion_count,
            threshold=threshold,
            return_results=return_results,
            suggestions=suggestions,
            suggestion_vote_groups=dca_new_category_groups(db, edition.id),
            shortlist=shortlist,
            category_rows=category_rows,
            first25_candidates=first25_candidates,
            first25_default_keys=first25_default_keys,
            first25_complete_count=len(first25_complete),
            first25_official_count=first25_official_count,
            first25_publish_locked=first25_publish_locked,
            first25_host_enabled=os.environ.get("DCA_2026_NOMINATIONS_ENABLED") == "true",
            final_review=final_review,
            finalization_readiness=finalization_readiness,
            ballot_prepared=ballot_prepared,
            ballot_opened=ballot_opened,
            ballot_category_count=ballot_category_count,
            final_review_has_duplicates=final_review_has_duplicates,
            method_counts=method_counts,
            method_labels=method_labels,
            merge_targets=merge_targets,
            voter_activity=voter_activity,
            historical_unknown_count=historical_unknown_count,
        )

    finally:
        db.close()

# ============================================================
# DCA ROUND 1 — BUILD ROUND 2 BALLOT
# ============================================================


def dca_eligible_draft_entries(db, current, historical):
    """Canonical, eligible draft keys and category metadata."""
    entries = {}
    for category in db.query(DCACategory).filter_by(edition_id=historical.id).all():
        entries[f"returning:{category.id}"] = {
            "name": category.name, "description": category.description,
            "source_type": "returning", "source_category_id": category.id,
        }
    for group in dca_new_category_groups(db, current.id):
        entries[f"new:{group['id']}"] = {
            "name": group["name"], "description": group["description"],
            "source_type": "new", "source_category_id": None,
        }
    return entries


@app.route("/admin/dca/category-draft/save", methods=["POST"])
@admin_login_required
def save_dca_category_draft():
    expected = session.get("dca_moderation_csrf", "")
    provided = request.form.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected, provided):
        abort(400)

    db = SessionLocal()
    try:
        current = db.query(DCAEdition).filter_by(year=2026).first()
        historical = db.query(DCAEdition).filter_by(year=2023).first()
        if not current or not historical:
            abort(404)
        eligible = dca_eligible_draft_entries(db, current, historical)
        selected = set(request.form.getlist("category_key"))
        if not selected.issubset(eligible):
            abort(400, description="Unknown or outdated category selection. Refresh and try again.")

        existing = db.query(DCACategoryDraftSelection).filter_by(edition_id=current.id).all()
        for row in existing:
            row.selected = row.category_key in selected and row.category_key in eligible
        existing_keys = {row.category_key for row in existing}
        # Save unchecked choices too, or defaults reappear on the next request.
        for key in eligible.keys() - existing_keys:
            db.add(DCACategoryDraftSelection(
                edition_id=current.id, category_key=key,
                selected=key in selected,
            ))
        db.commit()
        flash("Category selection draft saved.")
        return redirect(url_for("admin_round1"))
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@app.route("/admin/dca/round1/bulk", methods=["POST"])
@admin_login_required
def bulk_moderate_round1_suggestions():
    expected = session.get("dca_moderation_csrf", "")
    provided = request.form.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected, provided):
        abort(400, description="Invalid moderation token")

    action = request.form.get("action", "").strip()
    if action not in {"approved", "rejected", "merged"}:
        abort(400, description="Invalid moderation action")
    raw = request.form.getlist("suggestion_id")
    if not raw or len(raw) > 150:
        abort(400, description="Choose 1 to 150 suggestions")
    try:
        ids = [int(value) for value in raw]
    except (ValueError, TypeError):
        abort(400, description="Invalid suggestion ID")
    if len(set(ids)) != len(ids) or any(i <= 0 for i in ids):
        abort(400, description="Duplicate or invalid suggestion ID")

    db = SessionLocal()
    try:
        current = db.query(DCAEdition).filter_by(year=2026).first()
        if current is None:
            abort(404)
        ballot = db.query(DCACategoryBallot).filter_by(edition_id=current.id).first()
        if ballot and (ballot.is_open or ballot.opened_at):
            abort(409, description="Cannot moderate an already-open Round 2 ballot")
        chosen = (db.query(DCANewCategorySuggestion)
                  .join(DCACategorySuggestionSubmission,
                        DCANewCategorySuggestion.submission_id == DCACategorySuggestionSubmission.id)
                  .filter(DCACategorySuggestionSubmission.edition_id == current.id,
                          DCANewCategorySuggestion.id.in_(ids))
                  .all())
        if len(chosen) != len(ids):
            abort(400, description="One or more suggestions are not eligible")
        by_id = {item.id: item for item in chosen}
        if any(item.moderation_status == "merged" for item in chosen):
            abort(400, description="Already-merged suggestions cannot be bulk edited")

        if action == "merged":
            if len(chosen) < 2:
                abort(400, description="Select at least two suggestions to merge")
            try:
                primary_id = int(request.form.get("merge_target_id", ""))
            except (TypeError, ValueError):
                abort(400, description="Choose a primary category among the selected")
            if primary_id not in by_id:
                abort(400, description="Primary category must be one of the selected suggestions")
            primary = by_id[primary_id]
            if primary.moderation_status == "rejected":
                abort(400, description="Choose a non-rejected primary suggestion")
            secondary_ids = [id_ for id_ in ids if id_ != primary_id]
            # Existing merged children must follow their previous parent so
            # that no vote support is stranded or counted as a new category.
            descendants = (db.query(DCANewCategorySuggestion)
                           .filter(DCANewCategorySuggestion.merged_into_id.in_(secondary_ids))
                           .all())
            primary.moderation_status = "approved"
            primary.merged_into_id = None
            for item in chosen:
                if item.id != primary_id:
                    item.moderation_status = "merged"
                    item.merged_into_id = primary_id
            for item in descendants:
                item.merged_into_id = primary_id
            note = f"Merged {len(chosen) - 1} suggestion(s) into '{primary.category_name}'."
        else:
            for item in chosen:
                item.moderation_status = action
                item.merged_into_id = None
            note = f"{len(chosen)} suggestion(s) {'approved' if action == 'approved' else 'removed from consideration'}."
        db.commit()
        flash(note)
        return redirect(url_for("admin_round1") + "#lf-categories-section")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@app.route("/admin/round1/build-round2", methods=["POST"])
@admin_login_required
def build_round2_ballot():
    """Create a CLOSED ballot from the saved, validated draft only."""
    expected = session.get("dca_moderation_csrf", "")
    provided = request.form.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected, provided):
        abort(400)
    if not dca_categories_closed():
        flash("Round 1 must close before building the Round 2 ballot.")
        return redirect(url_for("admin_round1"))

    db = SessionLocal()
    try:
        current = db.query(DCAEdition).filter_by(year=2026).first()
        historical = db.query(DCAEdition).filter_by(year=2023).first()
        if not current or not historical:
            abort(404)
        eligible = dca_eligible_draft_entries(db, current, historical)
        saved = db.query(DCACategoryDraftSelection).filter_by(edition_id=current.id).all()
        if not saved:
            flash("Save a category draft before building the ballot.")
            return redirect(url_for("admin_round1"))
        selected_keys = {row.category_key for row in saved if row.selected}
        if not selected_keys or not selected_keys.issubset(eligible):
            flash("The draft is empty or contains outdated categories. Review and save it again.")
            return redirect(url_for("admin_round1"))

        selected = [eligible[key] for key in sorted(selected_keys)]
        names = [" ".join(item["name"].casefold().split()) for item in selected]
        if any(not name for name in names) or len(set(names)) != len(names):
            flash("Resolve duplicate or empty category names before building the ballot.")
            return redirect(url_for("admin_round1"))
        missing_descriptions = [
            item["name"] for item in selected
            if not (item.get("description") or "").strip()
        ]
        if missing_descriptions:
            flash(f"Add descriptions to {len(missing_descriptions)} selected categories before building the ballot.")
            return redirect(url_for("admin_round1"))

        ballot = db.query(DCACategoryBallot).filter_by(edition_id=current.id).first()
        if ballot and (ballot.is_open or ballot.opened_at):
            flash("The Round 2 ballot has already opened. It cannot be rebuilt.")
            return redirect(url_for("admin_round1"))

        existing = db.query(DCACategory).filter_by(edition_id=current.id).all()
        existing_by_name = {row.normalized_name: row for row in existing}
        if len(existing_by_name) != len(existing):
            flash("Duplicate 2026 category records require review before building.")
            return redirect(url_for("admin_round1"))
        chosen_names = set(names)
        for row in existing:
            if row.status == "round2_ballot" and row.normalized_name not in chosen_names:
                row.status = "candidate"

        added = 0
        for item, normalized in zip(selected, names):
            row = existing_by_name.get(normalized)
            if row is None:
                row = DCACategory(edition_id=current.id, normalized_name=normalized,
                                  name=item["name"], source_type=item["source_type"],
                                  source_category_id=item["source_category_id"],
                                  description=item["description"], status="round2_ballot")
                db.add(row)
                added += 1
            else:
                row.name = item["name"]
                row.description = item["description"]
                row.source_type = item["source_type"]
                row.source_category_id = item["source_category_id"]
                row.status = "round2_ballot"

        if ballot is None:
            ballot = DCACategoryBallot(edition_id=current.id, is_open=False)
            db.add(ballot)
        ballot.is_open = False
        method_counts = dict(db.query(
            DCACategorySuggestionSubmission.category_count_preference,
            func.count(DCACategorySuggestionSubmission.id),
        ).filter(DCACategorySuggestionSubmission.edition_id == current.id)
         .group_by(DCACategorySuggestionSubmission.category_count_preference).all())
        highest = max(method_counts.values()) if method_counts else 0
        winners = [key for key, count in method_counts.items() if count == highest]
        ballot.round_one_winning_method = winners[0] if len(winners) == 1 else None
        ballot.threshold_number = db.query(DCACategorySuggestionSubmission).filter_by(edition_id=current.id).count()
        db.commit()
        flash(f"Closed Round 2 ballot prepared from {len(selected)} saved categories ({added} new records).")
        return redirect(url_for("admin_round1"))
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

# ============================================================
# AWARDS LANDING PAGES
# ============================================================

# ============================================================
# DCA NOMINATIONS — ADMIN REVIEW, PUBLIC ACCESS CLOSED
# ============================================================

def dca_nomination_gate(db):
    """Two independent switches: explicit configuration and finalized edition."""
    edition = db.query(DCAEdition).filter_by(year=2026).first()
    if not edition or edition.phase != "nominations":
        return None, []
    if os.environ.get("DCA_2026_NOMINATIONS_ENABLED") != "true":
        return None, []
    # Never open before the category-suggestion deadline has passed in NYC.
    if datetime.now(ZoneInfo("America/New_York")) <= datetime(2026, 10, 31, 23, 59, tzinfo=ZoneInfo("America/New_York")):
        return None, []
    categories = (db.query(DCACategory)
                  .filter_by(edition_id=edition.id, status="official")
                  .order_by(DCACategory.name.asc()).all())
    # Phase 9D is the FIRST 25 only. Additional categories are a future stage.
    if len(categories) != 25:
        return None, []
    return edition, categories


@app.route("/admin/dca/nominations/publish-first-25", methods=["POST"])
@admin_login_required
def publish_dca_first_25():
    """Explicit admin publish: selected, described Round 1 draft entries only.

    This opens just the first set of 25, not the final Round 2 method.
    The independent environment flag still controls public availability.
    """
    token = request.form.get("csrf_token", "")
    expected = session.get("dca_moderation_csrf", "")
    if not token or not expected or not secrets.compare_digest(token, expected):
        abort(400, description="Invalid admin token")
    if request.form.get("confirmation", "") != "PUBLISH FIRST 25":
        abort(400, description="Confirm the first 25 explicitly")
    keys = request.form.getlist("category_key")
    if len(keys) != 25 or len(set(keys)) != 25:
        abort(400, description="Select exactly 25 distinct categories")
    if not dca_categories_closed():
        abort(409, description="Category suggestions are still open")

    db = SessionLocal()
    try:
        edition = db.query(DCAEdition).filter_by(year=2026).first()
        historical = db.query(DCAEdition).filter_by(year=2023).first()
        if not edition or not historical:
            abort(404, description="Required DCA editions are missing")
        if edition.phase == "nominations":
            abort(409, description="Nominations have already been staged")
        if db.query(DCACategory).filter_by(edition_id=edition.id, status="official").count():
            abort(409, description="Official categories already exist; do not overwrite")
        ballot = db.query(DCACategoryBallot).filter_by(edition_id=edition.id).first()
        if ballot and (ballot.is_open or ballot.opened_at):
            abort(409, description="Cannot publish over an opened Round 2 ballot")

        eligible = dca_eligible_draft_entries(db, edition, historical)
        saved = db.query(DCACategoryDraftSelection).filter_by(edition_id=edition.id, selected=True).all()
        allowed = {row.category_key for row in saved}
        if not set(keys).issubset(allowed) or not set(keys).issubset(eligible):
            abort(409, description="All 25 must be saved, eligible category selections")
        entries = [eligible[key] for key in keys]
        normalized = [" ".join(item["name"].casefold().split()) for item in entries]
        if any(not name for name in normalized) or len(set(normalized)) != 25:
            abort(409, description="Resolve duplicate or empty category names")

        existing = db.query(DCACategory).filter_by(edition_id=edition.id).all()
        by_name = {row.normalized_name: row for row in existing}
        if len(by_name) != len(existing):
            abort(409, description="Duplicate 2026 category records must be resolved")
        for item, name in zip(entries, normalized):
            row = by_name.get(name)
            if row is None:
                row = DCACategory(
                    edition_id=edition.id, name=item["name"], normalized_name=name,
                    source_type=item["source_type"],
                    source_category_id=item["source_category_id"],
                    description=item["description"], status="official",
                )
                db.add(row)
            else:
                row.name = item["name"]
                row.description = item["description"]
                row.source_type = item["source_type"]
                row.source_category_id = item["source_category_id"]
                row.status = "official"
        edition.phase = "nominations"
        db.commit()
        flash("First 25 category nominations staged. The public page opens only when DCA_2026_NOMINATIONS_ENABLED=true is configured on the host.")
        return redirect(url_for("admin_round1") + "#lf-launch-first25")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@app.route("/awards/dancers-choice/nominations", methods=["GET", "POST"])
def dca_nominations_closed():
    db = SessionLocal()
    try:
        edition, categories = dca_nomination_gate(db)
        if edition is None:
            if request.method == "POST":
                abort(403, description="Nominations are not open")
            return render_template("dca_nominations_closed.html"), 200
        if "dca_nomination_csrf" not in session:
            session["dca_nomination_csrf"] = secrets.token_urlsafe(32)
        if request.method == "POST":
            token = request.form.get("csrf_token", "")
            if not token or not secrets.compare_digest(session["dca_nomination_csrf"], token):
                abort(400, description="Invalid submission token")
            try:
                category_id = int(request.form.get("category_id", ""))
            except (TypeError, ValueError):
                abort(400, description="Choose a valid category")
            if category_id not in {c.id for c in categories}:
                abort(400, description="Category is not open for nominations")
            name = request.form.get("name", "")
            email = request.form.get("email", "").strip().casefold()
            reason = request.form.get("reason", "").strip()
            if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                abort(400, description="Enter a valid email")
            if len(reason) > 2000:
                abort(400, description="Reason is too long")
            if len(name) > 250:
                abort(400, description="Nominee name is too long")
            try:
                nominee, created = add_nomination(
                    db, edition_id=edition.id, category_id=category_id,
                    name=name, submitter_hash=private_hash("dca-nomination:" + email),
                    submitter_email=email, description=reason or None,
                )
                if created:
                    db.commit()
                else:
                    db.rollback()
            except ValueError as exc:
                db.rollback()
                abort(400, description=str(exc))
            except Exception:
                db.rollback()
                raise
            flash("Nomination received." if created else "This category is on cooldown. Other categories remain available.")
            return redirect(url_for("dca_nominations_closed"))
        return render_template("dca_nominations_form.html", categories=categories,
                               csrf_token=session["dca_nomination_csrf"])
    finally:
        db.close()


@app.route("/admin/dca/nominations/preview", methods=["GET", "POST"])
@admin_login_required
def admin_dca_nomination_preview():
    # Admin-only design preview. Even an authenticated admin cannot submit here.
    if request.method == "POST":
        abort(403, description="Nomination submissions are not enabled")
    db = SessionLocal()
    try:
        edition = db.query(DCAEdition).filter_by(year=2026).first()
        if edition is None:
            abort(404, description="DCA 2026 edition not found")
        categories = (
            db.query(DCACategory)
            .filter(DCACategory.edition_id == edition.id)
            .order_by(DCACategory.name.asc())
            .all()
        )
        return render_template("admin_dca_nomination_preview.html", categories=categories)
    finally:
        db.close()


@app.route("/admin/dca/nominations", methods=["GET", "POST"])
@admin_login_required
def admin_dca_nominations():
    db = SessionLocal()
    try:
        edition = db.query(DCAEdition).filter_by(year=2026).first()
        if edition is None:
            abort(404, description="DCA 2026 edition not found")

        if request.method == "POST":
            expected = session.get("dca_moderation_csrf", "")
            provided = request.form.get("csrf_token", "")
            if not expected or not secrets.compare_digest(expected, provided):
                abort(400, description="Invalid moderation token")

            action = request.form.get("action", "").strip()
            if action == "review":
                try:
                    nominee_id = int(request.form.get("nominee_id", ""))
                except ValueError:
                    abort(400, description="Invalid nominee")
                decision = request.form.get("decision", "").strip()
                if decision not in {"pending", "approved", "rejected"}:
                    abort(400, description="Invalid review decision")
                nominee = db.query(DCANominee).filter_by(
                    id=nominee_id, edition_id=edition.id
                ).first()
                if nominee is None:
                    abort(404)
                nominee.moderation_status = decision
                nominee.reviewed_at = datetime.utcnow() if decision != "pending" else None
                db.commit()
                flash("Nominee review updated.")
            else:
                abort(400, description="Unsupported action")
            # Keep the admin in the same filtered/sorted review context.
            return redirect(url_for(
                "admin_dca_nominations",
                page=request.form.get("page", "1"),
                q=request.form.get("q", ""),
                status=request.form.get("status", "all"),
                sort=request.form.get("sort", "category"),
                direction=request.form.get("direction", "asc"),
            ))

        # Server-side pagination: do not render the full nomination archive.
        from sqlalchemy import or_
        search = request.args.get("q", "").strip()[:100]
        status = request.args.get("status", "all").strip().lower()
        if status not in {"all", "pending", "approved", "rejected"}:
            status = "all"
        try:
            page = max(1, min(int(request.args.get("page", "1")), 100000))
        except (TypeError, ValueError):
            page = 1
        sort = request.args.get("sort", "category").strip().lower()
        if sort not in {"category", "nominee", "submissions"}:
            sort = "category"
        direction = request.args.get("direction", "asc").strip().lower()
        if direction not in {"asc", "desc"}:
            direction = "asc"
        page_size = 15
        query = (
            db.query(DCANominee, DCACategory.name, func.count(DCANominationSubmission.id))
            .join(DCACategory, DCACategory.id == DCANominee.category_id)
            .outerjoin(DCANominationSubmission,
                       DCANominationSubmission.nominee_id == DCANominee.id)
            .filter(DCANominee.edition_id == edition.id,
                    DCACategory.edition_id == edition.id)
        )
        if status != "all":
            query = query.filter(DCANominee.moderation_status == status)
        if search:
            pattern = "%" + search.replace("%", "\\%").replace("_", "\\_") + "%"
            query = query.filter(or_(
                DCANominee.name.ilike(pattern, escape="\\"),
                DCACategory.name.ilike(pattern, escape="\\"),
            ))
        total = query.with_entities(func.count(func.distinct(DCANominee.id))).scalar() or 0
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        # Ordering happens before LIMIT/OFFSET so all nominees are sortable.
        sort_column = {
            "category": DCACategory.name,
            "nominee": DCANominee.name,
            "submissions": func.count(DCANominationSubmission.id),
        }[sort]
        primary = sort_column.desc() if direction == "desc" else sort_column.asc()
        rows = (
            query.group_by(DCANominee.id, DCACategory.name)
            .order_by(primary, DCACategory.name.asc(), DCANominee.name.asc(), DCANominee.id.asc())
            .offset((page - 1) * page_size).limit(page_size).all()
        )
        return render_template(
            "admin_dca_nominations.html", rows=rows, search=search,
            status=status, page=page, pages=pages, total=total,
            sort=sort, direction=direction,
        )
    finally:
        db.close()


@app.route("/admin/dca/nominations/participant-emails.txt", methods=["GET"])
@admin_login_required
def admin_dca_nomination_participant_emails():
    """Private, deduplicated export of recoverable 2026 participant emails."""
    db = SessionLocal()
    try:
        edition = db.query(DCAEdition).filter_by(year=2026).first()
        if edition is None:
            abort(404, description="DCA 2026 edition not found")
        rows = [
            email for email, in (
                db.query(DCANominationSubmission.submitter_email)
                .filter(DCANominationSubmission.edition_id == edition.id)
                .all()
            )
        ]
        # Include verified returning participants whose earlier entries
        # may still have been recorded in the hash-only format.
        rows.extend(
            email for email, in (
                db.query(DCANominationContact.email_address)
                .join(DCANominationSubmission,
                      DCANominationContact.submitter_hash ==
                      DCANominationSubmission.submitter_hash)
                .filter(DCANominationSubmission.edition_id == edition.id)
                .all()
            )
        )
        rows.extend(
            email for email, in (
                db.query(DCACategorySuggestionSubmission.email_address)
                .filter(DCACategorySuggestionSubmission.edition_id == edition.id)
                .all()
            )
        )
        emails = sorted({
            email.strip().casefold() for email in rows
            if email and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email.strip())
        })
        response = Response("\n".join(emails) + ("\n" if emails else ""),
                            mimetype="text/plain; charset=utf-8")
        response.headers["Content-Disposition"] = (
            "attachment; filename=dca-2026-participant-emails.txt"
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    finally:
        db.close()


@app.route("/awards")
def awards_home():
    # Take visitors directly into the active DCA nomination experience.
    return redirect(url_for("dca_final_voting"), code=302)


@app.route("/awards/dancers-choice/2026")
def dca_2026_home():
    # Preserve shared/bookmarked URLs without showing an extra landing page.
    return redirect(url_for("dca_final_voting"), code=302)


@app.route("/awards/dancers-choice/2023")
def dca_2023_home():
    from dca_rebuild.archive_2023 import load_archive_2023
    categories = load_archive_2023()
    return render_template(
        "dca_2023_archive.html", categories=categories,
        category_count=len(categories),
        nominee_count=sum(len(c.nominees) for c in categories),
        winner_count=sum(len(c.winners) for c in categories),
        co_winner_categories=sum(len(c.winners) > 1 for c in categories),
    )


def _lfa_2026_results():
    """Public LFA results come from approved archive records, not DCA."""
    with SessionLocal() as db:
        records = (
            db.query(LFARecord)
            .filter_by(year=2026, record_type="award_winner")
            .all()
        )
        priority = {
            category.casefold(): index
            for index, (category, _) in enumerate(LFA_2026_WINNERS)
        }
        records.sort(key=lambda record: (
            priority.get(record.category_name.strip().casefold(), 999),
            record.category_name.casefold(),
        ))
        from dca_rebuild.lfa_2026_data import LFA_2026_NOMINEES
        return [
            {
                "category": record.category_name,
                "winner": record.person_name,
                # Read-only published flyer roster; never replace approved results.
                "nominees": LFA_2026_NOMINEES.get(
                    next((name for name in LFA_2026_NOMINEES
                          if name.casefold() == record.category_name.strip().casefold()), ""),
                    (),
                ),
            }
            for record in records
        ]


def _lfa_battle_context():
    from dca_rebuild.archive_catalog import find_record
    from dca_rebuild.battle_polls import build_battle_rows
    from dca_rebuild.email_verification import verified_nominator_hash
    import secrets
    record = find_record("litefeet-awards-battle-day-2026")
    identity = verified_nominator_hash()
    session.setdefault("vault_archive_csrf", secrets.token_urlsafe(32))
    return dict(record=record, battle_groups=build_battle_rows(record, SessionLocal, identity),
                battle_poll_verified=bool(identity), battle_poll_admin=False,
                archive_csrf=session["vault_archive_csrf"])


@app.route("/awards/litefeet-awards/<int:year>")
def lfa_year(year):
    if year not in {2023, 2024, 2025, 2026}:
        abort(404)
    return render_template(
        "award_landing.html",
        page_title=f"LiteFeet Awards {year}",
        eyebrow="LITEFEET AWARDS",
        title=str(year),
        subtitle="LiteFeet Awards winner archive.",
        page_type="lfa",
        year=year,
        winners_2026=_lfa_2026_results() if year == 2026 else [],
        lfa_year_page=True,
        **(_lfa_battle_context() if year == 2026 else {}),
    )

# ============================================================
# LITEFEET AWARDS
# ============================================================

@app.route("/awards/litefeet-awards")
def lfa_home():
    return render_template(
        "lfa_home.html",
        winners_2026=_lfa_2026_results(),
        lfa_year_page=False,
        **_lfa_battle_context(),
    )


@app.route("/awards/litefeet-awards/submit", methods=["POST"])
def lfa_submit():
    """Retired public LFA submission endpoint. Admin record management remains."""
    abort(410, description="Public LiteFeet Awards submissions are closed.")


# ============================================================
# LITEFEET AWARDS — ADMIN
# ============================================================


# ============================================================
# LITEFEET LEDGER — ADMIN CONTROL ROOM
# ============================================================

@app.route("/admin")
@admin_login_required
def admin_dashboard():
    """One chronological 30-day activity list; detail remains in each workspace."""
    from dca_rebuild.admin_activity import _fetch_activity
    from dca_rebuild.admin_workspace import _pending_review_summary
    try:
        page = int(request.args.get("page", "1"))
    except (TypeError, ValueError):
        abort(400)
    if page < 1 or page > 100:
        abort(400)
    with SessionLocal() as db:
        # Short, cross-section preview. Full activity has its own paginated page.
        recent_activity_rows, has_more = _fetch_activity(
            db, area="all", period="30", page=1, size=5, diverse_preview=True
        )
        pending_total, pending_review_links = _pending_review_summary(db)
    return render_template(
        "admin_workspace_overview.html",
        recent_activity_rows=recent_activity_rows,
        activity_page=page,
        activity_has_more=has_more,
        pending_total=pending_total,
        pending_review_links=pending_review_links,
    )

@app.route("/admin/lfa/submissions")
@admin_login_required
def admin_lfa_submissions():
    db = SessionLocal()

    try:
        submissions = (
            db.query(LFAArchiveSubmission)
            .order_by(
                LFAArchiveSubmission.created_at.desc()
            )
            .all()
        )

        return render_template(
            "admin_lfa_submissions.html",
            submissions=submissions,
        )

    finally:
        db.close()


@app.route(
    "/admin/lfa/submissions/<int:submission_id>/approve",
    methods=["POST"]
)
@admin_login_required
def admin_lfa_approve(submission_id):
    db = SessionLocal()

    try:
        submission = db.get(
            LFAArchiveSubmission,
            submission_id
        )

        if not submission:
            abort(404)

        if submission.status == "approved":
            flash("This submission is already approved.")
            return redirect(
                url_for("admin_lfa_submissions")
            )

        record = LFARecord(
            year=submission.year,
            record_type=submission.submission_type,
            category_name=submission.category_name,
            person_name=submission.winner_name,
            team_name=submission.team_name,
            additional_details=submission.additional_details,
            source_information=submission.source_information,
            source_submission_id=submission.id,
        )

        db.add(record)

        submission.status = "approved"

        db.commit()

        flash("LFA submission approved.")

        return redirect(
            url_for("admin_lfa_submissions")
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


@app.route(
    "/admin/lfa/submissions/<int:submission_id>/reject",
    methods=["POST"]
)
@admin_login_required
def admin_lfa_reject(submission_id):
    db = SessionLocal()

    try:
        submission = db.get(
            LFAArchiveSubmission,
            submission_id
        )

        if not submission:
            abort(404)

        if submission.status == "approved":
            flash(
                "Approved records cannot be rejected "
                "from the submission queue."
            )

            return redirect(
                url_for("admin_lfa_submissions")
            )

        submission.status = "rejected"

        db.commit()

        flash("LFA submission rejected.")

        return redirect(
            url_for("admin_lfa_submissions")
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


@app.route(
    "/admin/lfa/submissions/<int:submission_id>/edit-approve",
    methods=["GET", "POST"]
)
@admin_login_required
def admin_lfa_edit_approve(submission_id):
    db = SessionLocal()

    try:
        submission = db.get(
            LFAArchiveSubmission,
            submission_id
        )

        if not submission:
            abort(404)

        if request.method == "POST":
            year_raw = (
                request.form.get("year") or ""
            ).strip()

            record_type = (
                request.form.get("record_type") or ""
            ).strip()

            category_name = (
                request.form.get("category_name") or ""
            ).strip()

            person_name = (
                request.form.get("person_name") or ""
            ).strip()

            team_name = (
                request.form.get("team_name") or ""
            ).strip()

            additional_details = (
                request.form.get("additional_details") or ""
            ).strip()

            source_information = (
                request.form.get("source_information") or ""
            ).strip()

            allowed_types = {
                "nomination",
                "award_winner",
                "hall_of_fame",
                "litefeet_achievement",
                "litefeet_humanitarian",
            }

            try:
                year = int(year_raw)
            except ValueError:
                year = 0

            if year not in {2023, 2024, 2025, 2026}:
                flash("Choose a valid year.")

                return redirect(
                    url_for(
                        "admin_lfa_edit_approve",
                        submission_id=submission.id,
                    )
                )

            if record_type not in allowed_types:
                flash("Choose a valid record type.")

                return redirect(
                    url_for(
                        "admin_lfa_edit_approve",
                        submission_id=submission.id,
                    )
                )

            if not category_name or not person_name:
                flash(
                    "Category/Honor and Person are required."
                )

                return redirect(
                    url_for(
                        "admin_lfa_edit_approve",
                        submission_id=submission.id,
                    )
                )

            record = LFARecord(
                year=year,
                record_type=record_type,
                category_name=category_name,
                person_name=person_name,
                team_name=team_name or None,
                additional_details=(
                    additional_details or None
                ),
                source_information=(
                    source_information or None
                ),
                source_submission_id=submission.id,
            )

            db.add(record)

            submission.status = "approved"

            db.commit()

            flash(
                "LFA submission edited and approved."
            )

            return redirect(
                url_for("admin_lfa_submissions")
            )

        return render_template(
            "admin_lfa_edit_submission.html",
            submission=submission,
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()



@app.route(
    "/admin/lfa/records/new",
    methods=["GET", "POST"]
)
@admin_login_required
def admin_lfa_new_record():
    db = SessionLocal()

    try:
        if request.method == "POST":
            year_raw = (
                request.form.get("year") or ""
            ).strip()

            record_type = (
                request.form.get("record_type") or ""
            ).strip()

            category_name = (
                request.form.get("category_name") or ""
            ).strip()

            person_name = (
                request.form.get("person_name") or ""
            ).strip()

            team_name = (
                request.form.get("team_name") or ""
            ).strip()

            additional_details = (
                request.form.get("additional_details") or ""
            ).strip()

            source_information = (
                request.form.get("source_information") or ""
            ).strip()

            allowed_types = {
                "nomination",
                "award_winner",
                "hall_of_fame",
                "litefeet_achievement",
                "litefeet_humanitarian",
            }

            try:
                year = int(year_raw)
            except ValueError:
                year = 0

            if year not in {2023, 2024, 2025, 2026}:
                flash("Choose a valid year.")
                return redirect(
                    url_for("admin_lfa_new_record")
                )

            if record_type not in allowed_types:
                flash("Choose a valid record type.")
                return redirect(
                    url_for("admin_lfa_new_record")
                )

            if not category_name or not person_name:
                flash(
                    "Category/Honor and Person are required."
                )
                return redirect(
                    url_for("admin_lfa_new_record")
                )

            record = LFARecord(
                year=year,
                record_type=record_type,
                category_name=category_name,
                person_name=person_name,
                team_name=team_name or None,
                additional_details=additional_details or None,
                source_information=source_information or None,
                source_submission_id=None,
            )

            db.add(record)
            db.commit()

            flash("Verified LFA record created.")

            return redirect(
                url_for("admin_lfa_records")
            )

        return render_template(
            "admin_lfa_record_form.html",
            record=None,
            form_title="ADD VERIFIED RECORD",
            submit_label="CREATE RECORD →",
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


@app.route(
    "/admin/lfa/records/<int:record_id>/edit",
    methods=["GET", "POST"]
)
@admin_login_required
def admin_lfa_edit_record(record_id):
    db = SessionLocal()

    try:
        record = db.get(
            LFARecord,
            record_id
        )

        if not record:
            abort(404)

        if request.method == "POST":
            year_raw = (
                request.form.get("year") or ""
            ).strip()

            record_type = (
                request.form.get("record_type") or ""
            ).strip()

            category_name = (
                request.form.get("category_name") or ""
            ).strip()

            person_name = (
                request.form.get("person_name") or ""
            ).strip()

            team_name = (
                request.form.get("team_name") or ""
            ).strip()

            additional_details = (
                request.form.get("additional_details") or ""
            ).strip()

            source_information = (
                request.form.get("source_information") or ""
            ).strip()

            allowed_types = {
                "nomination",
                "award_winner",
                "hall_of_fame",
                "litefeet_achievement",
                "litefeet_humanitarian",
            }

            try:
                year = int(year_raw)
            except ValueError:
                year = 0

            if year not in {2023, 2024, 2025, 2026}:
                flash("Choose a valid year.")
                return redirect(
                    url_for(
                        "admin_lfa_edit_record",
                        record_id=record.id
                    )
                )

            if record_type not in allowed_types:
                flash("Choose a valid record type.")
                return redirect(
                    url_for(
                        "admin_lfa_edit_record",
                        record_id=record.id
                    )
                )

            if not category_name or not person_name:
                flash(
                    "Category/Honor and Person are required."
                )
                return redirect(
                    url_for(
                        "admin_lfa_edit_record",
                        record_id=record.id
                    )
                )

            record.year = year
            record.record_type = record_type
            record.category_name = category_name
            record.person_name = person_name
            record.team_name = team_name or None
            record.additional_details = (
                additional_details or None
            )
            record.source_information = (
                source_information or None
            )

            db.commit()

            flash("Verified LFA record updated.")

            return redirect(
                url_for("admin_lfa_records")
            )

        return render_template(
            "admin_lfa_record_form.html",
            record=record,
            form_title="EDIT VERIFIED RECORD",
            submit_label="SAVE CHANGES →",
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


@app.route("/admin/lfa/records")
@admin_login_required
def admin_lfa_records():
    db = SessionLocal()

    try:
        records = (
            db.query(LFARecord)
            .order_by(
                LFARecord.year.desc(),
                LFARecord.created_at.desc(),
            )
            .all()
        )

        return render_template(
            "admin_lfa_records.html",
            records=records,
        )

    finally:
        db.close()


@app.route("/awards/hypeitup")
def hypeitup_awards():
    return render_template("hypeitup_awards.html")








BETA_FEATURE_DEFINITIONS = [
    {
        "key": "archive",
        "name": "Archive",
        "description": (
            "Explore verified LiteFeet history, "
            "records, people, groups, and sources."
        ),
        "sort_order": 10,
    },
    {
        "key": "timeline",
        "name": "Timeline",
        "description": (
            "Explore LiteFeet history across "
            "dates, years, and eras."
        ),
        "sort_order": 20,
    },
    {
        "key": "directory",
        "name": "Directory",
        "description": (
            "Browse people, teams, collectives, "
            "organizations, and other groups."
        ),
        "sort_order": 30,
    },
    {
        "key": "people",
        "name": "People",
        "description": (
            "Historical records for dancers, "
            "producers, organizers, and contributors."
        ),
        "sort_order": 40,
    },
    {
        "key": "groups",
        "name": "Groups",
        "description": (
            "Records for LiteFeet teams, producer "
            "teams, fams, collectives, and organizations."
        ),
        "sort_order": 50,
    },
    {
        "key": "contributions",
        "name": "Contributions",
        "description": (
            "Submit structured history and evidence "
            "for review by the Ledger."
        ),
        "sort_order": 60,
    },
    {
        "key": "claims",
        "name": "Claims",
        "description": (
            "Future identity and authority workflows "
            "for people and groups."
        ),
        "sort_order": 70,
    },
    {
        "key": "community_board",
        "name": "Community Board",
        "description": (
            "Community discussion for LiteFeet, "
            "battles, events, music, and history."
        ),
        "sort_order": 80,
    },
    {
        "key": "search",
        "name": "Search",
        "description": (
            "Search verified Ledger records and "
            "community discussions."
        ),
        "sort_order": 90,
    },
    {
        "key": "from_the_ledger",
        "name": "From the Ledger",
        "description": (
            "Discover verified facts and records "
            "from across LiteFeet history."
        ),
        "sort_order": 100,
    },
    {
        "key": "on_this_day",
        "name": "On This Day",
        "description": (
            "Surface verified LiteFeet history "
            "connected to today's date."
        ),
        "sort_order": 110,
    },
    {
        "key": "community_opinion",
        "name": "Community Opinion",
        "description": (
            "Clearly separated community perspectives "
            "and opinion-based features."
        ),
        "sort_order": 120,
    },
    {
        "key": "ask_the_archive",
        "name": "Ask the Archive",
        "description": (
            "Ask questions grounded in verified "
            "Ledger records and sources."
        ),
        "sort_order": 130,
    },
    {
        "key": "events",
        "name": "Events",
        "description": (
            "Explore documented LiteFeet events "
            "and their historical context."
        ),
        "sort_order": 140,
    },
    {
        "key": "battles",
        "name": "Battles",
        "description": (
            "Document battles, participants, "
            "results, footage, and history."
        ),
        "sort_order": 150,
    },
    {
        "key": "music",
        "name": "Music",
        "description": (
            "Document LiteFeet music, producers, "
            "tracks, and cultural context."
        ),
        "sort_order": 160,
    },
    {
        "key": "media",
        "name": "Media",
        "description": (
            "Organize important LiteFeet footage "
            "and media references."
        ),
        "sort_order": 170,
    },
]


def ensure_beta_feature_flags(db):
    existing = {
        item.feature_key: item
        for item in db.query(BetaFeatureFlag).all()
    }

    changed = False

    for definition in BETA_FEATURE_DEFINITIONS:
        item = existing.get(definition["key"])

        if item is None:
            item = BetaFeatureFlag(
                feature_key=definition["key"],
                name=definition["name"],
                description=definition["description"],
                visibility="placeholder",
                sort_order=definition["sort_order"],
            )

            db.add(item)
            changed = True

    if changed:
        db.commit()


def beta_feature_accessible(feature, beta_active=False):
    if feature.visibility == "public":
        return True

    if feature.visibility == "placeholder":
        return True

    if (
        feature.visibility == "beta"
        and beta_active
    ):
        return True

    return False



# ============================================================
# LITEFEET LEDGER — ADMIN BETA CONTROLS
# ============================================================

@app.route("/admin/beta")
@admin_login_required
def admin_beta_features():
    db = SessionLocal()

    try:
        ensure_beta_feature_flags(db)

        features = (
            db.query(BetaFeatureFlag)
            .order_by(
                BetaFeatureFlag.sort_order.asc(),
                BetaFeatureFlag.name.asc(),
            )
            .all()
        )

        return render_template(
            "admin_beta_features.html",
            features=features,
        )

    finally:
        db.close()


@app.route(
    "/admin/beta/<int:feature_id>/visibility",
    methods=["POST"]
)
@admin_login_required
def admin_beta_visibility(feature_id):
    db = SessionLocal()

    try:
        feature = db.get(
            BetaFeatureFlag,
            feature_id
        )

        if not feature:
            abort(404)

        visibility = (
            request.form.get("visibility") or ""
        ).strip().lower()

        allowed = {
            "private",
            "placeholder",
            "beta",
            "public",
        }

        if visibility not in allowed:
            flash("Invalid feature visibility.")

            return redirect(
                url_for("admin_beta_features")
            )

        feature.visibility = visibility

        db.commit()

        flash(
            f"{feature.name} is now "
            f"{visibility.upper()}."
        )

        return redirect(
            url_for("admin_beta_features")
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()



# ============================================================
# LITEFEET LEDGER — ADMIN BETA FEEDBACK
# ============================================================

@app.route("/admin/beta/feedback")
@admin_login_required
def admin_beta_feedback():
    db = SessionLocal()

    try:
        feedback = (
            db.query(BetaFeedback)
            .order_by(
                BetaFeedback.created_at.desc()
            )
            .all()
        )

        return render_template(
            "admin_beta_feedback.html",
            feedback=feedback,
        )

    finally:
        db.close()


@app.route(
    "/admin/beta/feedback/<int:feedback_id>/status",
    methods=["POST"]
)
@admin_login_required
def admin_beta_feedback_status(feedback_id):
    db = SessionLocal()

    try:
        item = db.get(
            BetaFeedback,
            feedback_id
        )

        if not item:
            abort(404)

        status = (
            request.form.get("status") or ""
        ).strip().lower()

        allowed = {
            "new",
            "reviewing",
            "planned",
            "resolved",
            "closed",
        }

        if status not in allowed:
            flash("Invalid feedback status.")

            return redirect(
                url_for("admin_beta_feedback")
            )

        item.status = status

        db.commit()

        flash("Feedback status updated.")

        return redirect(
            url_for("admin_beta_feedback")
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


# ============================================================
# LITEFEET LEDGER — ADMIN BETA CHANGELOG
# ============================================================

@app.route(
    "/admin/beta/changelog",
    methods=["GET", "POST"]
)
@admin_login_required
def admin_beta_changelog():
    db = SessionLocal()

    try:
        if request.method == "POST":
            title = (
                request.form.get("title") or ""
            ).strip()

            details = (
                request.form.get("details") or ""
            ).strip()

            visibility = (
                request.form.get("visibility") or ""
            ).strip().lower()

            allowed_visibility = {
                "beta",
                "public",
            }

            if not title or not details:
                flash(
                    "Title and changelog details "
                    "are required."
                )

                return redirect(
                    url_for("admin_beta_changelog")
                )

            if visibility not in allowed_visibility:
                flash(
                    "Choose Beta or Public visibility."
                )

                return redirect(
                    url_for("admin_beta_changelog")
                )

            entry = BetaChangelog(
                title=title,
                details=details,
                visibility=visibility,
                is_published=True,
            )

            db.add(entry)
            db.commit()

            flash("Changelog entry published.")

            return redirect(
                url_for("admin_beta_changelog")
            )

        entries = (
            db.query(BetaChangelog)
            .order_by(
                BetaChangelog.created_at.desc()
            )
            .all()
        )

        return render_template(
            "admin_beta_changelog.html",
            entries=entries,
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


@app.route(
    "/admin/beta/changelog/<int:entry_id>/toggle",
    methods=["POST"]
)
@admin_login_required
def admin_beta_changelog_toggle(entry_id):
    db = SessionLocal()

    try:
        entry = db.get(
            BetaChangelog,
            entry_id
        )

        if not entry:
            abort(404)

        entry.is_published = (
            not entry.is_published
        )

        db.commit()

        flash(
            "Changelog publication status updated."
        )

        return redirect(
            url_for("admin_beta_changelog")
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


# ============================================================
# LITEFEET LEDGER — BETA MODE
# ============================================================

@app.route("/beta")
def beta_home():
    db = SessionLocal()

    try:
        ensure_beta_feature_flags(db)

        features = (
            db.query(BetaFeatureFlag)
            .order_by(
                BetaFeatureFlag.sort_order.asc(),
                BetaFeatureFlag.name.asc(),
            )
            .all()
        )

        beta_active = bool(
            session.get("ledger_beta_active")
        )

        visible_features = [
            item
            for item in features
            if beta_feature_accessible(
                item,
                beta_active=beta_active
            )
        ]

        changelog_query = (
            db.query(BetaChangelog)
            .filter(
                BetaChangelog.is_published.is_(True)
            )
        )

        if not beta_active:
            changelog_query = changelog_query.filter(
                BetaChangelog.visibility == "public"
            )

        changelog = (
            changelog_query
            .order_by(
                BetaChangelog.created_at.desc()
            )
            .limit(20)
            .all()
        )

        return render_template(
            "beta_home.html",
            beta_active=beta_active,
            beta_email=session.get(
                "ledger_beta_email"
            ),
            beta_features=visible_features,
            beta_changelog=changelog,
        )

    finally:
        db.close()


@app.route("/beta/feature/<feature_key>")
def beta_feature_page(feature_key):
    db = SessionLocal()

    try:
        ensure_beta_feature_flags(db)

        feature = (
            db.query(BetaFeatureFlag)
            .filter(
                BetaFeatureFlag.feature_key
                == feature_key
            )
            .first()
        )

        if feature is None:
            abort(404)

        beta_active = bool(
            session.get("ledger_beta_active")
        )

        if feature.visibility == "private":
            abort(404)

        if (
            feature.visibility == "beta"
            and not beta_active
        ):
            flash(
                "Enter Beta Mode to access "
                "this feature."
            )

            return redirect(
                url_for("beta_home")
            )

        return render_template(
            "beta_feature.html",
            feature=feature,
            beta_active=beta_active,
        )

    finally:
        db.close()



@app.route("/beta/feedback", methods=["POST"])
def beta_submit_feedback():
    if not session.get("ledger_beta_active"):
        flash(
            "Enter Beta Mode before sending feedback."
        )

        return redirect(
            url_for("beta_home") + "#feedback"
        )

    email = (
        session.get("ledger_beta_email") or ""
    ).strip().lower()

    feature_key = (
        request.form.get("feature_key") or ""
    ).strip()

    feedback_type = (
        request.form.get("feedback_type") or ""
    ).strip().lower()

    message = (
        request.form.get("message") or ""
    ).strip()

    page_path = (
        request.form.get("page_path") or ""
    ).strip()

    allowed_types = {
        "bug",
        "idea",
        "confusing",
        "general",
    }

    if feedback_type not in allowed_types:
        feedback_type = "general"

    if not email:
        flash(
            "Your Beta email could not be found."
        )

        return redirect(
            url_for("beta_home") + "#feedback"
        )

    if not message:
        flash(
            "Tell us what you noticed first."
        )

        return redirect(
            url_for("beta_home") + "#feedback"
        )

    db = SessionLocal()

    try:
        feedback = BetaFeedback(
            email=email,
            feature_key=feature_key or None,
            feedback_type=feedback_type,
            message=message,
            page_path=page_path or None,
            status="new",
        )

        db.add(feedback)
        db.commit()

        flash(
            "Feedback received. Thank you for "
            "helping build the Ledger."
        )

        return redirect(
            url_for("beta_home") + "#feedback"
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


@app.route("/beta/enter", methods=["POST"])
def beta_enter():
    email = (
        request.form.get("email") or ""
    ).strip().lower()

    if (
        not email
        or "@" not in email
        or "." not in email.rsplit("@", 1)[-1]
    ):
        flash(
            "Enter a valid email address to join Beta."
        )

        return redirect(
            url_for("beta_home")
        )

    session["ledger_beta_active"] = True
    session["ledger_beta_email"] = email

    flash("Beta Mode is now on.")

    next_url = (
        request.form.get("next") or ""
    ).strip()

    if (
        next_url.startswith("/")
        and not next_url.startswith("//")
    ):
        return redirect(next_url)

    return redirect(
        url_for("beta_home")
    )


@app.route("/beta/exit", methods=["POST"])
def beta_exit():
    session.pop(
        "ledger_beta_active",
        None
    )

    session.pop(
        "ledger_beta_email",
        None
    )

    flash("Beta Mode is now off.")

    next_url = (
        request.form.get("next") or ""
    ).strip()

    if (
        next_url.startswith("/")
        and not next_url.startswith("//")
    ):
        return redirect(next_url)

    return redirect(
        url_for("index")
    )


# ============================================================
# LITEFEET LEDGER — NEWSLETTER SIGNUP
# ============================================================

@app.route("/newsletter/subscribe", methods=["POST"])
def newsletter_subscribe():
    email = (
        request.form.get("email", "")
        .strip()
        .lower()
    )

    if (
        not email
        or "@" not in email
        or "." not in email.rsplit("@", 1)[-1]
        or len(email) > 255
    ):
        return {
            "ok": False,
            "message": "Enter a valid email address."
        }, 400

    db = SessionLocal()

    try:
        subscriber = (
            db.query(NewsletterSubscriber)
            .filter(
                func.lower(
                    NewsletterSubscriber.email
                ) == email
            )
            .first()
        )

        if subscriber:
            if subscriber.is_active:
                return {
                    "ok": True,
                    "message": "You're already subscribed."
                }

            subscriber.is_active = True
            subscriber.unsubscribed_at = None
            subscriber.subscribed_at = datetime.utcnow()

            db.commit()

            return {
                "ok": True,
                "message": "You're subscribed again."
            }

        subscriber = NewsletterSubscriber(
            email=email,
            is_active=True
        )

        db.add(subscriber)
        db.commit()

        return {
            "ok": True,
            "message": "You're on the list."
        }

    except Exception:
        db.rollback()

        return {
            "ok": False,
            "message": (
                "We couldn't save that email right now. "
                "Please try again."
            )
        }, 500

    finally:
        db.close()

# ============================================================
# LITEFEET LEDGER — SHORT PUBLIC URLS
# ============================================================

@app.route("/dca")
@app.route("/dca/2026")
def short_dca_home():
    return redirect(
        url_for("dca_2026_home"),
        code=302,
    )


@app.route("/dca/2026/categories")
def short_dca_categories():
    return redirect(
        url_for("round1"),
        code=302,
    )


@app.route("/dca/2023")
def short_dca_2023():
    return redirect(
        url_for("dca_2023_home"),
        code=302,
    )


@app.route("/litefeet-awards")
def short_litefeet_awards():
    return redirect(
        url_for("lfa_home"),
        code=302,
    )


@app.route("/hypeitup-awards")
def short_hypeitup_awards():
    return redirect(
        url_for("hypeitup_awards"),
        code=302,
    )


# ============================================================
# LITEFEET LEDGER — LEGACY ARCHIVE URL COMPATIBILITY
# ============================================================

LEGACY_HOME_ROUTES = [
    "/about",
    "/contributor",
    "/event-affiliates",
    # /submit and /submit/success are handled by the dedicated public
    # gathering-submission routes; do not register legacy redirects first.
    "/submit/start",
    "/calendar",
    "/events",
    "/dancers",
    "/people",
    "/people/dancers",
    "/people/dancers/create",
    "/people-teams",
    "/people-and-teams",
    "/people/producers",
    "/people/teams",
    "/producers",
    "/teams",
    "/battles",
    "/ledger-review",
    "/verify",
    "/ask",
    "/community-perspectives",
    "/releases/submit",
]


ARCHIVE_PLACEHOLDERS = {
    "people": dict(title="People & dancers", description="Profiles, oral histories and the people who shape LiteFeet."),
    "teams": dict(title="Crews & teams", description="Group histories, affiliations and the collectives behind the culture."),
    "music": dict(title="Music", description="Tracks, producers and the sound of LiteFeet."),
    "battles": dict(title="Battles", description="Performances, footage and documented battle moments."),
    "events": dict(title="Events", description="Community gatherings, event history and shared memories."),
}
ARCHIVE_PLACEHOLDER_ROUTES = {
    "/people": "people", "/dancers": "people", "/people/dancers": "people",
    "/teams": "teams", "/people/teams": "teams",
    "/people-teams": "teams", "/people-and-teams": "teams",
    "/battles": "battles",
    "/events": "events", "/calendar": "events",
}


def legacy_archive_redirect():
    feature = ARCHIVE_PLACEHOLDER_ROUTES.get(request.path)
    if feature:
        return render_template("archive_placeholder.html", definition=ARCHIVE_PLACEHOLDERS[feature])
    abort(404)


for legacy_route in LEGACY_HOME_ROUTES:

    # Do not overwrite a route that the rebuild
    # already owns.
    existing = {
        rule.rule
        for rule in app.url_map.iter_rules()
    }

    if legacy_route not in existing:
        endpoint = (
            "legacy_"
            + legacy_route
                .strip("/")
                .replace("/", "_")
                .replace("-", "_")
        )

        app.add_url_rule(
            legacy_route,
            endpoint,
            legacy_archive_redirect,
            methods=["GET"],
        )


@app.route("/dancers/<path:legacy_path>")
@app.route("/people/<path:legacy_path>")
@app.route("/events/<path:legacy_path>")
@app.route("/teams/<path:legacy_path>")
@app.route("/battles/<path:legacy_path>")
@app.route("/music/<path:legacy_path>")
@app.route("/verify/<path:legacy_path>")
@app.route("/ask/<path:legacy_path>")
def legacy_archive_detail_redirect(legacy_path):
    # Preserve genuine historical URLs when the public record is known.
    from dca_rebuild.legacy_profile_routes import legacy_dancer_destination
    destination = legacy_dancer_destination(request.path)
    if destination:
        return redirect(destination, code=301)

    # A missing legacy destination is not the homepage. Let the single
    # branded not-found page offer visitors useful destinations.
    abort(404)


if __name__ == "__main__":
    app.run(debug=True, port=5001)



# ============================================================
# DCA ROUND 1 — CURRENT ADMIN DASHBOARD
# ============================================================


# ============================================================
# LITEFEET LEDGER — BETA PLACEHOLDER PAGES
# ============================================================

BETA_PLACEHOLDER_PAGES = {
    "archive": {
        "title": "ARCHIVE",
        "eyebrow": "THE RECORD",
        "description": (
            "Explore the documented history of LiteFeet "
            "through people, teams, events, awards, "
            "battles, music, media, and sourced records."
        ),
    },
    "timeline": {
        "title": "TIMELINE",
        "eyebrow": "THROUGH THE YEARS",
        "description": (
            "Follow LiteFeet history across exact dates, "
            "years, eras, major moments, and documented "
            "changes in the culture."
        ),
    },
    "directory": {
        "title": "DIRECTORY",
        "eyebrow": "PEOPLE + GROUPS",
        "description": (
            "Browse the people, teams, producer groups, "
            "fams, collectives, and organizations that "
            "make up the LiteFeet record."
        ),
    },
    "people": {
        "title": "PEOPLE",
        "eyebrow": "THE CULTURE",
        "description": (
            "Historical records for dancers, producers, "
            "organizers, creators, and other contributors "
            "to LiteFeet."
        ),
    },
    "groups": {
        "title": "GROUPS",
        "eyebrow": "TEAMS + COLLECTIVES",
        "description": (
            "Explore LiteFeet teams, producer teams, "
            "fams, collectives, organizations, and their "
            "documented histories."
        ),
    },
    "contributions": {
        "title": "CONTRIBUTE",
        "eyebrow": "HELP BUILD THE RECORD",
        "description": (
            "Submit history, corrections, sources, "
            "relationships, events, awards, and other "
            "records for Archive review."
        ),
    },
    "claims": {
        "title": "CLAIMS",
        "eyebrow": "RECORD AUTHORITY",
        "description": (
            "A future system for requesting authority "
            "over eligible person and group records "
            "without turning the Archive into social profiles."
        ),
    },
    "community_board": {
        "title": "COMMUNITY BOARD",
        "eyebrow": "TALK ABOUT THE CULTURE",
        "description": (
            "A lightweight discussion board for LiteFeet "
            "history, battles, events, music, and general "
            "community conversation."
        ),
    },
    "search": {
        "title": "SEARCH",
        "eyebrow": "FIND THE RECORD",
        "description": (
            "Search Ledger records across people, groups, "
            "awards, events, battles, music, media, "
            "aliases, and historical references."
        ),
    },
    "from_the_ledger": {
        "title": "FROM THE LEDGER",
        "eyebrow": "DISCOVER SOMETHING",
        "description": (
            "Verified facts and records surfaced from "
            "across the LiteFeet Ledger with their "
            "supporting provenance."
        ),
    },
    "on_this_day": {
        "title": "ON THIS DAY",
        "eyebrow": "LITEFEET HISTORY",
        "description": (
            "Documented LiteFeet moments connected to "
            "today's date, backed by records in the Archive."
        ),
    },
    "community_opinion": {
        "title": "COMMUNITY OPINION",
        "eyebrow": "WHAT DOES THE CULTURE THINK?",
        "description": (
            "Community responses and opinion prompts kept "
            "separate from verified historical facts."
        ),
    },
    "ask_the_archive": {
        "title": "ASK THE ARCHIVE",
        "eyebrow": "EXPLORE THE RECORD",
        "description": (
            "Ask questions about LiteFeet history and "
            "receive answers grounded in Ledger records "
            "and documented sources."
        ),
    },
    "events": {
        "title": "EVENTS",
        "eyebrow": "WHAT HAPPENED + WHAT'S NEXT",
        "description": (
            "Document LiteFeet events and eventually "
            "explore both historical and upcoming "
            "community events."
        ),
    },
    "battles": {
        "title": "BATTLES",
        "eyebrow": "THE BATTLE RECORD",
        "description": (
            "A future structured record of LiteFeet "
            "battles, participants, events, results, "
            "footage, and documented moments."
        ),
    },
    "music": {
        "title": "MUSIC",
        "eyebrow": "THE SOUND OF LITEFEET",
        "description": (
            "Document the tracks, producers, projects, "
            "and music connected to LiteFeet culture."
        ),
    },
    "media": {
        "title": "MEDIA",
        "eyebrow": "WATCH THE RECORD",
        "description": (
            "A future home for documented LiteFeet media, "
            "footage, interviews, highlights, and other "
            "historical references."
        ),
    },
}


@app.route("/explore/<feature_key>")
def beta_placeholder(feature_key):
    definition = BETA_PLACEHOLDER_PAGES.get(
        feature_key
    )

    if not definition:
        abort(404)

    db = SessionLocal()

    try:
        ensure_beta_feature_flags(db)

        flag = (
            db.query(BetaFeatureFlag)
            .filter_by(feature_key=feature_key)
            .first()
        )

        if not flag:
            abort(404)

        beta_active = bool(
            session.get("ledger_beta_active")
        )

        if not beta_feature_accessible(
            flag,
            beta_active=beta_active,
        ):
            abort(404)

        return render_template(
            "beta_placeholder.html",
            feature=flag,
            definition=definition,
            beta_active=beta_active,
        )

    finally:
        db.close()

# ============================================================
# LITEFEET LEDGER — ERA ADMIN
# ============================================================

def ledger_era_slug(value):
    value = (value or "").strip().lower()

    value = re.sub(
        r"[^a-z0-9]+",
        "-",
        value,
    )

    return value.strip("-")


def ledger_optional_year(value):
    value = (value or "").strip()

    if not value:
        return None

    try:
        year = int(value)
    except ValueError:
        raise ValueError(
            "Year must be a number."
        )

    if year < 1800 or year > 2200:
        raise ValueError(
            "Year must be between 1800 and 2200."
        )

    return year


@app.route("/admin/archive/eras")
@admin_login_required
def admin_ledger_eras():
    db = SessionLocal()

    try:
        eras = (
            db.query(LedgerEra)
            .order_by(
                LedgerEra.sort_order.asc(),
                LedgerEra.start_year.asc(),
                LedgerEra.name.asc(),
            )
            .all()
        )

        return render_template(
            "admin_ledger_eras.html",
            eras=eras,
        )

    finally:
        db.close()


@app.route(
    "/admin/archive/eras/new",
    methods=["GET", "POST"],
)
@admin_login_required
def admin_ledger_era_new():
    if request.method == "GET":
        return render_template(
            "admin_ledger_era_form.html",
            era=None,
        )

    name = (
        request.form.get("name") or ""
    ).strip()

    if not name:
        flash("Era name is required.")

        return redirect(
            url_for("admin_ledger_era_new")
        )

    try:
        start_year = ledger_optional_year(
            request.form.get("start_year")
        )

        end_year = ledger_optional_year(
            request.form.get("end_year")
        )

        sort_order = int(
            request.form.get("sort_order") or 0
        )

    except ValueError as exc:
        flash(str(exc))

        return redirect(
            url_for("admin_ledger_era_new")
        )

    if (
        start_year is not None
        and end_year is not None
        and end_year < start_year
    ):
        flash(
            "End year cannot be before start year."
        )

        return redirect(
            url_for("admin_ledger_era_new")
        )

    slug = ledger_era_slug(name)

    if not slug:
        flash(
            "Era name could not create a valid slug."
        )

        return redirect(
            url_for("admin_ledger_era_new")
        )

    status = (
        request.form.get("status") or "draft"
    ).strip().lower()

    if status not in {
        "draft",
        "published",
    }:
        status = "draft"

    db = SessionLocal()

    try:
        duplicate = (
            db.query(LedgerEra)
            .filter(
                (LedgerEra.name == name)
                | (LedgerEra.slug == slug)
            )
            .first()
        )

        if duplicate:
            flash(
                "An era with that name already exists."
            )

            return redirect(
                url_for("admin_ledger_era_new")
            )

        era = LedgerEra(
            name=name,
            slug=slug,
            description=(
                request.form.get("description")
                or ""
            ).strip() or None,
            start_year=start_year,
            end_year=end_year,
            sort_order=sort_order,
            status=status,
            source_notes=(
                request.form.get("source_notes")
                or ""
            ).strip() or None,
        )

        db.add(era)
        db.commit()

        flash("Era created.")

        return redirect(
            url_for("admin_ledger_eras")
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


@app.route(
    "/admin/archive/eras/<int:era_id>/edit",
    methods=["GET", "POST"],
)
@admin_login_required
def admin_ledger_era_edit(era_id):
    db = SessionLocal()

    try:
        era = db.get(
            LedgerEra,
            era_id,
        )

        if not era:
            abort(404)

        if request.method == "GET":
            return render_template(
                "admin_ledger_era_form.html",
                era=era,
            )

        name = (
            request.form.get("name") or ""
        ).strip()

        if not name:
            flash("Era name is required.")

            return redirect(
                url_for(
                    "admin_ledger_era_edit",
                    era_id=era.id,
                )
            )

        try:
            start_year = ledger_optional_year(
                request.form.get("start_year")
            )

            end_year = ledger_optional_year(
                request.form.get("end_year")
            )

            sort_order = int(
                request.form.get("sort_order") or 0
            )

        except ValueError as exc:
            flash(str(exc))

            return redirect(
                url_for(
                    "admin_ledger_era_edit",
                    era_id=era.id,
                )
            )

        if (
            start_year is not None
            and end_year is not None
            and end_year < start_year
        ):
            flash(
                "End year cannot be before start year."
            )

            return redirect(
                url_for(
                    "admin_ledger_era_edit",
                    era_id=era.id,
                )
            )

        slug = ledger_era_slug(name)

        duplicate = (
            db.query(LedgerEra)
            .filter(
                LedgerEra.id != era.id
            )
            .filter(
                (LedgerEra.name == name)
                | (LedgerEra.slug == slug)
            )
            .first()
        )

        if duplicate:
            flash(
                "Another era already uses that name."
            )

            return redirect(
                url_for(
                    "admin_ledger_era_edit",
                    era_id=era.id,
                )
            )

        status = (
            request.form.get("status") or "draft"
        ).strip().lower()

        if status not in {
            "draft",
            "published",
        }:
            status = "draft"

        era.name = name
        era.slug = slug

        era.description = (
            request.form.get("description")
            or ""
        ).strip() or None

        era.start_year = start_year
        era.end_year = end_year
        era.sort_order = sort_order
        era.status = status

        era.source_notes = (
            request.form.get("source_notes")
            or ""
        ).strip() or None

        db.commit()

        flash("Era updated.")

        return redirect(
            url_for("admin_ledger_eras")
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()

# ============================================================
# LITEFEET LEDGER — TIMELINE ADMIN
# ============================================================

@app.route("/admin/archive/timeline")
@admin_login_required
def admin_archive_timeline():
    era_admin_available = (
        "admin_ledger_eras"
        in app.view_functions
    )

    return render_template(
        "admin_archive_timeline.html",
        era_admin_available=era_admin_available,
    )


@app.route("/admin/analytics")
@admin_login_required
def admin_analytics():
    from collections import Counter
    from datetime import date

    period = request.args.get("period", "week")
    traffic = request.args.get("traffic", "human")
    if traffic not in ("human", "bot", "internal", "unclassified", "all"):
        abort(400)
    traffic_labels = {
        "human": "Likely Human",
        "bot": "Automated",
        "internal": "Internal / Admin",
        "unclassified": "Historical / Unknown",
        "all": "All Recorded",
    }
    today = datetime.now(ZoneInfo("America/New_York")).date()

    if period == "day":
        start_day = today
        end_day = today
    elif period == "yesterday":
        start_day = today - timedelta(days=1)
        end_day = start_day
    elif period == "month":
        start_day = today.replace(day=1)
        end_day = today
    elif period == "year":
        start_day = today.replace(month=1, day=1)
        end_day = today
    elif period == "30days":
        start_day = today - timedelta(days=29)
        end_day = today
    elif period == "90days":
        start_day = today - timedelta(days=89)
        end_day = today
    elif period == "custom":
        try:
            start_day = date.fromisoformat(request.args["start"])
            end_day = date.fromisoformat(request.args["end"])
        except (KeyError, ValueError):
            abort(400)
        if (
            start_day > end_day
            or (end_day - start_day).days > 366
            or end_day > today
        ):
            abort(400)
    else:
        period = "week"
        start_day = today - timedelta(days=6)
        end_day = today

    timezone = ZoneInfo("America/New_York")
    start_local = datetime.combine(
        start_day, datetime.min.time(), tzinfo=timezone
    )
    end_local = datetime.combine(
        end_day + timedelta(days=1),
        datetime.min.time(),
        tzinfo=timezone,
    )
    start_utc = start_local.astimezone(
        ZoneInfo("UTC")
    ).replace(tzinfo=None)
    end_utc = end_local.astimezone(
        ZoneInfo("UTC")
    ).replace(tzinfo=None)

    db = SessionLocal()
    try:
        time_filters = (
            LedgerPageView.viewed_at >= start_utc,
            LedgerPageView.viewed_at < end_utc,
        )
        # Aggregate all classified traffic without materializing bot floods in
        # memory when the default likely-human analytics view is selected.
        traffic_counts = Counter({
            (kind or "unclassified"): count
            for kind, count in (
                db.query(LedgerPageView.traffic_type, func.count(LedgerPageView.id))
                .filter(*time_filters)
                .group_by(LedgerPageView.traffic_type)
                .all()
            )
        })
        source_count = func.count(LedgerPageView.id)
        bot_sources = [
            (source or "Other automated", count)
            for source, count in (
                db.query(LedgerPageView.traffic_source, source_count)
                .filter(*time_filters, LedgerPageView.traffic_type == "bot")
                .group_by(LedgerPageView.traffic_source)
                .order_by(source_count.desc())
                .limit(20)
                .all()
            )
        ]
        # Combine historical per-request crawler records with new daily totals.
        aggregated = db.query(CrawlerDailyCount.source, func.sum(CrawlerDailyCount.count)).filter(
            CrawlerDailyCount.day >= start_local.date(),
            CrawlerDailyCount.day < end_local.date(),
        ).group_by(CrawlerDailyCount.source).all()
        from collections import Counter
        combined = Counter(dict(bot_sources))
        for source, count in aggregated:
            combined[source] += count
        bot_sources = combined.most_common(20)
        traffic_counts["bot"] += sum(count for _, count in aggregated)
        selected_views = db.query(LedgerPageView).filter(*time_filters)
        if traffic != "all":
            selected_views = selected_views.filter(
                LedgerPageView.traffic_type == traffic
            )
        rows = selected_views.order_by(LedgerPageView.viewed_at.desc()).all()

        page_counts = Counter(row.path for row in rows)
        visitor_data = {}

        for row in rows:
            record = visitor_data.setdefault(
                (row.visitor_id, row.traffic_type),
                {
                    "id": row.visitor_id,
                    "traffic_type": row.traffic_type,
                    "views": 0,
                    "visits": 0,
                    "paths": Counter(),
                    "first": row.viewed_at,
                    "last": row.viewed_at,
                },
            )
            record["views"] += 1
            record["visits"] += int(row.is_new_visit)
            record["paths"][row.path] += 1
            record["first"] = min(
                record["first"], row.viewed_at
            )
            record["last"] = max(
                record["last"], row.viewed_at
            )

        visitors = []
        for record in visitor_data.values():
            record["top_page"] = (
                record["paths"].most_common(1)[0][0]
            )
            visitors.append(record)

        visitors.sort(
            key=lambda record: record["last"],
            reverse=True,
        )
        # A separately opted-in dataset: never represent the sample as all visitors.
        engagement_query = db.query(VaultPageEngagement).filter(
            VaultPageEngagement.created_at >= start_utc,
            VaultPageEngagement.created_at < end_utc,
        )
        engagement_rows = (engagement_query.all()
                           if traffic in ("human", "all") else [])
        engagement_totals = {}
        for item in engagement_rows:
            counter = engagement_totals.setdefault(
                item.path, {"total": 0, "samples": 0})
            counter["total"] += item.active_seconds
            counter["samples"] += 1
        engagement_sample_count = len(engagement_rows)
        engagement_average_seconds = (
            round(sum(item.active_seconds for item in engagement_rows)
                  / engagement_sample_count)
            if engagement_sample_count else None
        )

        search = request.args.get("q", "").strip().lower()
        if search:
            visitors = [
                record for record in visitors
                if search in record["id"].lower()
                or search in record["top_page"].lower()
            ]

        daily_counts = Counter(
            row.viewed_at.replace(
                tzinfo=ZoneInfo("UTC")
            ).astimezone(
                timezone
            ).date()
            for row in rows
        )

        analytics_daily = []
        current_day = start_day
        while current_day <= end_day:
            analytics_daily.append({
                "date": current_day.isoformat(),
                "views": daily_counts.get(current_day, 0),
            })
            current_day += timedelta(days=1)

        # PHASE 6D ENGAGEMENT
        from collections import defaultdict

        hourly_counts = Counter()
        weekly_counts = Counter()
        monthly_counts = Counter()
        daily_visits = Counter()
        first_session_ids = set()
        repeat_session_ids = set()

        for row in rows:
            local_time = row.viewed_at.replace(
                tzinfo=ZoneInfo("UTC")
            ).astimezone(timezone)

            hourly_counts[local_time.hour] += 1

            week_start = (
                local_time.date()
                - timedelta(days=local_time.weekday())
            )
            weekly_counts[week_start] += 1

            month_key = local_time.strftime("%Y-%m")
            monthly_counts[month_key] += 1

            if row.is_new_visit:
                daily_visits[local_time.date()] += 1

        all_session_ids = set(visitor_data)
        previous_session_ids = set()

        if all_session_ids:
            previous_session_ids = {
                (visitor_id, kind)
                for (visitor_id, kind) in (
                    db.query(LedgerPageView.visitor_id, LedgerPageView.traffic_type)
                    .filter(
                        LedgerPageView.viewed_at < start_utc,
                        LedgerPageView.visitor_id.in_({
                            visitor_id for visitor_id, _ in all_session_ids
                        }),
                    )
                    .distinct()
                    .all()
                )
                if (visitor_id, kind) in all_session_ids
            }

        first_session_ids = all_session_ids - previous_session_ids
        repeat_session_ids = previous_session_ids

        analytics_hours = [
            {"hour": hour, "views": hourly_counts[hour]}
            for hour in range(24)
        ]

        analytics_weekly = []
        week_cursor = (
            start_day - timedelta(days=start_day.weekday())
        )
        while week_cursor <= end_day:
            analytics_weekly.append({
                "label": week_cursor.strftime("%b %d"),
                "views": weekly_counts[week_cursor],
            })
            week_cursor += timedelta(days=7)

        analytics_monthly = []
        month_cursor = start_day.replace(day=1)
        while month_cursor <= end_day:
            key = month_cursor.strftime("%Y-%m")
            analytics_monthly.append({
                "label": month_cursor.strftime("%b %Y"),
                "views": monthly_counts[key],
            })
            if month_cursor.month == 12:
                month_cursor = month_cursor.replace(
                    year=month_cursor.year + 1,
                    month=1,
                )
            else:
                month_cursor = month_cursor.replace(
                    month=month_cursor.month + 1
                )

        analytics_daily_visits = []
        day_cursor = start_day
        while day_cursor <= end_day:
            analytics_daily_visits.append({
                "date": day_cursor.isoformat(),
                "visits": daily_visits[day_cursor],
            })
            day_cursor += timedelta(days=1)

        busiest_hours = sorted(
            analytics_hours,
            key=lambda item: (
                -item["views"],
                item["hour"],
            ),
        )[:5]

        busiest_days = sorted(
            analytics_daily,
            key=lambda item: (
                -item["views"],
                item["date"],
            ),
        )[:5]

        return render_template(
            "admin_analytics.html",
            period=period,
            traffic=traffic,
            traffic_label=traffic_labels[traffic],
            traffic_labels=traffic_labels,
            traffic_counts=traffic_counts,
            bot_sources=bot_sources,
            raw_total_views=sum(traffic_counts.values()),
            start_day=start_day,
            end_day=end_day,
            total_views=len(rows),
            total_visits=sum(
                int(row.is_new_visit) for row in rows
            ),
            unique_visitors=len(visitor_data),
            popular_pages=page_counts.most_common(20),
            engagement_totals=engagement_totals,
            engagement_sample_count=engagement_sample_count,
            engagement_average_seconds=engagement_average_seconds,
            analytics_daily=analytics_daily,
            analytics_daily_visits=analytics_daily_visits,
            analytics_weekly=analytics_weekly,
            analytics_monthly=analytics_monthly,
            analytics_hours=analytics_hours,
            busiest_hours=busiest_hours,
            busiest_days=busiest_days,
            first_session_count=len(first_session_ids),
            repeat_session_count=len(repeat_session_ids),
            utc_timezone=ZoneInfo("UTC"),
            ny_timezone=timezone,
            visitors=visitors[:15],
            search=search,
            ledger_analytics_hour_label=ledger_analytics_hour_label,
        )
    finally:
        db.close()


@app.route("/admin/analytics/visitors")
@admin_login_required
def admin_analytics_visitors():
    from sqlalchemy import case

    page = max(1, min(request.args.get("page", 1, type=int) or 1, 100000))
    sort = request.args.get("sort", "recent")
    if sort not in ("recent", "views", "visits"):
        sort = "recent"

    search = request.args.get("q", "").strip()[:100]
    minimum = max(
        1, min(request.args.get("min_views", 1, type=int) or 1, 100000)
    )
    per_page = 25
    date_scope = ledger_analytics_date_scope()
    traffic = request.args.get("traffic", "human")
    if traffic not in ("human", "bot", "internal", "unclassified", "all"):
        abort(400)
    identity_filter = request.args.get("identity", "all")
    activity_filter = request.args.get("activity", "all")
    if identity_filter not in ("all", "verified", "maybe", "anonymous") or activity_filter not in ("all", "actions"):
        abort(400)

    db = SessionLocal()
    try:
        scoped_views = db.query(LedgerPageView)
        linked_ids = db.query(VaultAnalyticsIdentityLink.visitor_id)
        verified_ids = db.query(VisitorNumber.visitor_id).filter(VisitorNumber.authenticated_until > datetime.utcnow())
        if identity_filter == "verified":
            scoped_views = scoped_views.filter(LedgerPageView.visitor_id.in_(verified_ids))
        elif identity_filter == "maybe":
            scoped_views = scoped_views.filter(LedgerPageView.visitor_id.in_(linked_ids), ~LedgerPageView.visitor_id.in_(verified_ids))
        elif identity_filter == "anonymous":
            scoped_views = scoped_views.filter(~LedgerPageView.visitor_id.in_(linked_ids), ~LedgerPageView.visitor_id.in_(verified_ids))
        if activity_filter == "actions":
            action_ids = db.query(VisitorAction.visitor_id)
            if date_scope:
                action_ids = action_ids.filter(VisitorAction.occurred_at >= date_scope["start_utc"], VisitorAction.occurred_at < date_scope["end_utc"])
            scoped_views = scoped_views.filter(LedgerPageView.visitor_id.in_(action_ids))
        if traffic != "all":
            scoped_views = scoped_views.filter(LedgerPageView.traffic_type == traffic)

        if date_scope:
            scoped_views = scoped_views.filter(
                LedgerPageView.viewed_at >= date_scope["start_utc"],
                LedgerPageView.viewed_at < date_scope["end_utc"],
            )

        grouped = (
            scoped_views.with_entities(
                LedgerPageView.visitor_id.label("visitor_id"),
                LedgerPageView.traffic_type.label("traffic_type"),
                func.count(LedgerPageView.id).label("views"),
                func.sum(
                    case(
                        (LedgerPageView.is_new_visit.is_(True), 1),
                        else_=0,
                    )
                ).label("visits"),
                func.min(LedgerPageView.viewed_at).label("first_seen"),
                func.max(LedgerPageView.viewed_at).label("last_seen"),
            )
            .group_by(LedgerPageView.visitor_id, LedgerPageView.traffic_type)
            .having(func.count(LedgerPageView.id) >= minimum)
        )

        if search:
            import re
            number_match = re.fullmatch(r"U(\d+)", search, re.IGNORECASE)
            numbered = (db.query(VisitorNumber.visitor_id).filter(VisitorNumber.id == int(number_match.group(1)))
                        if number_match else False)
            matching_ids = (
                scoped_views.with_entities(
                    LedgerPageView.visitor_id
                )
                .filter(
                    or_(
                        LedgerPageView.visitor_id.in_(numbered) if number_match else False,
                        LedgerPageView.visitor_id.ilike("%" + search + "%"),
                        LedgerPageView.path.ilike("%" + search + "%"),
                        LedgerPageView.visitor_id.in_(db.query(VaultAnalyticsIdentityLink.visitor_id).join(DCANominationContact, DCANominationContact.submitter_hash == VaultAnalyticsIdentityLink.submitter_hash).filter(DCANominationContact.email_address.ilike("%" + search + "%"))) if traffic in ("human", "all") else False,
                    )
                )
                .distinct()
            )
            grouped = grouped.filter(
                LedgerPageView.visitor_id.in_(matching_ids)
            )

        results = grouped.subquery()
        total = db.query(func.count()).select_from(results).scalar() or 0
        query = db.query(results)

        if sort == "views":
            query = query.order_by(
                results.c.views.desc(),
                results.c.last_seen.desc(),
                results.c.visitor_id,
            )
        elif sort == "visits":
            query = query.order_by(
                results.c.visits.desc(),
                results.c.last_seen.desc(),
                results.c.visitor_id,
            )
        else:
            query = query.order_by(
                results.c.last_seen.desc(),
                results.c.visitor_id,
            )

        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        visitors = (
            query.offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )

        human_ids = {item.visitor_id for item in visitors if item.traffic_type == "human"}
        linked_emails = dict(db.query(VaultAnalyticsIdentityLink.visitor_id, DCANominationContact.email_address).join(DCANominationContact, DCANominationContact.submitter_hash == VaultAnalyticsIdentityLink.submitter_hash).filter(VaultAnalyticsIdentityLink.visitor_id.in_(human_ids)).all()) if human_ids else {}
        numbers = {}
        states = {}
        for item in visitors:
            number = ensure_number(db, item.visitor_id)
            numbers[item.visitor_id] = display_number(number.id)
            states[item.visitor_id] = ("Verified" if number.authenticated_until and number.authenticated_until > datetime.utcnow()
                else "Maybe" if item.visitor_id in linked_emails else "Anonymous")
        db.commit()
        return render_template(
            "admin_analytics_visitors.html",
            numbers=numbers, identity_states=states, identity_filter=identity_filter, activity_filter=activity_filter,
            linked_emails=linked_emails,
            traffic=traffic,
            visitors=visitors,
            total=total,
            page=page,
            total_pages=total_pages,
            sort=sort,
            search=search,
            minimum=minimum,
            date_scope=date_scope,
            ny_timezone=ZoneInfo("America/New_York"),
            utc_timezone=ZoneInfo("UTC"),
        )
    finally:
        db.close()


@app.route("/admin/analytics/visitors/<visitor_id>")
@admin_login_required
def admin_analytics_visitor(visitor_id):
    if (
        len(visitor_id) != 32
        or any(c not in "0123456789abcdef" for c in visitor_id)
    ):
        abort(404)

    page = max(1, min(request.args.get("page", 1, type=int) or 1, 100000))
    per_page = 50
    date_scope = ledger_analytics_date_scope()
    traffic = request.args.get("traffic", "all")
    if traffic not in ("human", "bot", "internal", "unclassified", "all"):
        abort(400)

    db = SessionLocal()
    try:
        base = db.query(LedgerPageView).filter(
            LedgerPageView.visitor_id == visitor_id
        )
        if traffic != "all":
            base = base.filter(LedgerPageView.traffic_type == traffic)
        if date_scope:
            base = base.filter(
                LedgerPageView.viewed_at >= date_scope["start_utc"],
                LedgerPageView.viewed_at < date_scope["end_utc"],
            )

        total = base.count()
        if not total:
            abort(404)

        visits = base.filter(
            LedgerPageView.is_new_visit.is_(True)
        ).count()

        first_seen = base.with_entities(
            func.min(LedgerPageView.viewed_at)
        ).scalar()

        last_seen = base.with_entities(
            func.max(LedgerPageView.viewed_at)
        ).scalar()

        top_pages = (
            base.with_entities(
                LedgerPageView.path,
                func.count(LedgerPageView.id).label("views"),
            )
            .group_by(LedgerPageView.path)
            .order_by(func.count(LedgerPageView.id).desc())
            .limit(20)
            .all()
        )

        engagement_base = db.query(VaultPageEngagement).filter_by(visitor_id=visitor_id)
        if date_scope:
            engagement_base = engagement_base.filter(
                VaultPageEngagement.created_at >= date_scope["start_utc"],
                VaultPageEngagement.created_at < date_scope["end_utc"],
            )
        recorded = engagement_base.all() if traffic in ("all","human") else []
        engagement_count = len(recorded)
        average_active_seconds = (
            round(sum(item.active_seconds for item in recorded)/engagement_count)
            if engagement_count else None
        )
        engagement_pages = {}
        for item in recorded:
            entry = engagement_pages.setdefault(
                item.path, {"path":item.path, "total":0, "samples":0})
            entry["total"] += item.active_seconds
            entry["samples"] += 1
        engagement_pages = sorted(
            engagement_pages.values(), key=lambda item: (-item["total"],item["path"])
        )
        identity = db.get(VaultAnalyticsIdentityLink, visitor_id)
        verified_profile_email = None
        if identity and traffic in ("all","human"):
            contact = db.get(DCANominationContact, identity.submitter_hash)
            verified_profile_email = contact.email_address if contact else None

        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)

        activity = (
            base.order_by(
                LedgerPageView.viewed_at.desc(),
                LedgerPageView.id.desc(),
            )
            .offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )

        return render_template(
            "admin_analytics_visitor.html",
            visitor_id=visitor_id,
            actions=db.query(VisitorAction).filter_by(visitor_id=visitor_id).order_by(VisitorAction.occurred_at.desc()).limit(100).all(),
            display_id=display_number((db.query(VisitorNumber).filter_by(visitor_id=visitor_id).first() or VisitorNumber()).id),
            traffic=traffic,
            traffic_type=(activity[0].traffic_type if activity else "unclassified"),
            traffic_source=(activity[0].traffic_source if activity else None),
            total=total,
            visits=visits,
            engagement_count=engagement_count,
            engagement_pages=engagement_pages,
            average_active_seconds=average_active_seconds,
            verified_profile_email=verified_profile_email,
            first_seen=first_seen,
            last_seen=last_seen,
            top_pages=top_pages,
            activity=activity,
            page=page,
            total_pages=total_pages,
            date_scope=date_scope,
            ny_timezone=ZoneInfo("America/New_York"),
            utc_timezone=ZoneInfo("UTC"),
        )
    finally:
        db.close()


# PHASE 6E.1 UNIFIED DATE FILTERS
def ledger_analytics_date_scope():
    from datetime import date

    start_text = request.args.get("start", "").strip()
    end_text = request.args.get("end", "").strip()

    if not start_text and not end_text:
        return None

    if not start_text or not end_text:
        abort(400)

    try:
        def parse_day(value):
            try:
                return date.fromisoformat(value)
            except ValueError:
                return datetime.strptime(value, "%m-%d-%Y").date()
        start_day = parse_day(start_text)
        end_day = parse_day(end_text)
    except ValueError:
        abort(400)

    today = datetime.now(ZoneInfo("America/New_York")).date()

    if (
        start_day > end_day
        or (end_day - start_day).days > 366
        or end_day > today
    ):
        abort(400)

    timezone = ZoneInfo("America/New_York")
    utc = ZoneInfo("UTC")

    start_local = datetime.combine(
        start_day, datetime.min.time(), tzinfo=timezone
    )
    end_local = datetime.combine(
        end_day + timedelta(days=1),
        datetime.min.time(),
        tzinfo=timezone,
    )

    return {
        "start_day": start_day,
        "end_day": end_day,
        "start_utc": start_local.astimezone(utc).replace(
            tzinfo=None
        ),
        "end_utc": end_local.astimezone(utc).replace(
            tzinfo=None
        ),
    }


def ledger_analytics_hour_label(hour):
    hour = int(hour) % 24
    return f"{hour % 12 or 12}:00 {'AM' if hour < 12 else 'PM'}"

# LITEFEET_PHASE9B_RESULTS_AND_CLOSED_BALLOT_2026

# LITEFEET_PHASE9C_ADMIN_WORKSPACE_2026

# LITEFEET_PHASE9D_TOP25_NOMINATIONS

# LITEFEET_SEO_PHASE_1
from dca_rebuild.seo import register_seo
register_seo(app)

# LITEFEET_PHASE9E_DAILY_NOMINATIONS
from dca_rebuild.phase9e import install_phase9e
install_phase9e(app, globals())

# Deliberate release gate: verify mailbox access before opening private history.
if os.environ.get("DCA_2026_VERIFIED_EMAIL_ENABLED") == "true":
    from dca_rebuild.email_verification import install_email_verification
    install_email_verification(app, SessionLocal, private_hash)
if (os.environ.get("DCA_2026_FOLLOWUPS_ENABLED") == "true"
    and os.environ.get("DCA_2026_VERIFIED_EMAIL_ENABLED") == "true"):
    from dca_rebuild.nomination_followups import install_nomination_followups
    install_nomination_followups(app, SessionLocal)

# Read-only public section navigation; existing business handlers are unchanged.
from dca_rebuild.host_access import install_host_access
install_host_access(app, globals())

from dca_rebuild.battle_polls import install_battle_polls
install_battle_polls(app, globals())

from dca_rebuild.information_architecture import install_information_architecture
install_information_architecture(app, globals())

# Separate general archival submissions from event/calendar submissions.
from dca_rebuild.archive_contributions import install_archive_contributions
install_archive_contributions(app, globals())

# Moderated public submissions for battles, labs, link-ups, classes and workshops.
from dca_rebuild.gathering_submissions import install_gathering_submissions
install_gathering_submissions(app, globals())

# Dedicated community calendar replaces the legacy /calendar placeholder.
from dca_rebuild.calendar_pages import install_calendar_pages
install_calendar_pages(app, globals())


# Public music routes must be registered against the deployed app, not the
# original app.py legacy template. Keep other legacy routes unchanged.
from dca_rebuild.music_public import install_music_public
install_music_public(app, engine)


# Sitewide browser identity, social previews and Instagram-ready sharing.
from dca_rebuild.share_sitewide import install_sharing
install_sharing(app)

from dca_rebuild.share_awards import install_award_sharing
install_award_sharing(app)

# Unified admin overview, pending review queue, development workspace and feedback.
from dca_rebuild.admin_workspace import install_admin_workspace
install_admin_workspace(app, globals())
from dca_rebuild.admin_activity import install_admin_activity
install_admin_activity(app, globals())

# Separate current DCA 2026 administration from historical category survey.
from dca_rebuild.dca_admin_workspace import install_dca_admin_workspace
install_dca_admin_workspace(app, globals())

# Streamlined 2026 category moderation; old ballot tools live in the archive.
from dca_rebuild.category_review_queue import install_category_review_queue
install_category_review_queue(app, globals())


# Proposed LiteFeet World Record community initiative and private interest roster.
from dca_rebuild.world_record import install_world_record
install_world_record(app, globals())


# Every unknown route, including old URLs without a valid destination, uses
# the same branded 404 page. Return 404 (not a redirect or a soft 404) so
# search engines can remove genuinely missing URLs from their index.
@app.errorhandler(404)
def vault_missing_url(error):
    return render_template("error_404.html"), 404, {"X-Robots-Tag": "noindex, follow"}


# Public profile Walls: admin/owner moderation and permanent resolution history.
from dca_rebuild.profile_wall import install_profile_wall
install_profile_wall(app, SessionLocal, private_hash, admin_login_required)

# Claims require verified mailboxes and administrator approval before owner access.
from dca_rebuild.profile_claims import install_profile_claims
install_profile_claims(app, SessionLocal)

# Editable owner presentation; admin approval before public publication.
from dca_rebuild.profile_owner_editor import install_profile_owner_editor
install_profile_owner_editor(app, SessionLocal, admin_login_required)

# Readable public aliases; existing record, submission and admin routes persist.
from dca_rebuild.public_urls import install_clean_public_urls
install_clean_public_urls(app, SessionLocal)


from dca_rebuild.final_voting import install_final_voting
install_final_voting(app, globals())

# Use the existing verified mailbox identity for sitewide participation.
if os.environ.get("DCA_2026_VERIFIED_EMAIL_ENABLED") == "true":
    from dca_rebuild.sitewide_accounts import install_sitewide_accounts
    install_sitewide_accounts(app, SessionLocal, private_hash)


# Editorial tools on the active Vault application.
from dca_rebuild.editorial import register_writeups
register_writeups(app, engine, private_hash)


# Recover previously submitted, verified legacy requests into the ordinary
# moderation queue. Run only on the production Vault, after all public data
# providers are registered. A failed recovery must not take the site offline.
if os.environ.get("RENDER_SERVICE_ID") == "srv-d8dha142m8qs7388c91g":
    try:
        app.extensions["recover_legacy_pending_claims"]()
    except Exception:
        app.logger.exception("Legacy profile claim recovery failed")

# Shared presentation and sidebar for public and administrative HTML pages.
from dca_rebuild.vault_presentation import install_vault_presentation
install_vault_presentation(app)
