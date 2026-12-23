"""Unified private Admin Overview and development workflow for The LiteFeet Vault.

Reuses existing moderation models and routes rather than modifying their records.
All queue views are authenticated; new feedback stays private until reviewed.
"""
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import secrets
import os
import requests

from flask import abort, flash, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import or_, Column, Integer, String, Text, DateTime
from dca_rebuild.models import Base, DCANominationContact
from dca_rebuild.email_verification import verified_nominator_hash

from dca_rebuild.models import (
    VaultGatheringSubmission, LFAArchiveSubmission, DCANewCategorySuggestion,
    DCANominee, BetaFeedback, VaultArchiveVerification, LockInCardRequest,
    VaultDevelopmentItem, VaultDevelopmentFeedback, VaultArchiveContribution,
)
from dca_rebuild.phase9e import NomineeQualificationReason9E
from dca_rebuild.profile_claims import VaultProfileClaim
from dca_rebuild.profile_owner_editor import VaultProfileEditRequest
from dca_rebuild.profile_wall import VaultProfileWallPost
from dca_rebuild.final_voting import START, now as final_voting_now
from dca_rebuild.dca_outreach import nomination_only_emails

class VaultFeedbackReply(Base):
    __tablename__ = "vault_feedback_replies"
    id = Column(Integer, primary_key=True)
    feedback_id = Column(Integer, nullable=False, index=True)
    recipient = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    status = Column(String(20), nullable=False, default="pending")


def feedback_time(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("UTC"))
    return value.astimezone(ZoneInfo("America/New_York")).strftime("%b %d, %Y %I:%M:%S %p %Z")


AREAS = ("site", "archive", "awards", "events", "music", "lock-in", "other")
DEVELOPMENT_STATES = ("needs_review", "needs_work", "planned", "active", "done", "not_planned")
FEEDBACK_STATES = ("new", "reviewed", "dismissed", "converted")
PAGE_SIZE = 10
# Count actionable review work only; historical DCA category suggestions remain
# accessible in the Round 1 archive but are not active review work.
PENDING_REVIEW_SOURCES = (
 ("Events", VaultGatheringSubmission, "status", "pending", "admin_vault_gatherings", {}),
 ("DCA nominees", DCANominee, "moderation_status", "pending", "admin_dca_nominations", {}),
 ("DCA qualification reasons", NomineeQualificationReason9E, "moderation_status", "pending", "phase9e_admin_qualification_reasons", {}),
 ("LiteFeet Awards", LFAArchiveSubmission, "status", "pending", "admin_lfa_submissions", {}),
 ("Archive", VaultArchiveVerification, "moderation_status", "pending", "admin_vault_auxiliary_review", {"source": "archive"}),
 ("Archive submissions", VaultArchiveContribution, "status", "pending", "admin_archive_contributions", {}),
 ("Lock In", LockInCardRequest, "status", "pending", "admin_vault_auxiliary_review", {"source": "lock-in"}),
 ("Beta feedback", BetaFeedback, "status", "new", "admin_beta_feedback", {}),
 ("Website feedback", VaultDevelopmentFeedback, "status", "new", "admin_vault_development", {}),
 ("Profile Walls", VaultProfileWallPost, "status", "pending", "admin_profile_walls", {"view": "pending"}),
 ("Profile Claims", VaultProfileClaim, "status", "pending", "admin_profile_claims", {"view": "pending"}),
 ("Profile Edits", VaultProfileEditRequest, "status", "pending", "admin_profile_edits", {}),
)

def _pending_review_summary(db):
    items, total = [], 0
    for name, model, status_field, pending_value, endpoint, kwargs in PENDING_REVIEW_SOURCES:
        if final_voting_now() >= START and model in (DCANominee, NomineeQualificationReason9E):
            continue
        count = db.query(model).filter(getattr(model, status_field) == pending_value).count()
        total += count
        if count:
            items.append({"name": name, "count": count, "url": url_for(endpoint, **kwargs)})
    return total, items


