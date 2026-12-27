"""DCA final ballots: independent append-only records and daily public standings."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import secrets
import random
import unicodedata
from math import ceil
from werkzeug.exceptions import HTTPException
from collections import defaultdict
from flask import abort, flash, redirect, render_template, request, session, url_for, Response
from sqlalchemy import Column, Integer, String, DateTime, Boolean, Text, UniqueConstraint, func
from dca_rebuild.models import Base, DCAEdition, DCANominee, DCANominationContact
from dca_rebuild.phase9e import stages_for, get_counts
from dca_rebuild.nomination_service import insert_for
from dca_rebuild.email_verification import verified_nominator_hash, verification_enabled
NY=ZoneInfo("America/New_York")
START=datetime(2026,12,1,5)
END=datetime(2027,1,1,5)
def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)
class Election(Base):
    __tablename__="dca_final_election_2026"
    id=Column(Integer,primary_key=True)
    initialized=Column(Boolean,default=False,nullable=False)
    paused=Column(Boolean,default=False,nullable=False)
    released=Column(Boolean,default=False,nullable=False)
class Category(Base):
    __tablename__="dca_final_category_2026"
    id=Column(Integer,primary_key=True)
    name=Column(String(250),nullable=False)
    description=Column(Text)
    position=Column(Integer,nullable=False)
    paused=Column(Boolean,default=False,nullable=False)
    runoff_end=Column(DateTime)
    runoff_round=Column(Integer,default=0,nullable=False)
class Candidate(Base):
    __tablename__="dca_final_candidate_2026"
    id=Column(Integer,primary_key=True)
    category_id=Column(Integer,nullable=False,index=True)
    name=Column(String(250),nullable=False)
    reason=Column(Text)
    nomination_count=Column(Integer,nullable=False)
    position=Column(Integer,nullable=False)
    active=Column(Boolean,default=False,nullable=False)
    disqualified_at=Column(DateTime)
    runoff=Column(Boolean,default=False,nullable=False)
class Gate(Base):
    __tablename__="dca_final_gate_2026"
    voter=Column(String(128),primary_key=True)
    next_at=Column(DateTime,nullable=False)
class Ballot(Base):
    __tablename__="dca_final_ballot_2026"
    id=Column(Integer,primary_key=True)
    voter=Column(String(128),nullable=False,index=True)
    submitted_at=Column(DateTime,nullable=False,index=True)
class Vote(Base):
    __tablename__="dca_final_vote_2026"
    id=Column(Integer,primary_key=True)
    ballot_id=Column(Integer,nullable=False,index=True)
    category_id=Column(Integer,nullable=False)
    candidate_id=Column(Integer,nullable=False,index=True)
    round=Column(Integer,nullable=False,default=0)
    invalidated_at=Column(DateTime)
    invalidation_reason=Column(Text)
    __table_args__=(UniqueConstraint("ballot_id","category_id"),)
class Audit(Base):
    __tablename__="dca_final_audit_2026"
    id=Column(Integer,primary_key=True)
    action=Column(String(50),nullable=False)
    detail=Column(Text,nullable=False)
    created_at=Column(DateTime,default=now,nullable=False)
class WriteIn(Base):
    __tablename__="dca_final_writein_2026"
    candidate_id=Column(Integer,primary_key=True)
    category_id=Column(Integer,nullable=False)
    normalized_name=Column(String(250),nullable=False)
    __table_args__=(UniqueConstraint("category_id","normalized_name"),)

class CandidateMerge(Base):
    __tablename__="dca_final_candidate_merges_2026"
    source_id=Column(Integer,primary_key=True)
    target_id=Column(Integer,nullable=False,index=True)
    reason=Column(Text,nullable=False)
    created_at=Column(DateTime,default=now,nullable=False)

TABLES=[x.__table__ for x in (Election,Category,Candidate,Gate,Ballot,Vote,Audit,WriteIn,CandidateMerge)]

def normalize_writein(value):
    return " ".join(unicodedata.normalize("NFKC",value).split()).casefold()

def writein_candidate(db,c,value):
    name=" ".join(unicodedata.normalize("NFKC",value).split())
    if not 1<=len(name)<=100 or any(unicodedata.category(ch).startswith("C") for ch in name):
        abort(400,"Enter a valid write-in name of 1–100 characters.")
    normalized=normalize_writein(name)
    if c.id==68 and normalized=="tie":
        abort(400,"This nominee is not eligible for Best Footwork.")
    for p in db.query(Candidate).filter_by(category_id=c.id).all():
        if normalize_writein(p.name)==normalized:
            if p.disqualified_at:abort(400,"This nominee is not eligible.")
            if p.active:return p
            if not db.get(WriteIn,p.id):
                db.add(WriteIn(candidate_id=p.id,category_id=c.id,normalized_name=normalized))
            p.active=True
            return p
    lowest=db.query(func.min(Candidate.id)).scalar() or 0
    pid=min(0,lowest)-1
    p=Candidate(id=pid,category_id=c.id,name=name,nomination_count=0,position=100000+abs(pid),active=True)
    db.add(p)
    db.add(WriteIn(candidate_id=pid,category_id=c.id,normalized_name=normalized))
    db.flush()
    return p

def eligible_ballot_candidate(db,c,pid):
    """An active write-in can be selected like any other candidate in regular voting."""
    p=db.get(Candidate,pid)
    if not p or p.category_id!=c.id or not p.active or p.disqualified_at:
        return None
    if c.runoff_round and not p.runoff:
        return None
    return p

def activate_pending_writeins(db):
    """Automatically include prior unreviewed write-ins, preserving rejections and votes."""
    changed = db.query(Candidate).filter(
        Candidate.id.in_(db.query(WriteIn.candidate_id)),
        Candidate.active.is_(False), Candidate.disqualified_at.is_(None)
    ).update({Candidate.active: True}, synchronize_session="fetch")
    if changed:
        db.add(Audit(action="auto_include_writeins", detail=f"Included {changed} previously pending write-ins; vote records preserved."))
    return changed

def election(db,lock=False):
    db.execute(insert_for(db,Election).values(id=1,initialized=False,paused=False,released=False).on_conflict_do_nothing(index_elements=["id"]))
    q=db.query(Election).filter_by(id=1)
    return (q.with_for_update() if lock else q).one()
def initialize(db,e):
    if e.initialized:return
    edition=db.query(DCAEdition).filter_by(year=2026).first()
    if not edition:return
    stages=[(s,c) for s,c in stages_for(db,edition) if s.stage=="top25"]
    if not stages:return
    counts,_=get_counts(db,edition,include_pending=True)
    for stage,cat in stages:
        db.add(Category(id=cat.id,name=cat.name,description=cat.description,position=stage.position))
        rows=[r for r in counts.get(cat.id,[]) if r["count"]>0]
        cutoff=rows[min(4,len(rows)-1)]["count"] if rows else 0
        for i,row in enumerate(rows):
            nominee=db.get(DCANominee,row["id"])
            db.add(Candidate(id=row["id"],category_id=cat.id,name=row["name"],reason=nominee.description if nominee else None,nomination_count=row["count"],position=i,active=row["count"]>=cutoff))
    e.initialized=True
    db.add(Audit(action="initialize",detail="Official top 25; pending and approved nominees; fifth-place ties included."))
    db.flush()
def tally(db,cutoff=None):
    q=db.query(Vote.candidate_id,func.count(Vote.id)).join(Ballot,Ballot.id==Vote.ballot_id)
    if cutoff is None:q=q.filter(Vote.invalidated_at.is_(None))
    else:q=q.filter(Ballot.submitted_at<cutoff,(Vote.invalidated_at.is_(None)) | (Vote.invalidated_at>=cutoff))
    totals=dict(q.group_by(Vote.candidate_id).all())
    for source,target in db.query(CandidateMerge.source_id,CandidateMerge.target_id):
        totals[target]=totals.get(target,0)+totals.pop(source,0)
    return totals
def midnight(t):
    return t.replace(tzinfo=timezone.utc).astimezone(NY).replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)
def next_midnight(t):
    local=t.replace(tzinfo=timezone.utc).astimezone(NY)
    tomorrow=local.replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)
    return tomorrow.astimezone(timezone.utc).replace(tzinfo=None)

def category_open(c,t):
    return not c.paused and (START<=t<END if c.runoff_round==0 else c.runoff_end is not None and t<c.runoff_end)
def rows(db,e,t,admin=False):
    totals=tally(db,None if admin or e.released else midnight(t))
    result=[]
    for c in db.query(Category).order_by(Category.position,Category.id):
        people=db.query(Candidate).filter_by(category_id=c.id,active=True).filter(Candidate.disqualified_at.is_(None)).all()
        writein_ids={row[0] for row in db.query(WriteIn.candidate_id).filter_by(category_id=c.id)}
        if c.runoff_round and not e.released:people=[p for p in people if p.runoff]
        people.sort(key=lambda p:(not p.runoff if c.runoff_round else False,-totals.get(p.id,0),p.position))
        ranked=[];last=None;rank=0
        for i,p in enumerate(people,1):
            count=totals.get(p.id,0)
            rank_key=(p.runoff if c.runoff_round else True,count)
            if rank_key!=last:rank=i;last=rank_key
            ranked.append(dict(id=p.id,name=p.name,reason=p.reason,rank=rank,total=count if admin else None,writein=p.id in writein_ids))
        result.append(dict(id=c.id,name=c.name,description=c.description,open=category_open(c,t),paused=c.paused,runoff=c.runoff_round,end=c.runoff_end,people=ranked))
    return result
def open_due_runoffs(db,e,t):
    """Open tied categories once regular voting or the previous runoff ends."""
    if t<END or e.released or e.paused or not e.initialized:
        return 0
    totals=tally(db)
    opened=0
    for c in db.query(Category).order_by(Category.id):
        if c.paused or (c.runoff_end and t<c.runoff_end):
            continue
        people=db.query(Candidate).filter_by(category_id=c.id,active=True).filter(Candidate.disqualified_at.is_(None)).all()
        pool=[p for p in people if p.runoff] if c.runoff_round else people
        best=max((totals.get(p.id,0) for p in pool),default=-1)
        tied=[p for p in pool if totals.get(p.id,0)==best]
        if len(tied)<2:
            continue
        for p in people:
            p.runoff=p in tied
        c.runoff_round+=1
        c.runoff_end=t+timedelta(hours=72)
        db.add(Audit(action="auto_runoff",detail=f"Category {c.id}; round {c.runoff_round}; ends {c.runoff_end.isoformat()} UTC"))
        opened+=1
    if opened:
        db.flush()
    return opened

def install_final_voting(app,ns):
    factory=ns["SessionLocal"]
    Base.metadata.create_all(bind=ns["engine"],tables=TABLES,checkfirst=True)
    def prepare(db,t):
        e=election(db,True)
        if START<=t:
            initialize(db,e)
            p=db.get(Candidate,123)
            if p and p.category_id==68 and normalize_writein(p.name)=="tie" and not p.disqualified_at:
                p.active=False
                p.disqualified_at=t
                db.add(Audit(action="remove_nominee",detail="Best Footwork: Tie (owner request); records preserved."))
                db.flush()
            if not e.released:
                activate_pending_writeins(db)
                open_due_runoffs(db,e,t)
        return e
    def csrf():
        return session.setdefault("dca_final_csrf",secrets.token_urlsafe(32))
    def validate():
        if not secrets.compare_digest(request.form.get("csrf_token",""),csrf()):abort(400)
    def identity():
        return verified_nominator_hash() if verification_enabled() else None
    @app.get("/awards/dancers-choice/2026/results")
    def dca_final_results():
        t=now()
        with factory.begin() as db:
            e=prepare(db,t)
            categories=rows(db,e,t) if e.released else []
            winners=[dict(category=c["name"],person=p["name"],writein=p["writein"])
                     for c in categories for p in c["people"] if p["rank"]==1]
            return render_template("dca_final_results.html",released=e.released,
                                   winners=winners,categories=categories,year=2026)

    @app.route("/awards/dancers-choice/2026/voting",methods=["GET","POST"])
    def dca_final_voting():
        try:
            return ballot_response()
        except HTTPException as exc:
            if request.method!="POST" or exc.code not in (400,403,409):raise
            # The transaction has rolled back before handling the failed POST.
            if exc.code==403:
                flash("Verify your email to continue voting.","ballot_notice")
            elif exc.code==409:
                flash("This ballot could not be submitted. Check your voting status below.","ballot_notice")
            else:
                message=exc.description if exc.description in ("Closed category.","Invalid finalist.","Select at least one nominee.","Runoffs are restricted to tied finalists.","Enter a valid write-in name of 1–100 characters.","This nominee is not eligible.","This nominee is not eligible for Best Footwork.") else "Your ballot could not be submitted. Please review your selections and try again."
                flash(message,"ballot_notice")
            return redirect(url_for("dca_final_voting"),code=303)
    def ballot_response():
        t=now();who=identity()
        with factory.begin() as db:
            e=prepare(db,t)
            t=now()
            gate=db.get(Gate,who) if who else None
            remaining=max(0,ceil((gate.next_at-t).total_seconds())) if gate else 0
            if request.method=="POST":
                validate()
                if not who:abort(403)
                if e.paused or e.released or remaining:abort(409,"Voting is unavailable or your ballot cooldown has not expired.")
                selected=[]
                for key in request.form:
                    if not key.startswith("vote_"):continue
                    try:cid=int(key[5:]);values=request.form.getlist(key)
                    except ValueError:abort(400)
                    if len(values)!=1:abort(400)
                    c=db.get(Category,cid)
                    if not c or not category_open(c,t):abort(400,"Closed category.")
                    if values[0]=="writein":
                        if c.runoff_round:abort(400,"Runoffs are restricted to tied finalists.")
                        p=writein_candidate(db,c,request.form.get("writein_"+str(cid),""))
                    else:
                        try:pid=int(values[0])
                        except ValueError:abort(400)
                        p=eligible_ballot_candidate(db,c,pid)
                        if not p:abort(400,"Invalid finalist.")
                    selected.append((c,p))
                if not selected:abort(400,"Select at least one nominee.")
                # The election row lock serializes ballot validation on PostgreSQL.
                stmt=insert_for(db,Gate.__table__).values(voter=who,next_at=t+timedelta(hours=24))
                claim=stmt.on_conflict_do_update(index_elements=["voter"],set_={"next_at":t+timedelta(hours=24)},where=Gate.next_at<=t).returning(Gate.__table__.c.voter)
                if db.execute(claim).scalar_one_or_none()!=who:abort(409,"You already submitted a ballot within the last 24 hours.")
                b=Ballot(voter=who,submitted_at=t);db.add(b);db.flush()
                for c,p in selected:db.add(Vote(ballot_id=b.id,category_id=c.id,candidate_id=p.id,round=c.runoff_round))
                flash("Your ballot was submitted successfully.","ballot_success")
                return redirect(url_for("dca_final_voting"),code=303)
            cats=rows(db,e,t)
            visible=t<END or e.released
            # Closed standings stay hidden; active runoff candidates remain selectable.
            if not visible:
                for c in cats:
                    if not c["open"]:c["people"]=[]
                    else:
                        c["people"].sort(key=lambda p:p["name"].casefold())
                        for p in c["people"]:p["rank"]=None
            cutoff = midnight(t)
            public_ballot_count = db.query(Ballot).filter(Ballot.submitted_at < cutoff).count()
            return render_template("dca_final_voting.html",standings_refresh_seconds=max(1,ceil((next_midnight(t)-t).total_seconds())) if not e.released else 0,public_ballot_count=public_ballot_count,ballot_count_as_of=cutoff.replace(tzinfo=timezone.utc).astimezone(NY),categories=cats,verified=bool(who),remaining=remaining,csrf_token=csrf(),paused=e.paused,released=e.released,visible=visible,can_vote=bool(who and not remaining and not e.paused and not e.released),verification_available=verification_enabled())
    @app.context_processor
    def final_home_context():
        if request.endpoint not in ("ledger_home","home","index"):return {}
        t=now()
        if t<START:return {}
        with factory.begin() as db:
            e=prepare(db,t)
            leaders=[]
            if t<END and e.initialized:
                for c in rows(db,e,t):
                    names=[p["name"] for p in c["people"] if p["rank"]==1]
                    if names:leaders.append(dict(category=c["name"],name=", ".join(names)))
            random.shuffle(leaders)
            return dict(dca_final_home=True,dca_final_open=t<END and not e.paused and e.initialized,dca_final_leaders=leaders[:3],dca_final_released=e.released)
    @app.route("/admin/dca/final-voting",methods=["GET","POST"])
    @ns["admin_login_required"]
    def admin_final_voting():
        t=now()
        with factory.begin() as db:
            e=prepare(db,t)
            if request.method=="POST":
                validate();action=request.form.get("action");detail=""
                if e.released:abort(409,"Published results are locked.")
                if action=="pause":e.paused=not e.paused
                elif action=="category":
                    c=db.get(Category,request.form.get("id",type=int))
                    if not c:abort(404)
                    c.paused=not c.paused;detail=str(c.id)
                elif action=="invalidate":
                    v=db.get(Vote,request.form.get("id",type=int));reason=request.form.get("reason","").strip()
                    if not v or not reason or v.invalidated_at:abort(400)
                    v.invalidated_at=t;v.invalidation_reason=reason;detail=f"{v.id}: {reason}"
                elif action=="merge":
                    source=db.get(Candidate,request.form.get("id",type=int))
                    target=db.get(Candidate,request.form.get("target_id",type=int))
                    reason=request.form.get("reason","").strip()[:500]
                    if (not source or not target or source.id==target.id or not reason
                        or source.category_id!=target.category_id or not source.active or not target.active
                        or source.disqualified_at or target.disqualified_at
                        or db.get(CandidateMerge,source.id) or db.get(CandidateMerge,target.id)
                        or db.query(CandidateMerge).filter_by(target_id=source.id).first()):
                        abort(400)
                    db.add(CandidateMerge(source_id=source.id,target_id=target.id,reason=reason))
                    source.active=False
                    source.disqualified_at=t
                    detail=f"{source.id} -> {target.id}: {reason}; original votes preserved"
                elif action=="disqualify":
                    p=db.get(Candidate,request.form.get("id",type=int));reason=request.form.get("reason","").strip()
                    if not p or not p.active or p.disqualified_at or not reason:abort(400)
                    p.disqualified_at=t;p.active=False
                    if not db.get(WriteIn,p.id):
                        reserve=db.query(Candidate).filter_by(category_id=p.category_id,active=False).filter(Candidate.id>0,Candidate.disqualified_at.is_(None),~Candidate.id.in_(db.query(WriteIn.candidate_id))).order_by(Candidate.position).first()
                        if reserve:reserve.active=True
                    detail=f"{p.id}: {reason}"
                elif action=="runoff":
                    if t<END:abort(409)
                    c=db.get(Category,request.form.get("id",type=int))
                    if not c or (c.runoff_end and t<c.runoff_end):abort(409)
                    totals=tally(db);ps=db.query(Candidate).filter_by(category_id=c.id,active=True).filter(Candidate.disqualified_at.is_(None)).all()
                    pool=[p for p in ps if p.runoff] if c.runoff_round else ps
                    best=max((totals.get(p.id,0) for p in pool),default=-1)
                    tied=[p for p in pool if totals.get(p.id,0)==best]
                    if len(tied)<2:abort(409,"No first-place tie.")
                    for p in ps:p.runoff=p in tied
                    c.runoff_round+=1;c.runoff_end=t+timedelta(hours=72);detail=str(c.id)
                elif action=="release":
                    if t<END or not e.initialized:abort(409)
                    for c in rows(db,e,t,admin=True):
                        if (c["end"] and t<c["end"]) or c["paused"] or c["open"] or len([p for p in c["people"] if p["rank"]==1])>1:abort(409,"Resolve all first-place ties, paused categories and runoffs first.")
                    e.released=True
                else:abort(400)
                db.add(Audit(action=action,detail=detail));return redirect(url_for("admin_final_voting"),code=303)
            if request.args.get("export")=="1":
                import csv,io
                out=io.StringIO();w=csv.writer(out);w.writerow(["vote_id","ballot_id","voter_hash","category_id","candidate_id","round","submitted_at","invalidated_at","reason"])
                for v,b in db.query(Vote,Ballot).join(Ballot,Ballot.id==Vote.ballot_id).order_by(Vote.id):
                    reason=v.invalidation_reason or ""
                    if reason.startswith(("=","+","-","@","\t","\r")):reason="'"+reason
                    w.writerow([v.id,b.id,b.voter,v.category_id,v.candidate_id,v.round,b.submitted_at,v.invalidated_at,reason])
                return Response(out.getvalue(),mimetype="text/csv",headers={"Content-Disposition":"attachment; filename=dca-final-votes.csv","Cache-Control":"private, no-store"})
            records=db.query(Vote,Ballot).join(Ballot,Ballot.id==Vote.ballot_id).order_by(Vote.id.desc()).limit(200).all()
            names={p.id:p.name for p in db.query(Candidate)}
            contacts={c.submitter_hash:c.email_address for c in db.query(DCANominationContact).filter(DCANominationContact.submitter_hash.in_([b.voter for v,b in records])).all()} if records else {}
            summary = dict(
                ballots=db.query(Ballot).count(),
                voters=db.query(func.count(func.distinct(Ballot.voter))).scalar() or 0,
                votes=db.query(Vote).count(),
                today=db.query(Ballot).filter(Ballot.submitted_at >= midnight(t)).count(),
                invalidated=db.query(Vote).filter(Vote.invalidated_at.isnot(None)).count(),
            )
            category_counts = dict(db.query(Vote.category_id, func.count(Vote.id)).filter(Vote.invalidated_at.is_(None)).group_by(Vote.category_id).all())
            return render_template("dca_final_admin.html",summary=summary,category_counts=category_counts,categories=rows(db,e,t,admin=True),records=records,names=names,contacts=contacts,election=e,csrf_token=csrf())
