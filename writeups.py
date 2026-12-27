"""Editorial write-ups: private drafts, public chronological archive."""
import re
import secrets
import uuid
from datetime import date
from io import BytesIO
from urllib.parse import urlsplit
from flask import abort, flash, redirect, render_template, request, session, url_for, send_file
from sqlalchemy import text
from markupsafe import Markup
import bleach
from PIL import Image, ImageOps

CATEGORIES = ("Music & Production", "Culture", "History", "Community", "Innovation", "Interviews")
FIELDS = ("title", "subtitle", "event_date", "category", "author", "body", "cover_id", "cover_caption", "related", "sources")
TAGS = ["p","br","div","h2","h3","h4","strong","b","em","i","u","s","blockquote","ul","ol","li","a","img","hr","video","source"]
def clean_body(value):
    return bleach.clean(value, tags=TAGS, attributes={"a":["href","title"],"img":["src","alt","title"],"video":["src","controls","preload"],"source":["src","type"]}, protocols=["http","https"], strip=True)

def register_writeups(app, engine, is_admin):
    def guard():
        if not session.get("admin_logged_in") or not is_admin():
            abort(403)
    def token():
        if not session.get("writeups_csrf"):
            session["writeups_csrf"] = secrets.token_urlsafe(32)
        return session["writeups_csrf"]
    def check():
        if not secrets.compare_digest(token(), request.form.get("csrf","")):
            abort(400)
    def schema():
        binary = "BYTEA" if engine.dialect.name == "postgresql" else "BLOB"
        with engine.begin() as c:
            c.execute(text("""CREATE TABLE IF NOT EXISTS vault_writeups (
                id VARCHAR(32) PRIMARY KEY, title TEXT NOT NULL, subtitle TEXT NOT NULL,
                event_date VARCHAR(10) NOT NULL, category TEXT NOT NULL, author TEXT NOT NULL,
                body TEXT NOT NULL, cover_id VARCHAR(32) NOT NULL, cover_caption TEXT NOT NULL,
                related TEXT NOT NULL, sources TEXT NOT NULL, status VARCHAR(12) NOT NULL,
                published_at TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""))
            c.execute(text(f"""CREATE TABLE IF NOT EXISTS vault_writeup_images (
                id VARCHAR(32) PRIMARY KEY, article_id VARCHAR(32) NOT NULL, data {binary} NOT NULL
            )"""))
            c.execute(text("CREATE INDEX IF NOT EXISTS vault_writeups_chronology ON vault_writeups(status,event_date)"))
    def read(article_id, public=False):
        schema()
        with engine.connect() as c:
            row = c.execute(text("SELECT * FROM vault_writeups WHERE id=:id"+(" AND status='published'" if public else "")),{"id":article_id}).mappings().first()
        if not row: abort(404)
        return dict(row)
    def article_view(row, preview=False):
        links=[]
        for line in row["related"].splitlines():
            label, sep, target = line.partition("|")
            target=target.strip()
            if sep and target.startswith("/") and not target.startswith("//") and not any(ch in target for ch in ("\\","\r","\n")):
                links.append((label.strip(),target))
        return render_template("writeup_detail.html", article=row, body=Markup(clean_body(row["body"])), related_links=links, preview=preview)
    @app.get("/timeline")
    def vault_timeline():
        schema()
        page=max(1,request.args.get("page",1,type=int))
        with engine.connect() as c:
            rows=c.execute(text("SELECT id,title,subtitle,event_date,category,author,cover_id FROM vault_writeups WHERE status='published' ORDER BY event_date DESC,id DESC LIMIT 26 OFFSET :offset"),{"offset":(page-1)*25}).mappings().all()
        return render_template("writeups_list.html", rows=rows[:25], admin=False,page=page,more=len(rows)>25)
    @app.get("/timeline/<article_id>")
    def vault_writeup(article_id):
        return article_view(read(article_id,True))
    @app.get("/writeup-images/<image_id>")
    def vault_writeup_image(image_id):
        schema()
        with engine.connect() as c:
            row=c.execute(text("SELECT i.data,a.status FROM vault_writeup_images i JOIN vault_writeups a ON a.id=i.article_id WHERE i.id=:id"),{"id":image_id}).first()
        if not row: abort(404)
        if row.status != "published": guard()
        response=send_file(BytesIO(bytes(row.data)),mimetype="image/jpeg",max_age=0)
        response.headers["Cache-Control"]="private, no-store"
        response.headers["X-Content-Type-Options"]="nosniff"
        return response
    @app.get("/admin/write-ups")
    def vault_writeups_admin():
        guard(); schema()
        page=max(1,request.args.get("page",1,type=int))
        q=request.args.get("q","").strip()[:200]
        with engine.connect() as c:
            rows=c.execute(text("SELECT id,title,event_date,category,author,status,updated_at FROM vault_writeups WHERE lower(title) LIKE :q ORDER BY updated_at DESC,id DESC LIMIT 26 OFFSET :offset"),{"q":"%"+q.lower()+"%","offset":(page-1)*25}).mappings().all()
        return render_template("writeups_list.html", rows=rows[:25],admin=True,page=page,more=len(rows)>25,q=q)
    @app.route("/admin/write-ups/new",methods=["GET","POST"])
    @app.route("/admin/write-ups/<article_id>/edit",methods=["GET","POST"])
    def vault_writeup_edit(article_id=None):
        guard(); schema()
        row=read(article_id) if article_id else dict(id="",title="",subtitle="",event_date=date.today().isoformat(),category=CATEGORIES[0],author="teethecreative.co",body="",cover_id="",cover_caption="",related="",sources="",status="draft")
        error=""
        if request.method=="POST":
            check()
            action=request.form.get("action","draft")
            if action not in ("draft","publish","save","preview","delete"): abort(400)
            if action=="delete":
                if not article_id: abort(400)
                with engine.begin() as c:
                    c.execute(text("DELETE FROM vault_writeup_images WHERE article_id=:id"),{"id":article_id})
                    c.execute(text("DELETE FROM vault_writeups WHERE id=:id"),{"id":article_id})
                return redirect(url_for("vault_writeups_admin"))
            row.update({k:request.form.get(k,"").strip() for k in FIELDS if k!="cover_id"})
            row["body"]=clean_body(row["body"])
            row["author"]=row["author"] or "teethecreative.co"
            if not row["title"] or len(row["title"])>250 or len(row["body"])>300000 or row["category"] not in CATEGORIES:
                error="Enter a title (up to 250 characters), a valid category and an article under 300,000 characters."
            try: date.fromisoformat(row["event_date"])
            except ValueError: error="Enter a valid timeline date."
            if action=="publish" and not bleach.clean(row["body"],tags=[],strip=True).strip(): error="Add article text before publishing."
            upload=request.files.get("cover")
            image_data=None
            if upload and upload.filename and not error:
                try:
                    raw=upload.stream.read(10*1024*1024+1)
                    if len(raw)>10*1024*1024: raise ValueError()
                    with Image.open(BytesIO(raw)) as im:
                        if im.width*im.height>25000000: raise ValueError()
                        im=ImageOps.exif_transpose(im).convert("RGB")
                        im.thumbnail((1800,1800))
                        out=BytesIO(); im.save(out,"JPEG",quality=86,optimize=True); image_data=out.getvalue()
                except Exception: error="Choose a valid image under 10 MB and 25 megapixels."
            if not error:
                row["id"]=article_id or uuid.uuid4().hex
                old_cover=row["cover_id"]
                if request.form.get("remove_cover"): row["cover_id"]=""
                if image_data: row["cover_id"]=uuid.uuid4().hex
                status="published" if action=="publish" else "draft" if action=="draft" else row["status"]
                if action=="preview" and row["status"]=="published":
                    # Do not overwrite a live article merely to preview unsaved changes.
                    row["cover_id"]=old_cover
                    return article_view(row,True)
                params={k:row[k] for k in FIELDS}
                params.update(id=row["id"],status=status)
                with engine.begin() as c:
                    if image_data:
                        c.execute(text("INSERT INTO vault_writeup_images(id,article_id,data) VALUES(:id,:article_id,:data)"),{"id":row["cover_id"],"article_id":row["id"],"data":image_data})
                    c.execute(text("INSERT INTO vault_writeups(id,"+",".join(FIELDS)+",status,published_at) VALUES(:id,"+",".join(":"+k for k in FIELDS)+",:status,CASE WHEN :status='published' THEN CURRENT_TIMESTAMP ELSE NULL END) ON CONFLICT(id) DO UPDATE SET "+",".join(k+"=:"+k for k in FIELDS)+",status=:status,updated_at=CURRENT_TIMESTAMP,published_at=CASE WHEN :status='published' THEN COALESCE(vault_writeups.published_at,CURRENT_TIMESTAMP) ELSE vault_writeups.published_at END"),params)
                    if old_cover and old_cover!=row["cover_id"]:
                        c.execute(text("DELETE FROM vault_writeup_images WHERE id=:id AND article_id=:article"),{"id":old_cover,"article":row["id"]})
                if action=="preview": return redirect(url_for("vault_writeup_preview",article_id=row["id"]))
                return redirect(url_for("vault_writeup_edit",article_id=row["id"],saved=1))
        return render_template("writeup_edit.html",article=row,categories=CATEGORIES,csrf=token(),error=error)
    @app.get("/admin/write-ups/<article_id>/preview")
    def vault_writeup_preview(article_id):
        guard()
        return article_view(read(article_id),True)


    from writeup_shares import register_writeup_shares
    register_writeup_shares(app, engine, guard, token, check, read, clean_body)