def _admin_token():
    if "vault_admin_workspace_csrf" not in session:
        session["vault_admin_workspace_csrf"] = secrets.token_urlsafe(32)
    return session["vault_admin_workspace_csrf"]


def _require_admin_token():
    token = session.get("vault_admin_workspace_csrf")
    submitted = request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(str(token), submitted):
        abort(400)


def _clamp_page():
    try:
        page = int(request.args.get("page", "1"))
    except (TypeError, ValueError):
        abort(400)
    if page < 1 or page > 10000:
        abort(400)
    return page


def install_admin_workspace(app, ns):
    # Read the active session factory at request time for isolated test databases.
    admin_required = ns["admin_login_required"]
    from dca_rebuild.campaigns import install_campaigns
    install_campaigns(app, ns, admin_required, _admin_token, _require_admin_token)
    VaultFeedbackReply.__table__.create(bind=ns["SessionLocal"].kw["bind"], checkfirst=True)


    @app.get("/admin/communications", endpoint="admin_vault_communications")
    @admin_required
    def communications():
        import json
        from sqlalchemy import text
        q = request.args.get("q", "").strip()[:200].lower()
        status = request.args.get("status", "all")
        if status not in ("all", "subscribed", "unknown", "suppressed", "outreach"):
            abort(400)
        participation = request.args.get("participation", "all")
        if participation not in ("all", "nomination_only"):
            abort(400)
        page = max(1, request.args.get("page", 1, type=int))
        sql = """WITH sources AS (
            SELECT email, 'Registered account' AS source, 0 AS verified, 0 AS subscribed, 0 AS suppressed FROM archive_users
            UNION ALL SELECT email_address, 'Verification', CASE WHEN used_at IS NOT NULL THEN 1 ELSE 0 END, 0, 0 FROM vault_email_verification_codes
            UNION ALL SELECT email_address, 'Nomination contact', 0, 0, 0 FROM ledger_dca_nomination_contacts
            UNION ALL SELECT submitter_email, 'Nomination entry', 0, 0, 0 FROM ledger_dca_nomination_entries
            UNION ALL SELECT email, 'DCA round submission', 0, 0, 0 FROM dca_category_round_submissions
            UNION ALL SELECT email, 'Newsletter', 0, CASE WHEN is_active IS TRUE AND unsubscribed_at IS NULL THEN 1 ELSE 0 END, CASE WHEN is_active IS NOT TRUE OR unsubscribed_at IS NOT NULL THEN 1 ELSE 0 END FROM ledger_newsletter_subscribers
            UNION ALL SELECT value, 'Historical Vault & DCA Community', 0, 0, 0 FROM jsonb_array_elements_text(CAST(:historical AS jsonb))
            UNION ALL SELECT value, 'Delivery failure', 0, 0, 1 FROM jsonb_array_elements_text(CAST(:bounced AS jsonb))

            UNION ALL SELECT contact_email, 'Archive contribution', 0, 0, 0 FROM vault_archive_contributions
            UNION ALL SELECT contact_email, 'Website feedback', 0, 0, 0 FROM vault_development_feedback
            UNION ALL SELECT contact_email, 'Event submission', 0, 0, 0 FROM vault_gathering_submissions
            UNION ALL SELECT submitter_email, 'LFA archive', 0, 0, 0 FROM ledger_lfa_archive_submissions
            UNION ALL SELECT submitter_email, 'LFA archive', 0, 0, 0 FROM lfa_archive_submissions
            UNION ALL SELECT email, 'Beta feedback', 0, 0, 0 FROM ledger_beta_feedback
            UNION ALL SELECT email, 'World record interest', 0, 0, 0 FROM vault_world_record_interests
            UNION ALL SELECT email_address, 'DCA category suggestion', 0, 0, 0 FROM ledger_dca_category_suggestion_submissions
            UNION ALL SELECT contact_email, 'Lock In request', 0, 0, 0 FROM vault_lock_in_card_requests
            UNION ALL SELECT email, 'Host account', 0, 0, 0 FROM vault_host_accounts
            UNION ALL SELECT v.email_address, 'Profile claim', 0, 0, 0 FROM vault_profile_claims c JOIN vault_email_verification_codes v ON v.email_hash=c.claimant_hash AND v.used_at IS NOT NULL
        ) SELECT lower(trim(email)) AS email, string_agg(DISTINCT source, ', ' ORDER BY source) AS sources,
            max(verified) AS verified, max(subscribed) AS subscribed, max(suppressed) AS suppressed
            FROM sources WHERE email IS NOT NULL AND trim(email) <> '' GROUP BY lower(trim(email)) ORDER BY lower(trim(email))"""
        historical = json.loads(os.environ.get("VAULT_HISTORICAL_CONTACTS_JSON", "[]"))
        bounced = json.loads(os.environ.get("VAULT_BOUNCED_CONTACTS_JSON", "[]"))
        with ns["SessionLocal"]() as db:
            rows = [dict(row) for row in db.execute(text(sql), {"historical": json.dumps(historical), "bounced": json.dumps(bounced)}).mappings()]
            nomination_only = nomination_only_emails(db)
        # Only link identity fields through recorded email/account relationships.
        identity_sql = """WITH identities AS (
          SELECT lower(trim(v.email_address)) AS email, i.first_name, i.last_name, NULL::text AS dance_name, NULL::text AS location, NULL::text AS team
          FROM vault_profile_claim_identities i JOIN vault_profile_claims c ON c.id=i.claim_id
          JOIN vault_email_verification_codes v ON v.email_hash=c.claimant_hash AND v.used_at IS NOT NULL
          UNION ALL SELECT lower(trim(u.email)), NULL, NULL, p.dance_name, p.borough_scene, p.team_affiliation
          FROM archive_users u JOIN dancer_profiles p ON p.claimed_by_user_id=u.id OR p.user_id=u.id
          UNION ALL SELECT lower(trim(email)), NULL, NULL, dance_name, borough, team FROM vault_world_record_interests
        ) SELECT email, string_agg(DISTINCT NULLIF(trim(first_name),''), ' / ') AS first_name,
          string_agg(DISTINCT NULLIF(trim(last_name),''), ' / ') AS last_name,
          string_agg(DISTINCT NULLIF(trim(dance_name),''), ' / ') AS dance_name,
          string_agg(DISTINCT NULLIF(trim(location),''), ' / ') AS location,
          string_agg(DISTINCT NULLIF(trim(team),''), ' / ') AS team FROM identities GROUP BY email"""
        with ns["SessionLocal"]() as db:
            identities = {i["email"]: dict(i) for i in db.execute(text(identity_sql)).mappings()}
        for row in rows:
            for field in ("first_name", "last_name", "dance_name", "location", "team"):
                row[field] = identities.get(row["email"], {}).get(field) or ""
        demographic_counts = {}
        for field in ("location", "team"):
            counts = {}
            for row in rows:
                value = row[field] or "Not recorded"
                counts[value] = counts.get(value, 0) + 1
            demographic_counts[field] = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:15]
        sort = request.args.get("sort", "email")
        direction = request.args.get("direction", "asc")
        if sort not in ("email", "first_name", "last_name", "dance_name", "location", "team", "sources", "verified", "subscribed") or direction not in ("asc", "desc"):
            abort(400)
        location = request.args.get("location", "")[:200]
        team = request.args.get("team", "")[:200]
        def is_outreach(row):
            return "Historical Vault & DCA Community" in row["sources"]
        stats = dict(total=len(rows), verified=sum(r["verified"] for r in rows),
                     subscribed=sum(bool(r["subscribed"] and not r["suppressed"]) for r in rows),
                     suppressed=sum(r["suppressed"] for r in rows), outreach=sum(is_outreach(r) for r in rows))
        filters = {"all": lambda r: True, "subscribed": lambda r: r["subscribed"] and not r["suppressed"],
                   "unknown": lambda r: not r["subscribed"] and not r["suppressed"],
                   "suppressed": lambda r: r["suppressed"], "outreach": is_outreach}
        nomination_only_count = sum(r["email"] in nomination_only for r in rows)
        rows = [r for r in rows if filters[status](r) and (participation == "all" or r["email"] in nomination_only) and (not location or location == r["location"]) and (not team or team == r["team"]) and any(q in str(r[f]).lower() for f in ("email","sources","first_name","last_name","dance_name","location","team"))]
        rows.sort(key=lambda r: str(r[sort]).casefold(), reverse=direction=="desc")
        matching_emails = [r["email"] for r in rows if not r["suppressed"]]
        total = len(rows)
        pages = max(1, (total + 24) // 25)
        page = min(page, pages)
        response = app.make_response(render_template("admin_communications.html", stats=stats, rows=rows[(page-1)*25:page*25], q=q, status=status, total=total, page=page, pages=pages, sort=sort, direction=direction, location=location, team=team, demographic_counts=demographic_counts, matching_emails=matching_emails, participation=participation, nomination_only_count=nomination_only_count, csrf_token=_admin_token()))
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/admin/review-queue", endpoint="admin_vault_review_queue")
    @admin_required
    def admin_review_queue():
        return redirect(url_for("admin_dashboard") + "#needs-attention", code=303)

    @app.get("/admin/review-records", endpoint="admin_vault_auxiliary_review")
    @admin_required
    def auxiliary_review():
        source = request.args.get("source") or "all"
        if source not in ("all", "archive", "lock-in"):
            abort(400)
        with ns["SessionLocal"]() as db:
            archive = db.query(VaultArchiveVerification).filter_by(
                moderation_status="pending").order_by(
                VaultArchiveVerification.created_at.asc()).limit(100).all() if source != "lock-in" else []
            cards = db.query(LockInCardRequest).filter_by(
                status="pending").order_by(
                LockInCardRequest.created_at.asc()).limit(100).all() if source != "archive" else []
            archive_rows = [dict(id=x.id, slug=x.record_slug, vote=x.vote,
                                 explanation=x.explanation, at=x.created_at) for x in archive]
            card_rows = [dict(id=x.id, name=x.card_name, kind=x.card_type,
                              details=x.details_json, source=x.source_url,
                              at=x.created_at) for x in cards]
        return render_template("admin_workspace_auxiliary.html", archive=archive_rows,
                               cards=card_rows, source=source, csrf_token=_admin_token())

    @app.post("/admin/review-records/<source>/<int:record_id>", endpoint="admin_vault_auxiliary_decision")
    @admin_required
    def auxiliary_decision(source, record_id):
        _require_admin_token()
        decision = request.form.get("decision")
        if source not in ("archive", "lock-in") or decision not in ("approved", "rejected"):
            abort(400)
        model = VaultArchiveVerification if source == "archive" else LockInCardRequest
        status_field = "moderation_status" if source == "archive" else "status"
        with ns["SessionLocal"].begin() as db:
            entry = db.get(model, record_id)
            if entry is None:
                abort(404)
            if getattr(entry, status_field) != "pending":
                abort(400)
            setattr(entry, status_field, decision)
            if source == "lock-in":
                entry.reviewed_at = datetime.utcnow()
            else:
                entry.updated_at = datetime.utcnow()
        flash("Record review saved.", "admin")
        return redirect(url_for("admin_vault_auxiliary_review", source=source), code=303)

    @app.get("/admin/development", endpoint="admin_vault_development")
    @admin_required
    def admin_development():
        state = request.args.get("status", "all")
        area = request.args.get("area", "all")
        if state not in ("all",) + DEVELOPMENT_STATES or area not in ("all",) + AREAS:
            abort(400)
        page = _clamp_page()
        with ns["SessionLocal"]() as db:
            q = db.query(VaultDevelopmentItem)
            if state != "all":
                q = q.filter(VaultDevelopmentItem.status == state)
            if area != "all":
                q = q.filter(VaultDevelopmentItem.area == area)
            total = q.count()
            items = q.order_by(VaultDevelopmentItem.updated_at.desc(),
                               VaultDevelopmentItem.id.desc()).offset(
                                   (page - 1) * PAGE_SIZE).limit(PAGE_SIZE).all()
            feedback = db.query(VaultDevelopmentFeedback).filter(
                VaultDevelopmentFeedback.status == "new").order_by(
                VaultDevelopmentFeedback.created_at.asc(),
                VaultDevelopmentFeedback.id.asc()).limit(25).all()
            replies = {row.id: db.query(VaultFeedbackReply).filter_by(feedback_id=row.id).order_by(VaultFeedbackReply.id.desc()).all() for row in feedback}
            counts = {s: db.query(VaultDevelopmentItem).filter_by(status=s).count()
                      for s in DEVELOPMENT_STATES}
        return render_template("admin_workspace_development.html", items=items,
                               feedback=feedback, replies=replies, feedback_time=feedback_time, counts=counts, total=total,
                               state=state, area=area, page=page,
                               pages=(total + PAGE_SIZE - 1) // PAGE_SIZE,
                               states=DEVELOPMENT_STATES, areas=AREAS,
                               csrf_token=_admin_token())

    @app.post("/admin/development/create", endpoint="admin_vault_development_create")
    @admin_required
    def development_create():
        _require_admin_token()
        title = (request.form.get("title") or "").strip()[:240]
        details = (request.form.get("description") or "").strip()[:3000]
        area = request.form.get("area") or "site"
        if len(title) < 3 or area not in AREAS:
            abort(400)
        with ns["SessionLocal"].begin() as db:
            db.add(VaultDevelopmentItem(title=title, description=details or None,
                                        area=area, status="needs_review"))
        flash("Development item created.", "admin")
        return redirect(url_for("admin_vault_development"), code=303)

    @app.post("/admin/development/<int:item_id>/status", endpoint="admin_vault_development_status")
    @admin_required
    def development_status(item_id):
        _require_admin_token()
        state = request.form.get("status")
        if state not in DEVELOPMENT_STATES:
            abort(400)
        with ns["SessionLocal"].begin() as db:
            item = db.get(VaultDevelopmentItem, item_id)
            if item is None:
                abort(404)
            item.status = state
            item.updated_at = datetime.utcnow()
        flash("Development status saved.", "admin")
        return redirect(url_for("admin_vault_development"), code=303)

    @app.post("/admin/development/feedback/<int:feedback_id>/reply",
              endpoint="admin_vault_feedback_reply")
    @admin_required
    def feedback_reply(feedback_id):
        _require_admin_token()
        message = (request.form.get("message") or "").strip()
        if not message or len(message) > 3000:
            abort(400)
        with ns["SessionLocal"].begin() as db:
            entry = db.get(VaultDevelopmentFeedback, feedback_id)
            if not entry:
                abort(404)
            if not entry.contact_email:
                flash("No contact email was recorded for this feedback.", "admin")
                return redirect(url_for("admin_vault_development") + "#community-feedback", code=303)
            recipient = entry.contact_email
            title = entry.title
            reply = VaultFeedbackReply(feedback_id=feedback_id, recipient=recipient, message=message)
            db.add(reply)
            db.flush()
            reply_id = reply.id
        sent = False
        try:
            key = os.getenv("RESEND_API_KEY", "").strip()
            sender = os.getenv("RESEND_FROM_EMAIL", "").strip()
            if not key or not sender:
                raise ValueError("Email unavailable")
            response = requests.post("https://api.resend.com/emails",
                json={"from": sender, "to": [recipient], "subject": "LiteFeet Vault feedback #" + str(feedback_id),
                      "text": "Regarding your feedback: " + title + "\\n\\n" + message},
                headers={"Authorization": "Bearer " + key, "Idempotency-Key": "vault-feedback-reply-" + str(reply_id)},
                timeout=10)
            response.raise_for_status()
            sent = True
        except (requests.RequestException, ValueError):
            app.logger.warning("Feedback reply delivery failed: %s", reply_id)
        with ns["SessionLocal"].begin() as db:
            db.get(VaultFeedbackReply, reply_id).status = "sent" if sent else "failed"
        flash("Reply emailed." if sent else "Reply saved but email delivery failed.", "admin")
        return redirect(url_for("admin_vault_development") + "#community-feedback", code=303)

    @app.post("/admin/development/feedback/<int:feedback_id>/decision",
              endpoint="admin_vault_feedback_decision")
    @admin_required
    def feedback_decision(feedback_id):
        _require_admin_token()
        decision = request.form.get("decision")
        if decision not in ("reviewed", "dismissed", "converted"):
            abort(400)
        with ns["SessionLocal"].begin() as db:
            entry = db.get(VaultDevelopmentFeedback, feedback_id)
            if entry is None:
                abort(404)
            if entry.status != "new":
                abort(400)
            if decision == "converted":
                db.add(VaultDevelopmentItem(
                    title=entry.title, description=entry.details, area=entry.area,
                    status="needs_review", source_feedback_id=entry.id))
            entry.status = decision
            entry.reviewed_at = datetime.utcnow()
        flash("Feedback reviewed.", "admin")
        return redirect(url_for("admin_vault_development"), code=303)

    @app.route("/feedback/development", methods=["GET", "POST"],
               endpoint="vault_development_feedback_public")
    def public_feedback():
        modal = request.headers.get("X-Vault-Report") == "1"
        if request.method == "GET":
            token = secrets.token_urlsafe(32)
            session["vault_development_feedback_csrf"] = token
            if modal:
                response = jsonify(csrf_token=token)
                response.headers["Cache-Control"] = "private, no-store"
                return response
            return render_template("vault_development_feedback.html", csrf_token=token)
        if request.content_length and request.content_length > 12000:
            abort(413)
        token = session.get("vault_development_feedback_csrf")
        if not token or not secrets.compare_digest(str(token), str(request.form.get("csrf_token") or "")):
            abort(400)
        if request.form.get("website"):
            abort(400)
        last = session.get("vault_development_feedback_at")
        now = datetime.now(ZoneInfo("America/New_York"))
        if last:
            try:
                if (now - datetime.fromisoformat(last)).total_seconds() < 120:
                    abort(429)
            except (TypeError, ValueError):
                pass
        title = (request.form.get("title") or "").strip()[:240]
        details = (request.form.get("details") or "").strip()[:3000]
        area = request.form.get("area") or "site"
        email = (request.form.get("email") or "").strip().lower()[:255]
        if len(title) < 3 or len(details) < 10 or area not in AREAS:
            abort(400)
        if email and ("@" not in email or "." not in email.split("@")[-1]):
            abort(400)
        if modal:
            # Store only the public page path, not private query parameters.
            page = (request.form.get("page") or "/").strip()[:400]
            parsed = urlsplit(page)
            if (not page.startswith("/") or page.startswith("//") or parsed.netloc
                    or parsed.scheme or chr(92) in page or any(ord(c) < 32 for c in page)
                    or parsed.path.startswith(("/admin", "/account", "/hosts/"))):
                abort(400)
            details = "Reported from: " + parsed.path + "\n\n" + details
        with ns["SessionLocal"].begin() as db:
            who = verified_nominator_hash()
            contact = db.get(DCANominationContact, who) if who else None
            if contact and contact.email_address:
                email = contact.email_address
            db.add(VaultDevelopmentFeedback(title=title, details=details,
                                            area=area, contact_email=email or None))
        session["vault_development_feedback_at"] = now.isoformat()
        session.pop("vault_development_feedback_csrf", None)
        if modal:
            return jsonify(ok=True, message="Report submitted. Thank you.")
        return render_template("vault_development_feedback.html", submitted=True), 200
