"""Verified editorial intake and private author drafts."""
from datetime import date
from html import escape
from io import BytesIO
import os
import secrets
import uuid
from urllib.parse import urlsplit
from flask import abort, redirect, render_template, request, session, url_for, jsonify
from sqlalchemy import text
from PIL import Image, ImageOps
from dca_rebuild.email_verification import verified_nominator_hash
from dca_rebuild.sitewide_accounts import _csrf, _validate_csrf
from dca_rebuild.editorial import CATEGORIES, clean_body
from dca_rebuild.editorial_studio import utc_now

DRAFT_ID = "f01e0010000000000000000000000001"
DRAFT_TITLE = "Outsider Audio Introduces LF-01, a Plugin Built for LiteFeet Music"
DRAFT_BODY = """<p>Aye Jae Beats is bringing a new production tool to the LiteFeet community. Developed under Outsider Audio, the music-production division of Outsiders, LF-01 is a creative channel and bus processor designed with the sound of LiteFeet in mind.</p>
<p>Development began around October 2026, with the closed beta starting November 30. The plugin is being tested in VST3 format for macOS and Windows. Its public release date remains to be confirmed.</p>
<h2>Built around the sound</h2>
<p>LF-01 brings several processing controls into one interface. Spank and OD offer ways to shape the attack and add drive, while Punch, Tone and Air give producers further control over the character of a sound. A spectrum analyzer provides a visual reference during processing, and clip and gain controls help manage levels.</p>
<p>The press kit describes more than 25 presets and eight interface colorways. The presets give producers starting points they can adjust to suit a particular sound or mix.</p>
<h2>A tool for the community</h2>
<p>LiteFeet music and dance have long developed together. Producers respond to the energy of dancers, and dancers find new ways to move to the rhythms producers create. A tool designed around that exchange puts the production process itself in focus.</p>
<p>The closed beta includes feedback from producers including BSNYEA and Strike Litening, according to the press kit. Their input offers an opportunity to evaluate the plugin in real production settings as development continues.</p>
<h2>What comes next</h2>
<p>LF-01 is still in closed beta based on the available press materials. The Vault will update this story when the release status and availability are confirmed.</p>"""

