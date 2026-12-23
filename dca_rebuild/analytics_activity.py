"""Read-only aggregated admin activity; never infer a browser's identity.

Only explicit analytics identity links associate browser traffic with a private
DCA contact. Aggregates are queried on demand, not copied into a new table.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, literal, or_, union_all
from dca_rebuild.models import (
    DCAEdition, DCACategory, DCANominee, DCANominationSubmission,
    DCANominationContact, LedgerPageView,
)
from dca_rebuild.analytics_engagement import VaultAnalyticsIdentityLink
from dca_rebuild.final_voting import Ballot, Vote, Candidate, Category, Election

NY = ZoneInfo("America/New_York")


def short_time(value):
    if value is None:
        return "—"
    local = value.replace(tzinfo=timezone.utc).astimezone(NY)
    year = f", {local.year}" if local.year != datetime.now(NY).year else ""
    return f"{local:%b} {local.day}{year} · {local.hour % 12 or 12}:{local:%M} {local:%p}"


def scoped(query, column, date_scope):
    if date_scope:
        query = query.filter(column >= date_scope["start_utc"],
                             column < date_scope["end_utc"])
    return query


def pattern(value):
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def activity_directory(db, date_scope=None, traffic="human", scope="all",
                       search="", sort="recent", minimum=0, page=1, per_page=15):
    # The consent link must match a recognized contact. Non-human records are
    # never linked to an account, even when sharing a browser cookie.
    link = VaultAnalyticsIdentityLink
    contact = DCANominationContact
    view = LedgerPageView
    linked = case((contact.submitter_hash.isnot(None), link.submitter_hash),
                  else_=None)
    person = linked.isnot(None)
    subject = case((person, linked), else_=view.visitor_id)
    kind = case((person, literal("person")), else_=literal("visitor"))
    traffic_kind = view.traffic_type
    base = (db.query(subject.label("subject"), kind.label("kind"),
                     traffic_kind.label("traffic"), func.count(view.id).label("views"),
                     func.sum(case((view.is_new_visit.is_(True), 1), else_=0)).label("visits"),
                     literal(0).label("nominations"), literal(0).label("ballots"),
                     literal(0).label("votes"), func.min(view.viewed_at).label("first_seen"),
                     func.max(view.viewed_at).label("last_seen"))
            .select_from(view)
            .outerjoin(link, (view.visitor_id == link.visitor_id) & (view.traffic_type == "human"))
            .outerjoin(contact, contact.submitter_hash == link.submitter_hash)
            .filter(view.traffic_type != "bot"))
    if traffic != "all":
        base = base.filter(view.traffic_type == traffic)
    base = scoped(base, view.viewed_at, date_scope).group_by(subject, kind, traffic_kind)

    entry = DCANominationSubmission
    nominations = (db.query(entry.submitter_hash.label("subject"), literal("person").label("kind"),
                            literal("human").label("traffic"), literal(0).label("views"),
                            literal(0).label("visits"), func.count(entry.id).label("nominations"),
                            literal(0).label("ballots"), literal(0).label("votes"),
                            func.min(entry.submitted_at).label("first_seen"),
                            func.max(entry.submitted_at).label("last_seen"))
                   .select_from(entry)
                   .join(DCAEdition, DCAEdition.id == entry.edition_id)
                   .filter(DCAEdition.year == 2026, entry.submitter_hash.isnot(None)))
    nominations = scoped(nominations, entry.submitted_at, date_scope).group_by(entry.submitter_hash)
    ballots = (db.query(Ballot.voter.label("subject"), literal("person").label("kind"),
                        literal("human").label("traffic"), literal(0).label("views"),
                        literal(0).label("visits"), literal(0).label("nominations"),
                        func.count(func.distinct(Ballot.id)).label("ballots"),
                        func.count(Vote.id).label("votes"),
                        func.min(Ballot.submitted_at).label("first_seen"),
                        func.max(Ballot.submitted_at).label("last_seen"))
               .select_from(Ballot)
               .outerjoin(Vote, Vote.ballot_id == Ballot.id))
    ballots = scoped(ballots, Ballot.submitted_at, date_scope).group_by(Ballot.voter)
    union = (union_all(base.statement, nominations.statement, ballots.statement)
             if traffic in ("human", "all") else base.statement).subquery()
    u = union.c
    grouped = (db.query(u.subject, u.kind, u.traffic,
                       func.sum(u.views).label("views"), func.sum(u.visits).label("visits"),
                       func.sum(u.nominations).label("nominations"),
                       func.sum(u.ballots).label("ballots"), func.sum(u.votes).label("votes"),
                       func.min(u.first_seen).label("first_seen"),
                       func.max(u.last_seen).label("last_seen"))
               .group_by(u.subject, u.kind, u.traffic).subquery())
    g = grouped.c
    query = (db.query(grouped, contact.email_address.label("email"))
             .select_from(grouped)
             .outerjoin(contact, (g.kind == "person") & (contact.submitter_hash == g.subject)))
    if scope == "visitors":
        query = query.filter(g.views > 0)
    elif scope == "dca":
        query = query.filter(or_(g.nominations > 0, g.ballots > 0))
    if minimum:
        query = query.filter(g.views >= minimum)
    if search:
        p = pattern(search)
        match_views = scoped(db.query(view.visitor_id).filter(
            view.traffic_type != "bot",
            or_(view.visitor_id.ilike(p, escape="\\"), view.path.ilike(p, escape="\\"))),
            view.viewed_at, date_scope)
        linked_matches = db.query(link.submitter_hash).filter(link.visitor_id.in_(
            match_views.filter(view.traffic_type == "human")))
        query = query.filter(or_(g.subject.ilike(p, escape="\\"),
                                 contact.email_address.ilike(p, escape="\\"),
                                 (g.kind == "visitor") & g.subject.in_(match_views),
                                 (g.kind == "person") & g.subject.in_(linked_matches)))
    total = query.count()
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    order = {"views": g.views, "visits": g.visits, "nominations": g.nominations,
             "ballots": g.ballots, "recent": g.last_seen}[sort]
    rows = query.order_by(order.desc(), g.last_seen.desc(), g.subject, g.kind, g.traffic).offset(
        (page - 1) * per_page).limit(per_page).all()
    return rows, total, page, pages


def participant_activity(db, participant, date_scope=None, vote_page=1, nomination_page=1,
                         browser_page=1, per_page=25):
    contact = db.get(DCANominationContact, participant)
    ballots = scoped(db.query(Ballot).filter(Ballot.voter == participant),
                     Ballot.submitted_at, date_scope)
    votes = (db.query(Vote, Ballot, Candidate.name.label("candidate"), Category.name.label("category"))
             .join(Ballot, Ballot.id == Vote.ballot_id)
             .outerjoin(Candidate, Candidate.id == Vote.candidate_id)
             .outerjoin(Category, Category.id == Vote.category_id)
             .filter(Ballot.voter == participant))
    votes = scoped(votes, Ballot.submitted_at, date_scope)
    nominations = (db.query(DCANominationSubmission, DCANominee.name.label("nominee"),
                             DCACategory.name.label("category"))
                   .join(DCAEdition, DCAEdition.id == DCANominationSubmission.edition_id)
                   .outerjoin(DCANominee, DCANominee.id == DCANominationSubmission.nominee_id)
                   .outerjoin(DCACategory, DCACategory.id == DCANominee.category_id)
                   .filter(DCANominationSubmission.submitter_hash == participant, DCAEdition.year == 2026))
    nominations = scoped(nominations, DCANominationSubmission.submitted_at, date_scope)
    browsers = db.query(LedgerPageView).join(VaultAnalyticsIdentityLink,
        VaultAnalyticsIdentityLink.visitor_id == LedgerPageView.visitor_id).filter(
            LedgerPageView.traffic_type == "human",
            VaultAnalyticsIdentityLink.submitter_hash == participant)
    # An account/contact is required to display consent-linked browser records.
    if not contact:
        browsers = browsers.filter(literal(False))
    browsers = scoped(browsers, LedgerPageView.viewed_at, date_scope)
    browser_groups = browsers.with_entities(
        LedgerPageView.visitor_id, func.count(LedgerPageView.id).label("views"),
        func.max(LedgerPageView.viewed_at).label("last_seen")).group_by(LedgerPageView.visitor_id)

    def paginate(query, page, *order):
        count = query.count()
        pages = max(1, (count+per_page-1)//per_page)
        page = min(page, pages)
        return count, page, pages, query.order_by(*order).offset((page-1)*per_page).limit(per_page).all()

    vcount, vp, vpages, vrows = paginate(votes, vote_page, Ballot.submitted_at.desc(), Vote.id.desc())
    ncount, np, npages, nrows = paginate(nominations, nomination_page,
        DCANominationSubmission.submitted_at.desc(), DCANominationSubmission.id.desc())
    bcount, bp, bpages, brows = paginate(browser_groups, browser_page,
        func.max(LedgerPageView.viewed_at).desc(), LedgerPageView.visitor_id)
    e = db.get(Election, 1)
    return dict(email=contact.email_address if contact else None,
                ballots=ballots.count(), votes_count=vcount, votes=vrows, vote_page=vp, vote_pages=vpages,
                nomination_count=ncount, nominations=nrows, nomination_page=np, nomination_pages=npages,
                browser_count=bcount, browsers=brows, browser_page=bp, browser_pages=bpages,
                election_released=bool(e and e.released))
