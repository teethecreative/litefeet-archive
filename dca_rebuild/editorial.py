"""Editorial write-ups: private drafts, public chronological archive."""
import re
import secrets
import uuid
from datetime import date, timedelta
from io import BytesIO
from urllib.parse import urlsplit
from flask import abort, flash, redirect, render_template, request, session, url_for, send_file, make_response
from sqlalchemy import text
from markupsafe import Markup
import bleach
from PIL import Image, ImageOps

CATEGORIES = ("News", "Culture & History", "Dancer Profiles", "Music & Production", "Battles & Events", "Interviews", "Research & Analysis", "Technology & Innovation", "Opinion", "Community Stories", "Culture", "History", "Community", "Innovation")
FIELDS = ("title", "subtitle", "event_date", "category", "author", "body", "cover_id", "cover_caption", "related", "sources")
TAGS = ["p","br","div","h2","h3","h4","strong","b","em","i","u","s","blockquote","ul","ol","li","a","img","hr","video","source"]
def clean_body(value):
    return bleach.clean(value, tags=TAGS, attributes={"a":["href","title"],"img":["src","alt","title"],"video":["src","controls","preload"],"source":["src","type"]}, protocols=["http","https"], strip=True)

def register_writeups(app, engine, private_hash=None):
    from dca_rebuild.editorial_studio import EditorialStudio, parse_schedule, utc_now, NY
    from datetime import datetime
    studio = EditorialStudio(engine, private_hash)
    from dca_rebuild.editorial_intake import install_editorial_intake

    def categories():
        with engine.connect() as db:
            custom=db.execute(text("SELECT DISTINCT category FROM vault_editorial_intake WHERE status <> 'draft' ORDER BY category")).scalars().all()
            published=db.execute(text("SELECT DISTINCT category FROM vault_writeups ORDER BY category")).scalars().all()
        return tuple(dict.fromkeys((*CATEGORIES,*custom,*published)))

    def guard():
        if not session.get("ledger_admin_authenticated"):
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
            c.execute(text("CREATE TABLE IF NOT EXISTS vault_writeup_shares (article_id VARCHAR(32) PRIMARY KEY, token_hash VARCHAR(64) NOT NULL UNIQUE)"))
    def read(article_id, public=False):
        schema()
        studio.release_due()
        with engine.connect() as c:
            row = c.execute(text("SELECT * FROM vault_writeups WHERE id=:id"+(" AND status='published'" if public else "")),{"id":article_id}).mappings().first()
        if not row: abort(404)
        return dict(row)
    def article_view(row, preview=False, share_token=None, related=None):
        from dca_rebuild.email_verification import verified_nominator_hash
        meta=studio.metadata(row["id"]) if row.get("id") else {}
        public_comments=[]
        likes=0
        liked=False
        who=None
        if not preview:
            who=verified_nominator_hash()
            with engine.connect() as c:
                likes=c.execute(text("SELECT COUNT(*) FROM vault_editorial_reactions WHERE article_id=:id"), {"id":row["id"]}).scalar()
                liked=bool(who and c.execute(text("SELECT 1 FROM vault_editorial_reactions WHERE article_id=:id AND identity=:who"),
                                           {"id":row["id"],"who":who}).scalar())
                public_comments=c.execute(text("""SELECT author,comment,created_at FROM vault_editorial_public_comments
                    WHERE article_id=:id AND approved=1 ORDER BY created_at DESC LIMIT 100"""), {"id":row["id"]}).mappings().all()
        links=[]
        for line in row["related"].splitlines():
            label, sep, target = line.partition("|")
            target=target.strip()
            if sep and target.startswith("/") and not target.startswith("//") and not any(ch in target for ch in ("\\","\r","\n")):
                links.append((label.strip(),target))
        return render_template("writeup_detail.html", article=row, body=Markup(clean_body(row["body"])), related_links=links, preview=preview, share_token=share_token, related_stories=related or [], csrf=token() if share_token or who else None,
            editorial_meta=meta, public_comments=public_comments, likes=likes, liked=liked, signed_in=bool(who))
    @app.get("/editorial")
    def vault_timeline_editorial():
        schema()
        studio.release_due()
        page=max(1,request.args.get("page",1,type=int))
        category=request.args.get("category","")
        q=request.args.get("q","").strip()[:120]
        if category and category not in categories():
            category=""
        where="a.status='published' AND (:category='' OR a.category=:category) AND (:q='' OR lower(a.title) LIKE :pattern OR lower(a.subtitle) LIKE :pattern OR lower(a.author) LIKE :pattern)"
        params=dict(category=category,q=q.lower(),pattern="%"+q.lower()+"%",offset=(page-1)*24)
        select="""SELECT a.*, COALESCE(m.featured,0) AS featured,
            COALESCE(v.views,0) AS views FROM vault_writeups a
            LEFT JOIN vault_editorial_meta m ON m.article_id=a.id
            LEFT JOIN vault_editorial_feature_dates f ON f.article_id=a.id
            LEFT JOIN (SELECT article_id,SUM(count) AS views FROM vault_editorial_views GROUP BY article_id) v ON v.article_id=a.id """
        with engine.connect() as c:
            all_features=[]
            if not category and not q:
                all_features=c.execute(text(select+""" WHERE a.status='published' ORDER BY
                    CASE WHEN a.published_at >= :recent THEN 0 WHEN COALESCE(m.featured,0)=1 AND COALESCE(f.featured_at,a.published_at) >= :recent THEN 1 ELSE 2 END,
                    CASE WHEN a.published_at >= :recent THEN a.published_at END DESC,
                    CASE WHEN COALESCE(m.featured,0)=1 AND COALESCE(f.featured_at,a.published_at) >= :recent THEN 1 ELSE 0 END DESC, COALESCE(v.views,0) DESC, a.published_at DESC LIMIT 3"""),
                    {"recent":utc_now()-timedelta(days=7)}).mappings().all()
            excluded=""
            for i, item in enumerate(all_features):
                params["feature"+str(i)]=item["id"]
            if all_features:
                excluded=" AND a.id NOT IN ("+",".join(":feature"+str(i) for i in range(len(all_features)))+")"
            rows=c.execute(text(select+" WHERE "+where+excluded+" ORDER BY a.published_at DESC,a.id DESC LIMIT 25 OFFSET :offset"),params).mappings().all()
            features=all_features if page==1 else []
        role,_=studio.role()
        stories=rows[:24]
        return render_template("editorial_public.html", stories=stories, features=features,
            categories=categories(), category=category, q=q, page=page, more=len(rows)>24,
            can_manage=role in ("owner","editor","writer"))
    @app.get("/editorial/<article_id>")
    def vault_writeup(article_id):
        row=read(article_id,True)
        try:
            studio.record_view(article_id)
        except Exception:
            app.logger.exception("Editorial view recording failed")
        with engine.connect() as c:
            related=c.execute(text("""SELECT id,title,subtitle,category,author,cover_id,published_at
                FROM vault_writeups WHERE status='published' AND category=:category AND id<>:id
                ORDER BY published_at DESC LIMIT 3"""), {"category":row["category"],"id":article_id}).mappings().all()
        return article_view(row, related=related)
    @app.get("/writeup-images/<image_id>")
    def vault_writeup_image(image_id):
        schema()
        with engine.connect() as c:
            row=c.execute(text("SELECT i.data,a.status,a.cover_id FROM vault_writeup_images i JOIN vault_writeups a ON a.id=i.article_id WHERE i.id=:id"),{"id":image_id}).first()
        if not row: abort(404)
        if row.status != "published" or row.cover_id != image_id:
            with engine.connect() as c:
                article_id=c.execute(text("SELECT article_id FROM vault_writeup_images WHERE id=:id"), {"id":image_id}).scalar()
            studio.require(article_id)
        response=send_file(BytesIO(bytes(row.data)),mimetype="image/jpeg",max_age=0)
        response.headers["Cache-Control"]="private, no-store"
        response.headers["X-Content-Type-Options"]="nosniff"
        return response
    @app.get("/admin/write-ups")
    def vault_writeups_admin():
        schema(); studio.release_due()
        role,who=studio.require()
        page=max(1,request.args.get("page",1,type=int))
        q=request.args.get("q","").strip()[:200]
        with engine.connect() as c:
            rows=c.execute(text("""SELECT a.*,COALESCE(m.featured,0) AS featured,m.scheduled_at,m.review_note
                FROM vault_writeups a LEFT JOIN vault_editorial_meta m ON m.article_id=a.id
                WHERE lower(a.title) LIKE :q AND (:all_rows=1 OR m.owner=:who)
                ORDER BY a.updated_at DESC,a.id DESC LIMIT 26 OFFSET :offset"""),
                {"q":"%"+q.lower()+"%","offset":(page-1)*25,"all_rows":int(role!="writer"),"who":who}).mappings().all()
            counts=c.execute(text("""SELECT a.status,COUNT(*) AS n FROM vault_writeups a
                LEFT JOIN vault_editorial_meta m ON m.article_id=a.id
                WHERE (:all_rows=1 OR m.owner=:who) GROUP BY a.status"""),
                {"all_rows":int(role!="writer"),"who":who}).mappings().all()
            views=c.execute(text("""SELECT a.id,a.title,COALESCE(SUM(v.count),0) AS views FROM vault_writeups a
                LEFT JOIN vault_editorial_meta m ON m.article_id=a.id
                LEFT JOIN vault_editorial_views v ON v.article_id=a.id
                WHERE (:all_rows=1 OR m.owner=:who) AND a.status='published'
                GROUP BY a.id,a.title ORDER BY views DESC LIMIT 10"""),
                {"all_rows":int(role!="writer"),"who":who}).mappings().all()
            calendar=c.execute(text("""SELECT a.id,a.title,a.status,m.scheduled_at FROM vault_writeups a
                JOIN vault_editorial_meta m ON m.article_id=a.id WHERE a.status='scheduled'
                AND (:all_rows=1 OR m.owner=:who) ORDER BY m.scheduled_at LIMIT 30"""),
                {"all_rows":int(role!="writer"),"who":who}).mappings().all()
        return render_template("editorial_dashboard.html",rows=rows[:25],counts={r["status"]:r["n"] for r in counts},
            views=views,calendar=calendar,role=role,more=len(rows)>25,page=page,q=q)
    @app.route("/admin/write-ups/new",methods=["GET","POST"])
    @app.route("/admin/write-ups/<article_id>/edit",methods=["GET","POST"])
    def vault_writeup_edit(article_id=None):
        schema(); studio.release_due()
        role,who=studio.require(article_id)
        row=read(article_id) if article_id else dict(id="",title="",subtitle="",event_date=date.today().isoformat(),category=CATEGORIES[0],author="teethecreative.co",body="",cover_id="",cover_caption="",related="",sources="",status="draft")
        meta=studio.metadata(article_id) if article_id else dict(featured=0,scheduled_at=None,review_note="")
        if role != "owner" and row["status"] in ("published","scheduled") and request.method=="POST":
            abort(403)
        error=""
        if request.method=="POST":
            check()
            action=request.form.get("action","draft")
            if action not in ("draft","publish","save","preview","delete","restore","submit","schedule"): abort(400)
            if action in ("publish","schedule","delete","restore") and role != "owner": abort(403)
            if action=="submit" and row["status"] not in ("draft","review"): abort(400)
            scheduled=None
            if action=="schedule":
                try:
                    scheduled=parse_schedule(request.form.get("scheduled_at",""))
                    if not scheduled or scheduled <= utc_now(): raise ValueError()
                except (ValueError,TypeError): error="Choose a future publication time in New York time."
            if action in ("delete","restore"):
                if not article_id: abort(400)
                if action=="restore" and row["status"]!="archived": abort(400)
                with engine.begin() as c:
                    studio.snapshot(c,row)
                    c.execute(text("DELETE FROM vault_writeup_shares WHERE article_id=:id"),{"id":article_id})
                    c.execute(text("UPDATE vault_writeups SET status=:status,updated_at=CURRENT_TIMESTAMP WHERE id=:id"),
                              {"id":article_id,"status":"archived" if action=="delete" else "draft"})
                return redirect(url_for("vault_writeups_admin"))
            row.update({k:request.form.get(k,"").strip() for k in FIELDS if k!="cover_id"})
            row["body"]=clean_body(row["body"])
            row["author"]=row["author"] or "teethecreative.co"
            if not row["title"] or len(row["title"])>250 or len(row["body"])>300000 or row["category"] not in categories():
                error="Enter a title (up to 250 characters), a valid category and an article under 300,000 characters."
            try: date.fromisoformat(row["event_date"])
            except ValueError: error="Enter a valid timeline date."
            if action in ("publish","schedule","submit") and not bleach.clean(row["body"],tags=[],strip=True).strip(): error="Add article text before publishing."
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
                status={"publish":"published","draft":"draft","submit":"review","schedule":"scheduled"}.get(action,row["status"])
                if action=="preview" and row["status"]=="published":
                    # Do not overwrite a live article merely to preview unsaved changes.
                    row["cover_id"]=old_cover
                    response=make_response(article_view(row,True))
                    response.headers["Cache-Control"]="private, no-store"
                    response.headers["X-Robots-Tag"]="noindex, nofollow"
                    return response
                params={k:row[k] for k in FIELDS}
                params.update(id=row["id"],status=status)
                with engine.begin() as c:
                    if article_id:
                        original=c.execute(text("SELECT * FROM vault_writeups WHERE id=:id"), {"id":article_id}).mappings().first()
                        studio.snapshot(c,dict(original))
                    if image_data:
                        c.execute(text("INSERT INTO vault_writeup_images(id,article_id,data) VALUES(:id,:article_id,:data)"),{"id":row["cover_id"],"article_id":row["id"],"data":image_data})
                    c.execute(text("INSERT INTO vault_writeups(id,"+",".join(FIELDS)+",status,published_at) VALUES(:id,"+",".join(":"+k for k in FIELDS)+",:status,CASE WHEN :status='published' THEN CURRENT_TIMESTAMP ELSE NULL END) ON CONFLICT(id) DO UPDATE SET "+",".join(k+"=:"+k for k in FIELDS)+",status=:status,updated_at=CURRENT_TIMESTAMP,published_at=CASE WHEN :status='published' THEN COALESCE(vault_writeups.published_at,CURRENT_TIMESTAMP) ELSE vault_writeups.published_at END"),params)
                    c.execute(text("""INSERT INTO vault_editorial_meta(article_id,owner,featured,scheduled_at,review_note)
                        VALUES(:id,:owner,:featured,:scheduled,'') ON CONFLICT(article_id) DO UPDATE SET
                        featured=:featured,scheduled_at=:scheduled"""),
                        {"id":row["id"],"owner":who if role!="owner" else "main-editor",
                         "featured":int(bool(request.form.get("featured"))) if role=="owner" else meta.get("featured",0),
                         "scheduled":scheduled if action=="schedule" else (meta.get("scheduled_at") if status=="scheduled" else None)})
                    if role=="owner":
                        if request.form.get("featured") and not meta.get("featured"):
                            c.execute(text("""INSERT INTO vault_editorial_feature_dates(article_id,featured_at)
                              VALUES(:id,:now) ON CONFLICT(article_id) DO UPDATE SET featured_at=:now"""),
                              dict(id=row["id"],now=utc_now()))
                        elif not request.form.get("featured"):
                            c.execute(text("DELETE FROM vault_editorial_feature_dates WHERE article_id=:id"),dict(id=row["id"]))
                    c.execute(text("""UPDATE vault_editorial_meta SET author_bio=:bio,seo_title=:title,
                        seo_description=:description WHERE article_id=:id"""),
                        {"id":row["id"],"bio":request.form.get("author_bio","")[:2000],
                         "title":request.form.get("seo_title","")[:250],
                         "description":request.form.get("seo_description","")[:350]})
                if action=="preview": return redirect(url_for("vault_writeup_preview",article_id=row["id"]))
                return redirect(url_for("vault_writeup_edit",article_id=row["id"],saved=1))
        comments=[]
        if article_id:
            with engine.connect() as c:
                comments=c.execute(text("SELECT author,comment,created_at FROM vault_editorial_comments WHERE article_id=:id ORDER BY created_at"), {"id":article_id}).mappings().all()
        from zoneinfo import ZoneInfo
        schedule_local=meta.get("scheduled_at")
        if schedule_local:
            from datetime import timezone
            if isinstance(schedule_local,str): schedule_local=datetime.fromisoformat(schedule_local)
            schedule_local=schedule_local.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%dT%H:%M")
        return render_template("writeup_edit.html",article=row,categories=categories(),csrf=token(),error=error,
            role=role,meta=meta,comments=comments,schedule_local=schedule_local)
    @app.post("/admin/write-ups/<article_id>/share")
    def vault_writeup_share(article_id):
        studio.require(article_id); check(); read(article_id)
        import hashlib
        with engine.begin() as c:
            c.execute(text("DELETE FROM vault_writeup_shares WHERE article_id=:id"), {"id":article_id})
            if request.form.get("action") == "revoke":
                return redirect(url_for("vault_writeup_edit", article_id=article_id))
            token_value = secrets.token_urlsafe(32)
            c.execute(text("INSERT INTO vault_writeup_shares(article_id,token_hash) VALUES(:id,:hash)"),
                      {"id":article_id, "hash":hashlib.sha256(token_value.encode()).hexdigest()})
        response = make_response(render_template("writeup_share.html", article_id=article_id,
            share_url=url_for("vault_writeup_shared", token=token_value, _external=True)))
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def shared_article(token):
        import hashlib
        schema()
        with engine.connect() as c:
            article_id = c.execute(text("SELECT article_id FROM vault_writeup_shares WHERE token_hash=:hash"),
                {"hash":hashlib.sha256(token.encode()).hexdigest()}).scalar()
        if not article_id: abort(404)
        return read(article_id)

    @app.get("/editorial-share/<token>")
    def vault_writeup_shared(token):
        response = make_response(article_view(shared_article(token), True, token))
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/editorial-share/<token>/cover")
    def vault_shared_image(token):
        row = shared_article(token)
        with engine.connect() as c:
            data = c.execute(text("SELECT data FROM vault_writeup_images WHERE id=:id AND article_id=:article"),
                {"id":row["cover_id"], "article":row["id"]}).scalar()
        if data is None: abort(404)
        response = send_file(BytesIO(bytes(data)), mimetype="image/jpeg")
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.get("/admin/write-ups/<article_id>/preview")
    def vault_writeup_preview(article_id):
        guard()
        response = make_response(article_view(read(article_id),True))
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    schema()
    install_editorial_intake(app, engine, studio)
    studio.install(app, token, check)
