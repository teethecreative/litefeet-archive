from flask import Flask
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from dca_rebuild.dca_campaign_audience import dca_participant_emails
from dca_rebuild.campaigns import install_campaigns, VaultCampaign


def setup_database():
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        for ddl in [
            "CREATE TABLE ledger_dca_editions (id INTEGER, year INTEGER)",
            "CREATE TABLE ledger_dca_nomination_entries (edition_id INTEGER, submitter_hash TEXT, submitter_email TEXT)",
            "CREATE TABLE ledger_dca_nomination_submissions (edition_id INTEGER, submitter_hash TEXT)",
            "CREATE TABLE ledger_dca_nomination_contacts (submitter_hash TEXT, email_address TEXT)",
            "CREATE TABLE dca_final_ballot_2026 (voter TEXT)",
            "CREATE TABLE dca_category_round_submissions (email TEXT, award_year TEXT, status TEXT)",
            "CREATE TABLE ledger_dca_category_suggestion_submissions (edition_id INTEGER, email_address TEXT)",
            "CREATE TABLE ledger_newsletter_subscribers (email TEXT, is_active BOOLEAN, unsubscribed_at TEXT)",
        ]:
            db.execute(text(ddl))
        for sql in [
            "INSERT INTO ledger_dca_editions VALUES (1,2026),(2,2023)",
            """INSERT INTO ledger_dca_nomination_entries VALUES
               (1,'n',' N@example.com '),(1,'n','n@example.com'),
               (1,'blocked','blocked@example.com'),(2,'old','old@example.com')""",
            "INSERT INTO ledger_dca_nomination_submissions VALUES (1,'legacy'),(2,'old')",
            """INSERT INTO ledger_dca_nomination_contacts VALUES
               ('n','n@example.com'),('legacy','legacy@example.com'),
               ('v','v@example.com'),('verified','verified@example.com')""",
            "INSERT INTO dca_final_ballot_2026 VALUES ('v'),('v'),('missing')",
            """INSERT INTO dca_category_round_submissions VALUES
               ('category@example.com','2026','submitted'),('oldround@example.com','2023','submitted'),
               ('draft@example.com','2026','draft')""",
            "INSERT INTO ledger_dca_category_suggestion_submissions VALUES (1,'suggest@example.com'),(2,'oldcat@example.com')",
            "INSERT INTO ledger_newsletter_subscribers VALUES ('blocked@example.com',false,'2026-12-01')",
        ]:
            db.execute(text(sql))
    return engine


def test_recorded_participation_and_year_scope():
    engine = setup_database()
    with engine.connect() as db:
        assert dca_participant_emails(db) == {
            "n@example.com", "legacy@example.com", "v@example.com", "blocked@example.com",
            "category@example.com", "suggest@example.com",
        }
        assert dca_participant_emails(db, "dca_2026_nominators") == {
            "n@example.com", "legacy@example.com", "blocked@example.com",
        }
        assert dca_participant_emails(db, "dca_2026_voters") == {"v@example.com"}


def test_campaign_review_and_send_require_permission_and_exclude_suppression(monkeypatch):
    import dca_rebuild.campaigns as campaigns
    engine = setup_database()
    factory = sessionmaker(engine)
    app = Flask(__name__)
    app.secret_key = "test"
    app.testing = True
    monkeypatch.delenv("VAULT_BOUNCED_CONTACTS_JSON", raising=False)
    monkeypatch.delenv("VAULT_HISTORICAL_CONTACTS_JSON", raising=False)
    monkeypatch.setenv("RESEND_API_KEY", "test")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "test@example.com")
    monkeypatch.setattr(campaigns, "render_template", lambda template, **kw: repr(kw["audiences"]) + repr(kw["recipients"]))
    sent = []

    def fake_post(url, **kwargs):
        sent.extend(item["to"][0] for item in kwargs["json"])
        class Response:
            def raise_for_status(self):
                pass
            def json(self):
                return {"data": [{"id": str(i)} for i in range(len(kwargs["json"]))]}
        return Response()

    monkeypatch.setattr(campaigns.requests, "post", fake_post)
    install_campaigns(app, {"SessionLocal": factory}, lambda f: f, lambda: "token", lambda: None)
    client = app.test_client()
    response = client.post("/admin/communications/campaigns", data={
        "subject": "DCA update", "body": "Hello", "audience": "dca_2026",
    })
    assert response.status_code == 303
    with factory() as db:
        campaign_id = db.query(VaultCampaign).one().id
    page = client.get(f"/admin/communications/campaigns?edit={campaign_id}")
    assert b"blocked@example.com" not in page.data
    assert b"v@example.com" in page.data
    action = f"/admin/communications/campaigns/{campaign_id}/action"
    assert client.post(action, data={"action": "send", "confirm": "SEND", "expected_count": 5}).status_code == 400
    # Recheck suppression at send time.
    with engine.begin() as db:
        db.execute(text("INSERT INTO ledger_newsletter_subscribers VALUES ('v@example.com',false,'2026-12-02')"))
    assert client.post(action, data={"action": "send", "confirm": "SEND", "expected_count": 5, "permission": "yes"}).status_code == 303
    assert not sent
    assert client.post(action, data={"action": "send", "confirm": "SEND", "expected_count": 4, "permission": "yes"}).status_code == 303
    assert set(sent) == {"n@example.com", "legacy@example.com", "category@example.com", "suggest@example.com"}
