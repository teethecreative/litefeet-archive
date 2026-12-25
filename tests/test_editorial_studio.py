from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy import create_engine, text
from dca_rebuild.editorial import register_writeups


@pytest.fixture
def studio_app(tmp_path):
    root=Path(__file__).resolve().parents[1]/"dca_rebuild"
    app=Flask(__name__,template_folder=str(root/"templates"),static_folder=str(root/"static"))
    app.secret_key="test"
    app.testing=True
    app.jinja_loader=ChoiceLoader([DictLoader({"_navigation.html":"","_footer.html":"","_vault_styles.html":""}),app.jinja_loader])
    app.add_url_rule("/account/login",endpoint="vault_account_login",view_func=lambda:"login")
    app.add_url_rule("/archive/timeline",endpoint="vault_timeline",view_func=lambda:"timeline")
    engine=create_engine(f"sqlite:///{tmp_path}/editor.db")
    register_writeups(app,engine,lambda value:"a"*64)
    return app,engine


def csrf(client):
    with client.session_transaction() as session:
        return session["writeups_csrf"]


def form(token,action="draft",**extra):
    return dict(csrf=token,action=action,title="LF-01",subtitle="A plugin",event_date="2026-12-20",
                category="Music & Production",author="Tee",body="<p>Story text.</p>",**extra)


def test_public_layout_draft_share_and_publish(studio_app):
    app,engine=studio_app
    client=app.test_client()
    assert b"No published stories yet" in client.get("/editorial").data
    assert client.get("/admin/write-ups").status_code==403
    with client.session_transaction() as session:
        session["ledger_admin_authenticated"]=True
    assert client.get("/admin/write-ups/new").status_code==200
    token=csrf(client)
    result=client.post("/admin/write-ups/new",data=form(token,author_bio="Editor",featured="on"))
    assert result.status_code==302
    article=result.location.split("/")[-2]
    assert client.get("/editorial/"+article).status_code==404
    shared=client.post(f"/admin/write-ups/{article}/share",data={"csrf":token,"action":"create"})
    with engine.connect() as db:
        assert db.execute(text("SELECT author_bio FROM vault_editorial_meta WHERE article_id=:id"),{"id":article}).scalar()=="Editor"
    assert shared.status_code==200
    result=client.post(f"/admin/write-ups/{article}/edit",data=form(token,"publish",featured="on",author_bio="Editor"))
    assert result.status_code==302
    page=client.get("/editorial")
    assert page.status_code==200 and b"Featured coverage" in page.data and b"LF-01" in page.data
    detail=client.get("/editorial/"+article)
    assert detail.status_code==200 and b"About the author" in detail.data
    assert client.get("/admin/write-ups").status_code==200
    assert client.get(f"/admin/editorial/{article}/revisions").status_code==200


def test_roles_review_schedule_and_comments(studio_app):
    app,engine=studio_app
    owner=app.test_client()
    with owner.session_transaction() as session:
        session["ledger_admin_authenticated"]=True
    owner.get("/admin/write-ups/new")
    token=csrf(owner)
    owner.post("/admin/editorial/roles",data={"csrf":token,"email":"writer@example.com","role":"writer"})
    writer=app.test_client()
    with writer.session_transaction() as session:
        session["lf9e_verified_hash"]="a"*64
        session["lf9e_verified_at"]=int(datetime.now(timezone.utc).timestamp())
    assert writer.get("/admin/write-ups/new").status_code==200
    wt=csrf(writer)
    assert writer.post("/admin/write-ups/new",data=form(wt,"publish")).status_code==403
    response=writer.post("/admin/write-ups/new",data=form(wt,"submit"))
    article=response.location.split("/")[-2]
    assert writer.post(f"/admin/write-ups/{article}/edit",data=form(wt,"publish")).status_code==403
    assert owner.post(f"/admin/editorial/{article}/review-action",data={"csrf":token,"action":"return","note":"Add sources"}).status_code==302
    assert b"Add sources" in writer.get(f"/admin/write-ups/{article}/edit").data
    future=(datetime.now(timezone.utc)+timedelta(days=1)).astimezone().replace(tzinfo=None).isoformat(timespec="minutes")
    assert owner.post(f"/admin/write-ups/{article}/edit",data=form(token,"schedule",scheduled_at=future)).status_code==302
    assert owner.get("/editorial/"+article).status_code==404
    with engine.begin() as db:
        db.execute(text("UPDATE vault_editorial_meta SET scheduled_at='2000-01-01 00:00:00' WHERE article_id=:id"),{"id":article})
    assert writer.get("/editorial/"+article).status_code==200
    writer.get("/editorial/"+article)
    wt=csrf(writer)
    assert writer.post(f"/editorial/{article}/like",data={"csrf":wt}).status_code==303
    assert writer.post(f"/editorial/{article}/comment",data={"csrf":wt,"author":"Writer","comment":"Great story"}).status_code==303
    assert b"Great story" not in owner.get("/editorial/"+article).data
    with engine.connect() as db:
        comment_id=db.execute(text("SELECT id FROM vault_editorial_public_comments")).scalar()
    assert owner.post("/admin/editorial/comments",data={"csrf":token,"id":comment_id,"action":"approve"}).status_code==302
    assert b"Great story" in owner.get("/editorial/"+article).data
