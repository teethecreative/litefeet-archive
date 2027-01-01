"""Final voting and award release regression tests on a disposable database."""
from datetime import timedelta
from functools import wraps
from io import BytesIO
from pathlib import Path

import pytest
from flask import Flask, abort, session
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from werkzeug.exceptions import Conflict

from dca_rebuild import final_voting as fv
from dca_rebuild import dca_certificates as cert
from dca_rebuild.profile_wall import VaultProfileWallOwner
from dca_rebuild.models import DCANominationContact
from dca_rebuild.public_profiles import PublicProfileIndex


def add_vote(db,pid,cid=1,round=0,at=None):
    b=fv.Ballot(voter=f"test-{pid}-{round}",submitted_at=at or fv.END-timedelta(minutes=10))
    db.add(b);db.flush()
    db.add(fv.Vote(ballot_id=b.id,category_id=cid,candidate_id=pid,round=round))


@pytest.fixture
def setup(tmp_path,monkeypatch):
    engine=create_engine(f"sqlite:///{tmp_path/'final.db'}")
    factory=sessionmaker(engine)
    fv.Base.metadata.create_all(engine)
    app=Flask(__name__);app.secret_key="test";app.testing=True
    templates=Path(__file__).resolve().parents[1]/"dca_rebuild"/"templates"
    app.jinja_loader=ChoiceLoader([DictLoader({p:"" for p in
        ["_navigation.html","_footer.html","_vault_styles.html","_admin_navigation.html"]}),
        FileSystemLoader(str(templates))])
    @app.get("/verify")
    def dca_verify_email():return "verify"
    @app.get("/nominations")
    def dca_nominations_closed():return "nominations"
    @app.get("/admin/archive")
    def admin_dca_workspace():return "archive"
    def admin_required(fn):
        @wraps(fn)
        def guarded(*a,**kw):
            if not session.get("admin"):abort(403)
            return fn(*a,**kw)
        return guarded
    clock=[fv.END-timedelta(seconds=30)]
    monkeypatch.setattr(fv,"now",lambda:clock[0])
    monkeypatch.setattr(fv,"verification_enabled",lambda:True)
    monkeypatch.setattr(fv,"verified_nominator_hash",lambda:session.get("who"))
    monkeypatch.setattr(cert,"verified_nominator_hash",lambda:session.get("who"))
    monkeypatch.setattr(cert,"profile_path",lambda w,f:"/people/first" if w.winner_name=="First" else None)
    fv.install_final_voting(app,dict(engine=engine,SessionLocal=factory,admin_login_required=admin_required))
    with factory.begin() as db:
        db.add(fv.Election(id=1,initialized=True,paused=False,released=False))
        db.add(fv.Category(id=1,name="Best Dancer",position=1))
        db.add_all([fv.Candidate(id=1,category_id=1,name="First",active=True,nomination_count=2,position=1),
                    fv.Candidate(id=2,category_id=1,name="Second",active=True,nomination_count=1,position=2)])
        add_vote(db,1)
    yield app,factory,clock
    engine.dispose()


def token(client,key):
    with client.session_transaction() as s:return s[key]


def sign_in(client,admin=False,who=None):
    with client.session_transaction() as s:s.update(admin=admin,who=who)


VOTE="/awards/dancers-choice/2026/voting"
RESULTS="/awards/dancers-choice/2026/results"
ADMIN="/admin/dca/final-voting"
CERT="/awards/dancers-choice/2026/certificate/1"
CERTADMIN="/admin/dca/certificates"


def release(client,clock):
    clock[0]=fv.END
    sign_in(client,admin=True)
    assert client.get(ADMIN).status_code==200
    return client.post(ADMIN,data=dict(csrf_token=token(client,"dca_final_csrf"),
        action="release",confirm_release="yes"))


def test_no_public_winner_until_verified_release(setup):
    app,factory,clock=setup;client=app.test_client()
    assert "First" not in client.get(RESULTS).get_data(as_text=True)
    assert client.get(CERT).status_code==404
    assert client.get(ADMIN).status_code==403
    sign_in(client,admin=True)
    assert client.get(ADMIN).status_code==200
    t=token(client,"dca_final_csrf")
    assert client.post(ADMIN,data=dict(csrf_token=t,action="release",confirm_release="yes")).status_code==409
    clock[0]=fv.END
    assert client.post(ADMIN,data=dict(csrf_token=t,action="release")).status_code==400
    assert "First" not in client.get(RESULTS).get_data(as_text=True)
    assert client.post(ADMIN,data=dict(csrf_token=t,action="release",confirm_release="yes")).status_code==303
    html=client.get(RESULTS).get_data(as_text=True)
    assert "First" in html and "Official winners" in html and "2. Second" in html
    assert client.get(VOTE).location.endswith(RESULTS)
    assert client.post(ADMIN,data=dict(csrf_token=t,action="invalidate",id=1,reason="test")).status_code==409
    with factory() as db:
        w=fv.official_winners(db)
        assert len(w)==1 and w[0].winner_name=="First" and w[0].category_name=="Best Dancer"


