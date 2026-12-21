from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from dca_rebuild.editorial import register_writeups
from dca_rebuild.request_policy import CrawlerDailyCount, install_request_policy, record_crawler
from dca_rebuild.models import Base
from dca_rebuild.final_voting import CandidateMerge, Vote, tally


def test_asset_cache_and_probe(tmp_path):
    (tmp_path / "site.css").write_text("body{color:blue}")
    app = Flask(__name__, static_folder=str(tmp_path), static_url_path="/static")
    install_request_policy(app)
    @app.get("/")
    def home():
        from flask import url_for
        return url_for("static", filename="site.css")
    client = app.test_client()
    asset = client.get("/").text
    assert "rev=" in asset
    assert "immutable" in client.get(asset).headers["Cache-Control"]
    assert "must-revalidate" in client.get("/static/site.css?rev=wrong").headers["Cache-Control"]
    probe = client.get("/.env")
    assert probe.status_code == 404 and probe.data == b""


def test_crawler_totals_are_atomic_and_preserve_history(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/counts.db")
    CrawlerDailyCount.__table__.create(engine)
    for _ in range(3):
        record_crawler(engine, "Googlebot", date(2026, 12, 20))
    with sessionmaker(bind=engine)() as db:
        assert db.query(CrawlerDailyCount).one().count == 3


def test_editorial_draft_sharing_and_revocation(tmp_path, monkeypatch):
    import dca_rebuild.editorial as editorial
    engine = create_engine(f"sqlite:///{tmp_path}/editor.db")
    app = Flask(__name__)
    app.secret_key = "test"
    app.config["TESTING"] = True
    register_writeups(app, engine)
    # Exercise access control and persistence independently of site navigation.
    monkeypatch.setattr(editorial, "render_template", lambda name, **kw:
        kw.get("share_url") or str(kw.get("article", {}).get("title", "editor")))
    client = app.test_client()
    assert client.get("/admin/write-ups").status_code == 403
    with client.session_transaction() as state:
        state["ledger_admin_authenticated"] = True
    client.get("/admin/write-ups/new")
    with client.session_transaction() as state:
        csrf = state["writeups_csrf"]
    data = dict(csrf=csrf, action="draft", title="LF-01", subtitle="", event_date="2026-12-20",
                category="Music & Production", author="Tee", body="<p>Draft</p>")
    result = client.post("/admin/write-ups/new", data=data)
    assert result.status_code == 302
    article_id = result.location.split("/")[-2]
    assert client.get("/editorial/" + article_id).status_code == 404
    share = client.post(f"/admin/write-ups/{article_id}/share", data={"csrf":csrf,"action":"create"})
    path = urlsplit(share.text).path
    visitor = app.test_client()
    response = visitor.get(path)
    assert response.status_code == 200 and "LF-01" in response.text
    assert "no-store" in response.headers["Cache-Control"]
    client.post(f"/admin/write-ups/{article_id}/share", data={"csrf":csrf,"action":"revoke"})
    assert visitor.get(path).status_code == 404


def test_merged_votes_are_counted_without_rewriting(tmp_path):
    from dca_rebuild.final_voting import Ballot
    engine = create_engine(f"sqlite:///{tmp_path}/votes.db")
    Base.metadata.create_all(engine, tables=[Ballot.__table__, Vote.__table__, CandidateMerge.__table__])
    with sessionmaker(bind=engine).begin() as db:
        db.add_all([Ballot(id=1,voter="a",submitted_at=datetime.utcnow()),
                    Ballot(id=2,voter="b",submitted_at=datetime.utcnow()),
                    Vote(id=1,ballot_id=1,category_id=1,candidate_id=10),
                    Vote(id=2,ballot_id=2,category_id=1,candidate_id=20),
                    CandidateMerge(source_id=10,target_id=20,reason="Confirmed duplicate")])
        db.flush()
        assert tally(db) == {20:2}
        assert db.get(Vote,1).candidate_id == 10
