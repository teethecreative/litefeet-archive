"""Unified directory: aggregate real DCA actions without identity guessing."""
from datetime import datetime, timedelta

from dca_rebuild.analytics_activity import activity_directory, participant_activity
from dca_rebuild.analytics_engagement import VaultAnalyticsIdentityLink
from dca_rebuild.final_voting import Ballot, Vote, Candidate, Category
from dca_rebuild.models import (
    DCACategory, DCANominee, DCANominationContact, DCANominationSubmission, LedgerPageView,
)
from dca_rebuild.request_policy import CrawlerDailyCount


def test_activity_groups_participants_and_only_consented_browsers(website, database):
    now = datetime.utcnow()
    participant = "a" * 64
    other = "b" * 64
    linked_browser = "1" * 32
    anonymous = "2" * 32
    with database[1].begin() as db:
        category = db.query(DCACategory).filter_by(edition_id=database[2]).first()
        nominee = DCANominee(edition_id=database[2], category_id=category.id,
                            name="Example dancer", normalized_name="example dancer",
                            moderation_status="approved")
        db.add(nominee)
        db.flush()
        db.add_all([
            DCANominationContact(submitter_hash=participant, email_address="person@example.test"),
            DCANominationContact(submitter_hash=other, email_address="other@example.test"),
            DCANominationSubmission(edition_id=database[2], nominee_id=nominee.id,
                                    submitter_hash=participant, submitted_at=now),
            DCANominationSubmission(edition_id=database[2], nominee_id=nominee.id,
                                    submitter_hash=other, submitted_at=now),
            VaultAnalyticsIdentityLink(visitor_id=linked_browser, submitter_hash=participant),
            LedgerPageView(visitor_id=linked_browser, path="/archive", viewed_at=now,
                           is_new_visit=True, traffic_type="human"),
            LedgerPageView(visitor_id=linked_browser, path="/music", viewed_at=now,
                           is_new_visit=False, traffic_type="human"),
            LedgerPageView(visitor_id=anonymous, path="/editorial", viewed_at=now,
                           is_new_visit=True, traffic_type="human"),
            LedgerPageView(visitor_id="3"*32, path="/", viewed_at=now,
                           is_new_visit=True, traffic_type="bot"),
            Category(id=1, name="Category A", position=1),
            Category(id=2, name="Category B", position=2),
            Candidate(id=1, category_id=1, name="Candidate A", nomination_count=1, position=1, active=True),
            Candidate(id=2, category_id=2, name="Candidate B", nomination_count=1, position=1, active=True),
            Ballot(id=1, voter=participant, submitted_at=now),
            Vote(ballot_id=1, category_id=1, candidate_id=1, round=0),
            Vote(ballot_id=1, category_id=2, candidate_id=2, round=0),
        ])
    with database[1]() as db:
        rows, total, _, _ = activity_directory(db)
        assert total == 3
        by_id = {r.subject: r for r in rows}
        person = by_id[participant]
        assert (person.views, person.visits, person.nominations, person.ballots, person.votes) == (2,1,1,1,2)
        assert person.email == "person@example.test"
        assert by_id[anonymous].kind == "visitor"
        assert by_id[anonymous].email is None
        assert by_id[other].views == 0 and by_id[other].nominations == 1
        assert activity_directory(db, scope="dca")[1] == 2
        assert activity_directory(db, search="person@example.test")[1] == 1
        assert activity_directory(db, search="/music")[0][0].subject == participant
        assert activity_directory(db, date_scope={"start_utc":now-timedelta(days=2),
             "end_utc":now-timedelta(days=1)})[1] == 0
        data = participant_activity(db, participant)
        assert (data["ballots"], data["votes_count"], data["nomination_count"], data["browser_count"]) == (1,2,1,1)

    client = website.test_client()
    assert client.get("/admin/analytics/participants/"+participant).status_code in (302,303,401,403)
    with client.session_transaction() as state:
        state["ledger_admin_authenticated"] = True
    result = client.get("/admin/analytics/visitors?scope=dca")
    assert result.status_code == 200
    html = result.get_data(as_text=True)
    assert "person@example.test" in html and "other@example.test" in html
    assert "2 votes" in html and anonymous not in html
    detail = client.get("/admin/analytics/participants/"+participant)
    assert detail.status_code == 200
    assert "Candidate A" in detail.get_data(as_text=True)


def test_crawler_cleanup_requires_explicit_admin_confirmation(website, database):
    now = datetime.utcnow()
    with database[1].begin() as db:
        for index, kind in enumerate(("human", "bot", "unclassified", "internal")):
            db.add(LedgerPageView(visitor_id=str(index)*32, path="/", viewed_at=now,
                                  is_new_visit=True, traffic_type=kind))
        db.add(CrawlerDailyCount(day=now.date(), source="Legacy crawler", count=1500))
        db.add(Ballot(voter="preserve", submitted_at=now))
    client = website.test_client()
    assert client.post("/admin/analytics/delete-crawler-history").status_code in (302,303,401,403)
    with client.session_transaction() as state:
        state["ledger_admin_authenticated"] = True
    assert client.get("/admin/analytics").status_code == 200
    with client.session_transaction() as state:
        csrf = state["analytics_purge_csrf"]
    assert client.post("/admin/analytics/delete-crawler-history",data={"csrf_token":csrf}).status_code == 400
    assert client.post("/admin/analytics/delete-crawler-history",data={"csrf_token":"invalid","confirm":"yes"}).status_code == 400
    with database[1]() as db:
        assert db.query(LedgerPageView).count() == 4
        assert db.query(CrawlerDailyCount).count() == 1
    assert client.post("/admin/analytics/delete-crawler-history",data={"csrf_token":csrf,"confirm":"yes"}).status_code == 303
    with database[1]() as db:
        assert {r.traffic_type for r in db.query(LedgerPageView)} == {"human","internal","unclassified"}
        assert db.query(CrawlerDailyCount).count() == 0
        assert db.query(Ballot).count() == 1