def test_tied_category_opens_automatically_and_repeats(setup):
    app,factory,clock=setup
    with factory.begin() as db:add_vote(db,2)
    client=app.test_client();clock[0]=fv.END
    html=client.get(RESULTS).get_data(as_text=True)
    assert "72-hour runoff" in html and "First" not in html
    with factory() as db:
        c=db.get(fv.Category,1)
        assert c.runoff_round==1 and c.runoff_end==fv.END+timedelta(hours=72)
        assert fv.official_winners(db)==[]
    sign_in(client,admin=True)
    client.get(ADMIN)
    t=token(client,"dca_final_csrf")
    assert client.post(ADMIN,data=dict(csrf_token=t,action="release",confirm_release="yes")).status_code==409
    # A second tied round extends voting rather than releasing prematurely.
    clock[0]=fv.END+timedelta(hours=72)
    client.get(RESULTS)
    with factory.begin() as db:
        c=db.get(fv.Category,1)
        assert c.runoff_round==2
        add_vote(db,2,round=2,at=clock[0]+timedelta(minutes=1))
    clock[0]+=timedelta(hours=72)
    assert client.post(ADMIN,data=dict(csrf_token=t,action="release",confirm_release="yes")).status_code==303
    with factory() as db:assert fv.official_winners(db)[0].winner_name=="Second"


def test_denies_anonymous_duplicate_and_post_deadline_ballots(setup):
    app,factory,clock=setup;client=app.test_client()
    client.get(VOTE);t=token(client,"dca_final_csrf")
    assert client.post(VOTE,data=dict(csrf_token=t,vote_1="2")).status_code==303
    sign_in(client,who="verified")
    assert client.post(VOTE,data=dict(csrf_token=t,vote_1="1")).status_code==303
    assert client.post(VOTE,data=dict(csrf_token=t,vote_1="2")).status_code==303
    clock[0]=fv.END
    sign_in(client,who="different")
    assert client.post(VOTE,data=dict(csrf_token=t,vote_1="2")).status_code==303
    with factory() as db:
        assert db.query(fv.Ballot).count()==2
        assert db.query(fv.Vote).count()==2


def image_file():
    out=BytesIO();Image.new("RGB",(50,50),"red").save(out,"PNG");out.seek(0)
    return out,"test.png"


def test_certificate_submission_review_and_print_are_separate_from_voting(setup):
    app,factory,clock=setup;client=app.test_client()
    assert release(client,clock).status_code==303
    assert client.get(CERTADMIN).status_code==200
    sign_in(client,who="unrelated")
    assert client.get(CERT+"/request").status_code==403
    with factory.begin() as db:
        db.add(VaultProfileWallOwner(profile_href="/people/first",verified_email_hash="owned",masked_email="o***@example.com"))
        db.add(DCANominationContact(submitter_hash="owned",email_address="owner@example.com"))
    sign_in(client,who="owned")
    assert client.get(CERT+"/request").status_code==200
    t=token(client,"dca_certificate_csrf")
    assert client.post(CERT+"/request",data=dict(csrf_token=t,action="image",image=image_file())).status_code==303
    assert client.get(CERT+"/private-preview").status_code==200
    assert client.get(CERT+"/image").status_code==404
    assert client.get(CERT).status_code==404
    assert client.post(CERT+"/request",data=dict(csrf_token=t,action="print")).status_code==303
    sign_in(client)
    assert client.get(CERT+"/private-image").status_code==403
    assert client.get(CERTADMIN).status_code==403
    sign_in(client,admin=True)
    page=client.get(CERTADMIN).get_data(as_text=True)
    assert "owner@example.com" in page
    assert client.get(CERTADMIN+"/1/preview").status_code==200
    assert client.post(CERTADMIN,data=dict(csrf_token=t,action="approve",category_id=1)).status_code==303
    sign_in(client)
    assert "First" in client.get(CERT).get_data(as_text=True)
    assert client.get(CERT+"/image").mimetype=="image/jpeg"
    assert "owner@example.com" not in client.get(RESULTS).get_data(as_text=True)
    with factory() as db:assert db.get(cert.WinnerCertificate,1).print_requested_at


