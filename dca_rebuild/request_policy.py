"""Public response caching and low-retention traffic aggregation."""
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import re

from flask import Response, request
from sqlalchemy import Column, Date, Integer, String
from dca_rebuild.models import Base


class CrawlerDailyCount(Base):
    __tablename__ = "vault_crawler_daily_counts"
    day = Column(Date, primary_key=True)
    source = Column(String(100), primary_key=True)
    count = Column(Integer, nullable=False, default=0)


# Only well-known exploit paths with no legitimate Vault routes.
PROBE = re.compile(r"^/(?:\.env(?:\.[^/]*)?|\.git(?:/.*)?|wp-admin(?:/.*)?|wp-login\.php|xmlrpc\.php|phpmyadmin(?:/.*)?)$", re.I)


def record_crawler(engine, source, day):
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = pg_insert if engine.dialect.name == "postgresql" else sqlite_insert if engine.dialect.name == "sqlite" else None
    if insert is None:
        raise ValueError("Unsupported analytics database")
    table = CrawlerDailyCount.__table__
    statement = insert(table).values(day=day, source=source[:100], count=1)
    statement = statement.on_conflict_do_update(
        index_elements=["day", "source"], set_={"count": table.c.count + 1}
    )
    with engine.begin() as connection:
        connection.execute(statement)


def install_request_policy(app):
    root = Path(app.static_folder).resolve()

    @lru_cache(maxsize=2048)
    def revision(filename):
        path = (root / filename).resolve()
        if root not in path.parents or not path.is_file():
            return None
        return sha256(path.read_bytes()).hexdigest()[:16]

    @app.url_defaults
    def version_static(endpoint, values):
        if endpoint == "static" and "filename" in values:
            rev = revision(values["filename"])
            if rev:
                values["rev"] = rev

    @app.before_request
    def reject_obvious_probe():
        if request.method in ("GET", "HEAD") and PROBE.fullmatch(request.path):
            return Response("", status=404, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})

    @app.after_request
    def cache_public_assets(response):
        if request.method not in ("GET", "HEAD") or response.status_code not in (200, 304):
            return response
        if request.path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            response.headers["Cache-Control"] = "public, max-age=86400"
        elif request.endpoint == "static":
            filename = (request.view_args or {}).get("filename", "")
            ext = Path(filename).suffix.lower()
            if filename.startswith("social/"):
                response.headers["Cache-Control"] = "public, max-age=604800"
            elif ext in (".css", ".js", ".ico", ".png", ".svg", ".webp") and request.args.get("rev") == revision(filename) and revision(filename):
                response.headers["Cache-Control"] = "public, max-age=2592000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
        elif request.path.startswith(("/admin", "/account", "/privacy", "/editorial-share", "/analytics", "/awards/dancers-choice")):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.get("/apple-touch-icon.png")
    @app.get("/apple-touch-icon-precomposed.png")
    def vault_touch_icon():
        from flask import send_from_directory
        return send_from_directory(app.static_folder, "apple-touch-icon.png", mimetype="image/png")
