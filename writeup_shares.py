"""Revocable, article-scoped access to private write-up previews."""
import hashlib
import secrets
import time
from uuid import uuid4
from io import BytesIO

from flask import abort, flash, redirect, render_template, request, send_file, url_for
import bleach
from markupsafe import Markup
from sqlalchemy import text

ROLES = ("viewer", "admin", "editor", "writer")
LIFETIME = 7 * 24 * 60 * 60


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def register_writeup_shares(app, engine, guard, token, check, read, clean_body):
    def schema():
        with engine.begin() as conn:
            conn.execute(text("""CREATE TABLE IF NOT EXISTS vault_writeup_shares (
                id VARCHAR(32) PRIMARY KEY, article_id VARCHAR(32) NOT NULL,
                token_hash VARCHAR(64) UNIQUE NOT NULL, role VARCHAR(12) NOT NULL,
                expires_at BIGINT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0
            )"""))
            conn.execute(text("CREATE INDEX IF NOT EXISTS vault_writeup_shares_article ON vault_writeup_shares(article_id)"))

    def resolve(secret):
        if len(secret) > 100:
            abort(404)
        schema()
        with engine.connect() as conn:
            share = conn.execute(text("""SELECT * FROM vault_writeup_shares
                WHERE token_hash=:hash AND revoked=0 AND expires_at>:now"""),
                {"hash": digest(secret), "now": int(time.time())}).mappings().first()
        if not share or share["role"] not in ROLES:
            abort(404)
        return share

    def revision(row):
        return digest("\0".join(str(row.get(k) or "") for k in
            ("title", "subtitle", "body", "status", "updated_at")))

    def manage_page(article_id, new_url=None):
        schema()
        row = read(article_id)
        with engine.connect() as conn:
            shares = conn.execute(text("""SELECT id,role,expires_at,revoked FROM vault_writeup_shares
                WHERE article_id=:id ORDER BY expires_at DESC"""), {"id": article_id}).mappings().all()
        return render_template("writeup_shares.html", article=row, shares=shares,
                               csrf=token(), new_url=new_url, now=int(time.time()))

    @app.route("/admin/write-ups/<article_id>/shares", methods=["GET", "POST"])
    def vault_writeup_shares(article_id):
        guard()
        read(article_id)
        schema()
        if request.method == "GET":
            return manage_page(article_id)
        check()
        action = request.form.get("action")
        if action == "create":
            role = request.form.get("role")
            if role not in ROLES:
                abort(400)
            secret = secrets.token_urlsafe(32)
            with engine.begin() as conn:
                conn.execute(text("""INSERT INTO vault_writeup_shares
                    (id,article_id,token_hash,role,expires_at,revoked)
                    VALUES (:id,:article,:hash,:role,:expires,0)"""),
                    {"id": uuid4().hex, "article": article_id, "hash": digest(secret),
                     "role": role, "expires": int(time.time()) + LIFETIME})
            return manage_page(article_id, url_for("vault_shared_writeup", secret=secret, _external=True, _scheme="https"))
        if action == "revoke":
            with engine.begin() as conn:
                conn.execute(text("""UPDATE vault_writeup_shares SET revoked=1
                    WHERE id=:id AND article_id=:article"""),
                    {"id": request.form.get("share_id", ""), "article": article_id})
            return redirect(url_for("vault_writeup_shares", article_id=article_id))
        abort(400)

    @app.get("/write-up-share/<secret>")
    def vault_shared_writeup(secret):
        share = resolve(secret)
        row = read(share["article_id"])
        return render_template("writeup_shared.html", article=row, role=share["role"],
            secret=secret, body=Markup(clean_body(row["body"])))

    @app.route("/write-up-share/<secret>/edit", methods=["GET", "POST"])
    def vault_shared_writeup_edit(secret):
        share = resolve(secret)
        row = read(share["article_id"])
        if share["role"] == "viewer" or row["status"] != "draft":
            abort(403)
        if request.method == "POST":
            check()
            if request.form.get("revision") != revision(row):
                return "This draft changed. Reload it before editing.", 409
            action = request.form.get("action", "save")
            if action not in ("save", "publish") or (action == "publish" and share["role"] != "admin"):
                abort(403)
            title = row["title"]
            subtitle = row["subtitle"]
            if share["role"] in ("admin", "editor"):
                title = request.form.get("title", "").strip()
                subtitle = request.form.get("subtitle", "").strip()
            body = clean_body(request.form.get("body", "").strip())
            if not title or len(title) > 250 or len(body) > 300000 or len(subtitle) > 1000:
                abort(400)
            if action == "publish" and not bleach.clean(body, tags=[], strip=True).strip():
                abort(400)
            with engine.begin() as conn:
                result = conn.execute(text("""UPDATE vault_writeups SET title=:title,
                    subtitle=:subtitle, body=:body, status=:status, updated_at=CURRENT_TIMESTAMP,
                    published_at=CASE WHEN :status='published' THEN CURRENT_TIMESTAMP ELSE published_at END
                    WHERE id=:id AND status='draft' AND title=:old_title AND subtitle=:old_subtitle AND body=:old_body"""),
                    {"title": title, "subtitle": subtitle, "body": body,
                     "status": "published" if action == "publish" else "draft", "id": row["id"],
                     "old_title": row["title"], "old_subtitle": row["subtitle"], "old_body": row["body"]})
                if result.rowcount != 1:
                    return "This draft changed. Reload it before editing.", 409
            return redirect(url_for("vault_shared_writeup", secret=secret))
        return render_template("writeup_shared_edit.html", article=row, role=share["role"],
                               secret=secret, csrf=token(), revision=revision(row))

    @app.get("/write-up-share/<secret>/cover")
    def vault_shared_writeup_cover(secret):
        share = resolve(secret)
        row = read(share["article_id"])
        with engine.connect() as conn:
            image = conn.execute(text("""SELECT data FROM vault_writeup_images
                WHERE id=:id AND article_id=:article"""),
                {"id": row["cover_id"], "article": row["id"]}).first()
        if not image:
            abort(404)
        return send_file(BytesIO(bytes(image.data)), mimetype="image/jpeg", max_age=0)

    @app.after_request
    def private_share_headers(response):
        if request.path.startswith("/write-up-share/") or (
                request.path.startswith("/admin/write-ups/") and
                (request.path.endswith("/shares") or request.path.endswith("/preview"))):
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response