def install_editorial_intake(app, engine, studio):
    from sqlalchemy.orm import sessionmaker
    session_factory = sessionmaker(bind=engine)
    def schema():
        studio.schema()
        with engine.begin() as db:
            db.execute(text("CREATE TABLE IF NOT EXISTS vault_editorial_feature_dates (article_id VARCHAR(32) PRIMARY KEY, featured_at TIMESTAMP NOT NULL)"))
            db.execute(text("CREATE TABLE IF NOT EXISTS vault_release_seeds (name VARCHAR(80) PRIMARY KEY)"))
            db.execute(text("""CREATE TABLE IF NOT EXISTS vault_editorial_intake (
              id VARCHAR(32) PRIMARY KEY, owner VARCHAR(64) NOT NULL, kind VARCHAR(20) NOT NULL,
              title TEXT NOT NULL, body TEXT NOT NULL, author TEXT NOT NULL, category TEXT NOT NULL,
              sources TEXT NOT NULL, status VARCHAR(24) NOT NULL, note TEXT NOT NULL,
              updated_at TIMESTAMP NOT NULL)"""))
            db.execute(text("""CREATE TABLE IF NOT EXISTS vault_editorial_intake_history (
              id VARCHAR(32) PRIMARY KEY, intake_id VARCHAR(32) NOT NULL, snapshot TEXT NOT NULL,
              created_at TIMESTAMP NOT NULL)"""))
            db.execute(text("""CREATE TABLE IF NOT EXISTS vault_editorial_intake_images (
              id VARCHAR(32) PRIMARY KEY, owner VARCHAR(64) NOT NULL, data """ +
              ("BYTEA" if engine.dialect.name == "postgresql" else "BLOB") + " NOT NULL)"))
    # Seed once, leaving any existing article or draft untouched.
    schema()
    with engine.begin() as db:
        inserted = db.execute(text("INSERT INTO vault_release_seeds(name) VALUES ('lf01-draft') ON CONFLICT(name) DO NOTHING RETURNING name")).first()
        exists = db.execute(text("SELECT id FROM vault_writeups WHERE id=:id OR title=:title"),
                            dict(id=DRAFT_ID,title=DRAFT_TITLE)).first()
        if inserted and not exists:
            db.execute(text("""INSERT INTO vault_writeups
              (id,title,subtitle,event_date,category,author,body,cover_id,cover_caption,related,sources,status,updated_at)
              VALUES (:id,:title,'',:day,'Music & Production','teethecreative.co',:body,'','','',:sources,'draft',CURRENT_TIMESTAMP)
              ON CONFLICT(id) DO NOTHING"""), dict(id=DRAFT_ID,title=DRAFT_TITLE,day="2026-12-23",
              body=DRAFT_BODY,sources="Outsider Audio, LF-01 Press Kit v0.12.5"))
            db.execute(text("""INSERT INTO vault_editorial_meta(article_id,owner,review_note)
              VALUES (:id,'main-editor',:note) ON CONFLICT(article_id) DO NOTHING"""),
              dict(id=DRAFT_ID,note="Reconstructed from available press-kit draft. Before publication confirm beta/release status, complete tester roster, screenshots, Aye Jae Beats commentary and editorial preview. Attribute any first-ever claim to Outsider Audio."))

    def identity():
        who = verified_nominator_hash()
        if not who: abort(403)
        return who

    def fetch(db, ident, who=None):
        row = db.execute(text("SELECT * FROM vault_editorial_intake WHERE id=:id"),dict(id=ident)).mappings().first()
        if not row: abort(404)
        if who and row["owner"] != who: abort(403)
        return dict(row)

    @app.route("/editorial/submit", methods=["GET","POST"])
    def editorial_submit():
        who = verified_nominator_hash()
        if not who:
            return redirect(url_for("dca_verify_email",next=url_for("editorial_submit")),code=303)
        schema()
        ident = request.args.get("draft","")
        with engine.connect() as db:
            row = fetch(db,ident,who) if ident else {}
            drafts = db.execute(text("SELECT id,title,status,note FROM vault_editorial_intake WHERE owner=:who ORDER BY updated_at DESC"),dict(who=who)).mappings().all()
        if row and row["status"] not in ("draft","revision_requested"):
            abort(403)
        error = ""
        if request.method == "POST":
            _validate_csrf()
            kind=request.form.get("kind","")
            title=request.form.get("title","").strip()
            body=clean_body(request.form.get("body","")[:300001])
            author=request.form.get("author","").strip()
            category=request.form.get("category","")
            sources=request.form.get("sources","").strip()
            action=request.form.get("action","draft")
            row.update(kind=kind,title=title,body=body,author=author,category=category,sources=sources)
            if (kind not in ("proposal","writeup") or not 1 <= len(title) <= 250 or
                not 1 <= len(author) <= 100 or not 1 <= len(category) <= 60 or any(ord(ch)<32 for ch in category) or
                len(body)>300000 or len(sources)>10000 or action not in ("draft","submit")):
                error="Check the title, author, category and submission type."
            elif action=="submit" and not bleach_text(body):
                error="Add your proposal or article before submitting."
            else:
                status="submitted" if action=="submit" else "draft"
                ident=ident or uuid.uuid4().hex
                with engine.begin() as db:
                    if request.args.get("draft"):
                        import json
                        old=fetch(db,ident,who)
                        db.execute(text("INSERT INTO vault_editorial_intake_history(id,intake_id,snapshot,created_at) VALUES(:id,:item,:snapshot,:now)"),
                                   dict(id=uuid.uuid4().hex,item=ident,snapshot=json.dumps(old,default=str),now=utc_now()))
                    db.execute(text("""INSERT INTO vault_editorial_intake
                      (id,owner,kind,title,body,author,category,sources,status,note,updated_at)
                      VALUES(:id,:owner,:kind,:title,:body,:author,:category,:sources,:status,'',:now)
                      ON CONFLICT(id) DO UPDATE SET kind=:kind,title=:title,body=:body,author=:author,
                      category=:category,sources=:sources,status=:status,updated_at=:now"""),
                      dict(id=ident,owner=who,kind=kind,title=title,body=body,author=author,
                           category=category,sources=sources,status=status,now=utc_now()))
                if action=="submit":
                    from dca_rebuild.visitor_actions import record_action
                    record_action(session_factory, "Editorial submission sent")
                return redirect(url_for("editorial_submit",saved=1),code=303)
        with engine.connect() as db:
            custom=db.execute(text("SELECT DISTINCT category FROM vault_editorial_intake ORDER BY category")).scalars().all()
        return render_template("editorial_intake.html",row=row,drafts=drafts,categories=tuple(dict.fromkeys((*CATEGORIES,*custom))),
                               csrf=_csrf(),error=error,admin=False)

    @app.post("/editorial/submit/image")
    def editorial_intake_image():
        who=identity()
        _validate_csrf()
        schema()
        upload=request.files.get("image")
        try:
            if not upload: raise ValueError()
            data=upload.stream.read(10*1024*1024+1)
            if len(data)>10*1024*1024: raise ValueError()
            with Image.open(BytesIO(data)) as image:
                if image.width*image.height>25000000: raise ValueError()
                image=ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((1800,1800))
                out=BytesIO();image.save(out,"JPEG",quality=86,optimize=True)
        except Exception:
            return jsonify(error="Choose a valid image under 10 MB."),400
        ident=uuid.uuid4().hex
        with engine.begin() as db:
            db.execute(text("INSERT INTO vault_editorial_intake_images(id,owner,data) VALUES(:id,:owner,:data)"),
                       dict(id=ident,owner=who,data=out.getvalue()))
        return jsonify(url=url_for("editorial_intake_image_read",ident=ident))

    @app.get("/editorial/submit/image/<ident>")
    def editorial_intake_image_read(ident):
        schema()
        with engine.connect() as db:
            row=db.execute(text("SELECT owner,data FROM vault_editorial_intake_images WHERE id=:id"),dict(id=ident)).first()
            if not row: abort(404)
            # Images are public only when referenced by a published article.
            published=db.execute(text("SELECT id FROM vault_writeups WHERE status='published' AND body LIKE :path LIMIT 1"),
                                 dict(path="%/editorial/submit/image/"+ident+"%")).first()
        if not published and not session.get("ledger_admin_authenticated") and verified_nominator_hash()!=row.owner:
            abort(403)
        from flask import Response
        return Response(bytes(row.data),mimetype="image/jpeg",headers={"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"})

    @app.route("/admin/editorial/intake", methods=["GET","POST"])
    def editorial_intake_admin():
        if not session.get("ledger_admin_authenticated"): abort(403)
        schema()
        if request.method=="POST":
            _validate_csrf()
            ident=request.form.get("id","")
            action=request.form.get("action","")
            note=request.form.get("note","").strip()[:2000]
            if action not in ("review","revision_requested","approved","rejected"): abort(400)
            with engine.begin() as db:
                row=fetch(db,ident)
                if row["status"] not in ("submitted","review","revision_requested"): abort(400)
                db.execute(text("UPDATE vault_editorial_intake SET status=:status,note=:note,updated_at=:now WHERE id=:id"),
                           dict(status=action,note=note,now=utc_now(),id=ident))
                if action=="approved" and row["kind"]=="writeup":
                    article=uuid.uuid4().hex
                    db.execute(text("""INSERT INTO vault_writeups
                      (id,title,subtitle,event_date,category,author,body,cover_id,cover_caption,related,sources,status,updated_at)
                      VALUES(:id,:title,'',:day,:category,:author,:body,'','','',:sources,'draft',CURRENT_TIMESTAMP)"""),
                      dict(id=article,title=row["title"],day=date.today().isoformat(),category=row["category"],
                           author=row["author"],body=clean_body(row["body"]),sources=row["sources"]))
                    db.execute(text("INSERT INTO vault_editorial_meta(article_id,owner,review_note) VALUES(:id,:owner,:note)"),
                               dict(id=article,owner=row["owner"],note=note))
            notify_author(engine,row["owner"],action,row["title"])
            return redirect(url_for("editorial_intake_admin"),code=303)
        with engine.connect() as db:
            rows=db.execute(text("SELECT * FROM vault_editorial_intake ORDER BY updated_at DESC LIMIT 200")).mappings().all()
        return render_template("editorial_intake.html",rows=rows,admin=True,csrf=_csrf())

def bleach_text(body):
    import bleach
    return bleach.clean(body,tags=[],strip=True).strip()

def notify_author(engine, owner, status, title):
    """Best-effort notification to a verified author after a review decision."""
    from dca_rebuild.models import DCANominationContact
    import requests
    from flask import current_app
    key=os.environ.get("RESEND_API_KEY","").strip()
    sender=os.environ.get("RESEND_FROM_EMAIL","").strip()
    if not key or not sender: return
    with engine.connect() as db:
        email=db.execute(text("SELECT email_address FROM ledger_dca_nomination_contacts WHERE submitter_hash=:id"),dict(id=owner)).scalar()
    if not email: return
    try:
        response=requests.post("https://api.resend.com/emails",headers={"Authorization":"Bearer "+key},
          json={"from":sender,"to":[email],"subject":"LiteFeet Vault editorial update",
                "text":f"Your submission {title} has been marked {status.replace('_',' ')}. Sign in to the Vault to view the review."},timeout=10)
        response.raise_for_status()
    except requests.RequestException:
        current_app.logger.warning("Editorial notification delivery failed")
