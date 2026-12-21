"""Editorial workflow metadata, permissions and review tools."""
import hashlib
import json
import secrets
from threading import Lock
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import abort, redirect, render_template, request, session, url_for, make_response
from sqlalchemy import text
from dca_rebuild.email_verification import verified_nominator_hash

NY = ZoneInfo("America/New_York")


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_schedule(value):
    if not value:
        return None
    local = datetime.fromisoformat(value)
    if local.tzinfo is not None:
        raise ValueError("Use New York local time")
    return local.replace(tzinfo=NY).astimezone(timezone.utc).replace(tzinfo=None)


class EditorialStudio:
    def __init__(self, engine, private_hash=None):
        self.engine = engine
        self.private_hash = private_hash
        self._schema_ready = False
        self._schema_lock = Lock()

    def schema(self):
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            self._create_schema()
            self._schema_ready = True

    def _create_schema(self):
        statements = [
            """CREATE TABLE IF NOT EXISTS vault_editorial_meta (
                article_id VARCHAR(32) PRIMARY KEY, owner VARCHAR(64) NOT NULL,
                featured INTEGER NOT NULL DEFAULT 0, scheduled_at TIMESTAMP,
                review_note TEXT NOT NULL DEFAULT '', author_bio TEXT NOT NULL DEFAULT '',
                seo_title TEXT NOT NULL DEFAULT '', seo_description TEXT NOT NULL DEFAULT '')""",
            """CREATE TABLE IF NOT EXISTS vault_editorial_roles (
                identity VARCHAR(64) PRIMARY KEY, role VARCHAR(12) NOT NULL,
                label TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS vault_editorial_revisions (
                id VARCHAR(32) PRIMARY KEY, article_id VARCHAR(32) NOT NULL,
                snapshot TEXT NOT NULL, created_at TIMESTAMP NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS vault_editorial_comments (
                id VARCHAR(32) PRIMARY KEY, article_id VARCHAR(32) NOT NULL,
                author TEXT NOT NULL, comment TEXT NOT NULL, created_at TIMESTAMP NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS vault_editorial_reactions (
                article_id VARCHAR(32) NOT NULL, identity VARCHAR(64) NOT NULL,
                PRIMARY KEY(article_id,identity))""",
            """CREATE TABLE IF NOT EXISTS vault_editorial_public_comments (
                id VARCHAR(32) PRIMARY KEY, article_id VARCHAR(32) NOT NULL,
                identity VARCHAR(64) NOT NULL, author TEXT NOT NULL, comment TEXT NOT NULL,
                approved INTEGER NOT NULL DEFAULT 0, created_at TIMESTAMP NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS vault_editorial_views (
                article_id VARCHAR(32) NOT NULL, day VARCHAR(10) NOT NULL,
                count INTEGER NOT NULL, PRIMARY KEY(article_id,day))""",
        ]
        with self.engine.begin() as c:
            for statement in statements:
                c.execute(text(statement))

    def role(self):
        if session.get("ledger_admin_authenticated"):
            return "owner", "main-editor"
        who = verified_nominator_hash()
        if not who:
            return None, None
        with self.engine.connect() as c:
            role = c.execute(text("SELECT role FROM vault_editorial_roles WHERE identity=:who"), {"who": who}).scalar()
        return role, who

    def require(self, article_id=None, owner_only=False):
        self.schema()
        role, who = self.role()
        if role not in ("owner", "editor", "writer") or (owner_only and role != "owner"):
            abort(403)
        if role == "writer" and article_id:
            with self.engine.connect() as c:
                owner = c.execute(text("SELECT owner FROM vault_editorial_meta WHERE article_id=:id"), {"id": article_id}).scalar()
            if owner != who:
                abort(403)
        return role, who

    def release_due(self):
        self.schema()
        with self.engine.begin() as c:
            due = c.execute(text("""SELECT m.article_id FROM vault_editorial_meta m
                JOIN vault_writeups a ON a.id=m.article_id
                WHERE a.status='scheduled' AND m.scheduled_at <= :now"""), {"now": utc_now()}).scalars().all()
            for article_id in due:
                c.execute(text("""UPDATE vault_writeups SET status='published',
                    published_at=COALESCE(published_at,:now),updated_at=:now
                    WHERE id=:id AND status='scheduled'"""), {"id": article_id, "now": utc_now()})

    def metadata(self, article_id):
        with self.engine.connect() as c:
            row = c.execute(text("SELECT * FROM vault_editorial_meta WHERE article_id=:id"), {"id": article_id}).mappings().first()
        return dict(row) if row else dict(owner="", featured=0, scheduled_at=None, review_note="", author_bio="", seo_title="", seo_description="")

    def snapshot(self, c, row):
        c.execute(text("""INSERT INTO vault_editorial_revisions(id,article_id,snapshot,created_at)
            VALUES(:id,:article,:snapshot,:now)"""), dict(id=secrets.token_hex(16), article=row["id"],
            snapshot=json.dumps(row, default=str), now=utc_now()))

    def record_view(self, article_id):
        # Only count public human page requests, using the site's existing classification.
        from dca_rebuild.traffic_classification import classify_traffic
        if session.get("ledger_admin_authenticated"):
            return
        if classify_traffic(request.headers.get("User-Agent", ""))[0] != "human":
            return
        with self.engine.begin() as c:
            c.execute(text("""INSERT INTO vault_editorial_views(article_id,day,count) VALUES(:id,:day,1)
                ON CONFLICT(article_id,day) DO UPDATE SET count=vault_editorial_views.count+1"""),
                {"id": article_id, "day": datetime.now(NY).date().isoformat()})

    def install(self, app, csrf_token, check_csrf):
        @app.post("/editorial/<article_id>/like")
        def editorial_like(article_id):
            self.schema()
            check_csrf()
            who=verified_nominator_hash()
            if not who:
                abort(403)
            with self.engine.begin() as c:
                exists=c.execute(text("SELECT id FROM vault_writeups WHERE id=:id AND status='published'"), {"id":article_id}).scalar()
                if not exists: abort(404)
                removed=c.execute(text("DELETE FROM vault_editorial_reactions WHERE article_id=:id AND identity=:who"),
                                  {"id":article_id,"who":who}).rowcount
                if not removed:
                    c.execute(text("INSERT INTO vault_editorial_reactions(article_id,identity) VALUES(:id,:who)"),
                              {"id":article_id,"who":who})
            return redirect(url_for("vault_writeup",article_id=article_id), code=303)

        @app.post("/editorial/<article_id>/comment")
        def editorial_public_comment(article_id):
            self.schema()
            check_csrf()
            who=verified_nominator_hash()
            if not who: abort(403)
            author=request.form.get("author","").strip()[:100]
            comment=request.form.get("comment","").strip()[:2000]
            if not author or not comment: abort(400)
            with self.engine.begin() as c:
                exists=c.execute(text("SELECT id FROM vault_writeups WHERE id=:id AND status='published'"), {"id":article_id}).scalar()
                if not exists: abort(404)
                c.execute(text("""INSERT INTO vault_editorial_public_comments
                    (id,article_id,identity,author,comment,created_at) VALUES(:id,:article,:who,:author,:comment,:now)"""),
                    dict(id=secrets.token_hex(16),article=article_id,who=who,author=author,comment=comment,now=utc_now()))
            return redirect(url_for("vault_writeup",article_id=article_id,submitted=1),code=303)

        @app.route("/admin/editorial/comments", methods=["GET","POST"])
        def editorial_comment_moderation():
            self.schema()
            self.require(owner_only=True)
            if request.method=="POST":
                check_csrf()
                action=request.form.get("action")
                if action not in ("approve","remove"): abort(400)
                with self.engine.begin() as c:
                    if action=="approve":
                        c.execute(text("UPDATE vault_editorial_public_comments SET approved=1 WHERE id=:id"),
                                  {"id":request.form.get("id","")})
                    else:
                        c.execute(text("DELETE FROM vault_editorial_public_comments WHERE id=:id"),
                                  {"id":request.form.get("id","")})
                return redirect(url_for("editorial_comment_moderation"))
            with self.engine.connect() as c:
                rows=c.execute(text("""SELECT p.*,a.title FROM vault_editorial_public_comments p
                    JOIN vault_writeups a ON a.id=p.article_id ORDER BY p.created_at DESC LIMIT 200""")).mappings().all()
            return render_template("editorial_comments.html",rows=rows,csrf=csrf_token())

        @app.route("/admin/editorial/roles", methods=["GET", "POST"])
        def editorial_roles():
            self.require(owner_only=True)
            error = ""
            if request.method == "POST":
                check_csrf()
                email = request.form.get("email", "").strip().lower()
                role = request.form.get("role")
                if not self.private_hash:
                    abort(503)
                if role not in ("editor", "writer", "remove") or "@" not in email or len(email) > 254:
                    error = "Enter a valid email and role."
                else:
                    identity = self.private_hash("dca-nomination:" + email)
                    with self.engine.begin() as c:
                        c.execute(text("DELETE FROM vault_editorial_roles WHERE identity=:id"), {"id": identity})
                        if role != "remove":
                            c.execute(text("INSERT INTO vault_editorial_roles(identity,role,label) VALUES(:id,:role,:label)"),
                                      {"id": identity, "role": role, "label": email})
                    return redirect(url_for("editorial_roles"))
            with self.engine.connect() as c:
                roles = c.execute(text("SELECT role,label FROM vault_editorial_roles ORDER BY label")).mappings().all()
            return render_template("editorial_roles.html", roles=roles, csrf=csrf_token(), error=error)

        @app.post("/admin/editorial/<article_id>/review-action")
        def editorial_review_action(article_id):
            role,who=self.require(article_id)
            check_csrf()
            action = request.form.get("action")
            if action not in ("approve", "return"):
                abort(400)
            if role != "owner" and (role != "editor" or action == "approve"):
                abort(403)
            with self.engine.begin() as c:
                row = c.execute(text("SELECT * FROM vault_writeups WHERE id=:id"), {"id": article_id}).mappings().first()
                if not row or row["status"] != "review":
                    abort(404)
                self.snapshot(c, dict(row))
                if action == "approve":
                    c.execute(text("""UPDATE vault_writeups SET status='published',published_at=COALESCE(published_at,:now),
                        updated_at=:now WHERE id=:id"""), {"id": article_id, "now": utc_now()})
                else:
                    c.execute(text("UPDATE vault_writeups SET status='draft',updated_at=:now WHERE id=:id"),
                              {"id": article_id, "now": utc_now()})
                c.execute(text("UPDATE vault_editorial_meta SET review_note=:note WHERE article_id=:id"),
                          {"id": article_id, "note": request.form.get("note", "")[:2000]})
            return redirect(url_for("vault_writeup_edit", article_id=article_id))

        @app.get("/admin/editorial/<article_id>/revisions")
        def editorial_revisions(article_id):
            role,who=self.require(article_id)
            with self.engine.connect() as c:
                rows = c.execute(text("""SELECT id,created_at,snapshot FROM vault_editorial_revisions
                    WHERE article_id=:id ORDER BY created_at DESC"""), {"id": article_id}).mappings().all()
            return render_template("editorial_revisions.html", rows=rows, article_id=article_id, csrf=csrf_token(), role=role)

        @app.post("/admin/editorial/<article_id>/restore")
        def editorial_restore(article_id):
            self.require(article_id, owner_only=True)
            check_csrf()
            revision = request.form.get("revision")
            with self.engine.begin() as c:
                snap = c.execute(text("SELECT snapshot FROM vault_editorial_revisions WHERE id=:rev AND article_id=:id"),
                                 {"rev": revision, "id": article_id}).scalar()
                current = c.execute(text("SELECT * FROM vault_writeups WHERE id=:id"), {"id": article_id}).mappings().first()
                if not snap or not current:
                    abort(404)
                self.snapshot(c, dict(current))
                old = json.loads(snap)
                # Restore text and metadata as a draft. Cover assets remain managed separately.
                fields = ("title","subtitle","event_date","category","author","body","cover_caption","related","sources")
                cover=old.get("cover_id","")
                if cover and not c.execute(text("SELECT 1 FROM vault_writeup_images WHERE id=:cover AND article_id=:id"),
                                           {"cover":cover,"id":article_id}).scalar():
                    cover=current["cover_id"]
                c.execute(text("UPDATE vault_writeups SET " + ",".join(k+"=:"+k for k in fields) +
                               ",cover_id=:cover,status='draft',updated_at=:now WHERE id=:id"),
                          dict({k: old[k] for k in fields}, id=article_id, cover=cover, now=utc_now()))
            return redirect(url_for("vault_writeup_edit", article_id=article_id))

        @app.post("/editorial-share/<token>/comment")
        def editorial_comment(token):
            check_csrf()
            digest = hashlib.sha256(token.encode()).hexdigest()
            with self.engine.begin() as c:
                article_id = c.execute(text("SELECT article_id FROM vault_writeup_shares WHERE token_hash=:hash"),
                                       {"hash": digest}).scalar()
                if not article_id:
                    abort(404)
                author = request.form.get("author", "").strip()[:100]
                comment = request.form.get("comment", "").strip()[:2000]
                if not author or not comment:
                    abort(400)
                c.execute(text("""INSERT INTO vault_editorial_comments(id,article_id,author,comment,created_at)
                    VALUES(:id,:article,:author,:comment,:now)"""),
                          dict(id=secrets.token_hex(16), article=article_id, author=author, comment=comment, now=utc_now()))
            response = make_response(redirect(url_for("vault_writeup_shared", token=token)))
            response.headers["Cache-Control"] = "private, no-store"
            return response