def test_profile_recognition_only_from_official_winner():
    index=PublicProfileIndex([],[],[dict(name="Best Dancer",nominees=[dict(name="First")])],[])
    assert not index.by_name("First")["wins"]
    index=PublicProfileIndex([],[],[],[],[dict(id=1,name="First",category="Best Dancer")])
    win=index.by_name("First")["wins"][0]
    assert win["year"]==2026 and win["href"].endswith("/results#category-1")
    assert index.by_name("First")["name"]=="First"


@pytest.mark.parametrize("name",["Best Event of the Year","Best Out of NY Dancer"])
def test_named_categories_run_off_all_four(setup,name):
    app,factory,clock=setup
    with factory.begin() as db:
        db.get(fv.Category,1).name=name
        db.add_all([fv.Candidate(id=-1,category_id=1,name="Write One",active=True,nomination_count=0,position=10),
                    fv.Candidate(id=-2,category_id=1,name="Write Two",active=True,nomination_count=0,position=11)])
        db.add_all([fv.WriteIn(candidate_id=-1,category_id=1,normalized_name="write one"),
                    fv.WriteIn(candidate_id=-2,category_id=1,normalized_name="write two")])
        add_vote(db,-1)
    clock[0]=fv.END
    client=app.test_client()
    client.get(RESULTS);client.get(RESULTS)
    with factory() as db:
        c=db.get(fv.Category,1)
        assert c.runoff_round==1 and c.runoff_end==fv.END+timedelta(hours=72)
        assert {p.id for p in db.query(fv.Candidate).filter_by(runoff=True)}=={1,2,-1,-2}


def test_losing_writein_does_not_trigger_runoff(setup):
    app,factory,clock=setup
    with factory.begin() as db:
        db.add(fv.Candidate(id=-1,category_id=1,name="Write One",active=True,nomination_count=0,position=10))
        db.add(fv.WriteIn(candidate_id=-1,category_id=1,normalized_name="write one"))
        add_vote(db,-1);add_vote(db,1)
    clock[0]=fv.END
    app.test_client().get(RESULTS)
    with factory() as db:assert db.get(fv.Category,1).runoff_round==0


def test_winning_writein_runs_against_runner_up_preserving_prior_ballots(setup):
    app,factory,clock=setup
    with factory.begin() as db:
        db.add(fv.Candidate(id=-1,category_id=1,name="Write One",active=True,nomination_count=0,position=10))
        db.add(fv.WriteIn(candidate_id=-1,category_id=1,normalized_name="write one"))
        add_vote(db,-1);add_vote(db,-1);add_vote(db,2)
        c=db.get(fv.Category,1);c.runoff_round=1;c.runoff_end=fv.END+timedelta(hours=72)
        db.get(fv.Candidate,-1).runoff=True
        add_vote(db,-1,round=1,at=fv.END+timedelta(minutes=1))
    clock[0]=fv.END+timedelta(hours=2)
    client=app.test_client();client.get(RESULTS);client.get(RESULTS)
    with factory() as db:
        c=db.get(fv.Category,1)
        assert c.runoff_round==2 and c.runoff_end==clock[0]+timedelta(hours=72)
        assert db.query(fv.Vote).filter_by(round=1).count()==1
        assert {p.id for p in db.query(fv.Candidate).filter_by(runoff=True)}=={-1,1,2}


def test_most_improved_expands_existing_runoff_to_all_finalists(setup):
    app,factory,clock=setup
    with factory.begin() as db:
        c=db.get(fv.Category,1);c.name="Most Improved Dancer"
        c.runoff_round=1;c.runoff_end=fv.END+timedelta(hours=72)
        db.get(fv.Candidate,1).runoff=True
        db.add(fv.Audit(action="writein_runoff_policy",detail="1"))
        add_vote(db,1,round=1,at=fv.END+timedelta(minutes=1))
    clock[0]=fv.END+timedelta(hours=2)
    client=app.test_client();client.get(RESULTS);client.get(RESULTS)
    with factory() as db:
        c=db.get(fv.Category,1)
        assert c.runoff_round==2 and c.runoff_end==clock[0]+timedelta(hours=72)
        assert {p.id for p in db.query(fv.Candidate).filter_by(runoff=True)}=={1,2}
        assert db.query(fv.Vote).filter_by(round=1).count()==1
