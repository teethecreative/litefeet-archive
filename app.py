from difflib import SequenceMatcher
import json
import os
import re
import requests
import secrets
from email.message import EmailMessage
from html import unescape
from urllib.parse import urlparse, parse_qs, quote
from urllib.request import Request, urlopen
from datetime import datetime, timedelta

from flask import g, abort, Flask, flash, redirect, render_template, request, session, url_for, Response
from sqlalchemy import create_engine, inspect, text
from werkzeug.security import check_password_hash, generate_password_hash
from markupsafe import Markup, escape
import hashlib

app = Flask(__name__)


@app.route("/robots.txt")
def robots_txt():
    return Response(
        "User-agent: *\n"
        "Allow: /\n"
        "Sitemap: https://thelitefeetvault.com/sitemap.xml\n",
        mimetype="text/plain",
    )


@app.route("/sitemap.xml")
def sitemap_xml():
    pages = [
        "",
        "ask",
        "events",
        "people/dancers",
        "people/teams",
        "litefeet-music",
        "battles",
        "awards",
        "verify",
        "about",
        "submit",
        "submit/event",
        "submit/music",
    ]

    urls = []
    for page in pages:
        loc = f"https://thelitefeetvault.com/{page}".rstrip("/")
        urls.append(f"""
    <url>
        <loc>{loc}</loc>
        <changefreq>weekly</changefreq>
        <priority>0.8</priority>
    </url>""")

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{''.join(urls)}
</urlset>
"""

    return Response(xml, mimetype="application/xml")
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-this-secret")


def get_database_url():
    database_url = os.environ.get("DATABASE_URL", "").strip()

    if database_url:
        if database_url.startswith("postgres://"):
            database_url = database_url.replace("postgres://", "postgresql+pg8000://", 1)
        elif database_url.startswith("postgresql://"):
            database_url = database_url.replace("postgresql://", "postgresql+pg8000://", 1)

        return database_url

    return "sqlite:///litefeet_archive.db"


engine = create_engine(get_database_url(), future=True)


@app.before_request
def protect_admin_routes():
    if request.path.startswith("/admin") and request.path not in {"/admin/login"}:
        if not session.get("admin_logged_in"):
            return redirect(url_for("admin_login", next=request.path))


# --- Maintenance mode / Phase 0 rebuild guard ---

MAINTENANCE_ALLOWED_PATHS = {
    "/admin/login",
    "/account/login",
    "/account/forgot-password",
    "/account/reset-password",
    "/login",
    "/maintenance-submit",
    "/static",
    "/favicon.ico",
}


def maintenance_uses_postgres():
    try:
        return engine.dialect.name.startswith("postgres")
    except Exception:
        return os.environ.get("DATABASE_URL", "").lower().startswith("postgres")


def ensure_site_settings_table():
    """Small key/value table for site-wide switches like maintenance mode."""
    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS site_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
        else:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS site_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """))


def get_site_setting(key, default=None):
    ensure_site_settings_table()
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT value FROM site_settings WHERE key = :key LIMIT 1"),
            {"key": key},
        ).mappings().first()
    if not row:
        return default
    return row["value"]


def set_site_setting(key, value):
    ensure_site_settings_table()
    if maintenance_uses_postgres():
        execute_query("""
            INSERT INTO site_settings (key, value, updated_at)
            VALUES (:key, :value, CURRENT_TIMESTAMP)
            ON CONFLICT (key)
            DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
        """, {"key": key, "value": value})
    else:
        execute_query("""
            INSERT OR REPLACE INTO site_settings (key, value, updated_at)
            VALUES (:key, :value, CURRENT_TIMESTAMP)
        """, {"key": key, "value": value})


def maintenance_mode_enabled():
    return get_site_setting("maintenance_mode", "on") == "on"


def current_request_is_admin_bypass():
    return bool(session.get("admin_logged_in") or current_user_is_admin())


def maintenance_path_allowed():
    path = request.path or "/"

    if path.startswith("/static/"):
        return True

    if path.startswith("/admin"):
        return True

    if path in MAINTENANCE_ALLOWED_PATHS:
        return True

    return False


@app.before_request
def maintenance_mode_guard():
    # Render health check bypass.
    # Render probes HEAD / while deciding whether the service is healthy.
    # Maintenance mode should not make Render think the service is down.
    if request.path == "/healthz":
        return None

    if request.method == "HEAD" and request.path == "/":
        return "", 200

    if not maintenance_mode_enabled():
        return None

    if current_request_is_admin_bypass():
        return None

    if maintenance_path_allowed():
        return None

    return render_template("maintenance.html"), 503


@app.route("/maintenance-submit", methods=["POST"])
def maintenance_submit():
    ensure_verification_tables()

    name = request.form.get("name", "").strip()
    contact = request.form.get("contact", "").strip()
    category = request.form.get("category", "").strip()
    details = request.form.get("details", "").strip()
    links = request.form.get("links", "").strip()
    follow_up = request.form.get("follow_up", "").strip()

    if not details:
        return render_template(
            "maintenance.html",
            maintenance_error="Please add a few details before submitting.",
        ), 400

    title = f"Maintenance submission: {category or 'General'}"
    description_parts = [
        f"Name / Alias: {name or 'Not provided'}",
        f"Email or IG: {contact or 'Not provided'}",
        f"Category: {category or 'General'}",
        "",
        "Details:",
        details,
    ]

    if links:
        description_parts.extend(["", "Links / Proof:", links])

    if follow_up:
        description_parts.extend(["", f"Can contact for follow-up: {follow_up}"])

    description = "\n".join(description_parts)

    # Insert only into columns that exist in the current submissions table.
    # This keeps maintenance submissions safe across older local SQLite schemas
    # and production Postgres schemas without dropping or rewriting data.
    with engine.connect() as conn:
        if maintenance_uses_postgres():
            column_rows = conn.execute(text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = 'submissions'
            """)).fetchall()
            existing_columns = {row[0] for row in column_rows}
        else:
            column_rows = conn.execute(text("PRAGMA table_info(submissions)")).fetchall()
            existing_columns = {row[1] for row in column_rows}

    now_value = datetime.now().isoformat(timespec="seconds")

    candidate_values = {
        "title": title,
        "category": category or "Maintenance",
        "submission_type": category or "Maintenance",
        "description": description,
        "details": description,
        "body": description,
        "notes": description,
        "status": "Pending Review",
        "submitter_name": name,
        "submitter_contact": contact,
        "submitter_email": contact,
        "submitter_role": "Maintenance Page",
        "source": "maintenance_page",
        "source_url": links,
        "anonymous_submission": 0,
        "created_at": now_value,
        "updated_at": now_value,
        "submitted_at": now_value,
    }

    insert_values = {
        column: value
        for column, value in candidate_values.items()
        if column in existing_columns
    }

    if not insert_values:
        return render_template(
            "maintenance.html",
            maintenance_error="The Ledger received this, but the submission table needs admin setup before it can save.",
        ), 500

    columns_sql = ", ".join(insert_values.keys())
    values_sql = ", ".join(f":{column}" for column in insert_values.keys())

    execute_query(
        f"INSERT INTO submissions ({columns_sql}) VALUES ({values_sql})",
        insert_values,
    )

    return render_template("maintenance.html", maintenance_success=True)


@app.route("/admin/maintenance", methods=["GET", "POST"])
def admin_maintenance():
    if not current_user_is_admin() and not session.get("admin_logged_in"):
        return redirect(url_for("admin_login", next=request.path))

    if request.method == "POST":
        mode = request.form.get("maintenance_mode", "off")
        set_site_setting("maintenance_mode", "on" if mode == "on" else "off")
        flash("Maintenance mode updated.", "success")
        return redirect(url_for("admin_maintenance"))

    return render_template(
        "admin_maintenance.html",
        maintenance_mode=maintenance_mode_enabled(),
    )

# --- End maintenance mode / Phase 0 rebuild guard ---


@app.template_filter("from_json")
def from_json_filter(value):
    try:
        return json.loads(value or "[]")
    except json.JSONDecodeError:
        return []



@app.template_filter("detail_value")
def detail_value_filter(details_json, label):
    details = from_json_filter(details_json or "[]")

    for item in details:
        if item.get("label") == label:
            return item.get("value", "")

    return ""


def ensure_person_role_columns():
    dialect = engine.dialect.name

    with engine.begin() as conn:
        if dialect == "postgresql":
            conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN IF NOT EXISTS role_tags TEXT"))
        else:
            existing_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(dancer_profiles)")).fetchall()
            }

            if "role_tags" not in existing_columns:
                conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN role_tags TEXT"))

        conn.execute(
            text(
                """
                UPDATE dancer_profiles
                SET role_tags = 'Dancer'
                WHERE role_tags IS NULL OR TRIM(role_tags) = ''
                """
            )
        )

    ensure_profile_slug_column()




def make_profile_slug(name):
    slug = re.sub(r"[^a-z0-9]+", "", (name or "").lower())

    if not slug:
        slug = "profile"

    return slug


def unique_profile_slug(name, current_profile_id=None):
    base_slug = make_profile_slug(name)
    slug = base_slug
    counter = 2

    while True:
        params = {"slug": slug}

        if current_profile_id:
            params["current_profile_id"] = current_profile_id
            existing = fetch_all(
                """
                SELECT id
                FROM dancer_profiles
                WHERE profile_slug = :slug
                AND id != :current_profile_id
                LIMIT 1
                """,
                params,
            )
        else:
            existing = fetch_all(
                """
                SELECT id
                FROM dancer_profiles
                WHERE profile_slug = :slug
                LIMIT 1
                """,
                params,
            )

        if not existing:
            return slug

        slug = f"{base_slug}{counter}"
        counter += 1


def ensure_profile_slug_column():
    dialect = engine.dialect.name

    with engine.begin() as conn:
        if dialect == "postgresql":
            conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN IF NOT EXISTS profile_slug TEXT"))
        else:
            existing_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(dancer_profiles)")).fetchall()
            }

            if "profile_slug" not in existing_columns:
                conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN profile_slug TEXT"))

    profiles = fetch_all(
        """
        SELECT id, dance_name, profile_slug
        FROM dancer_profiles
        ORDER BY id ASC
        """
    )

    for profile in profiles:
        expected_slug = make_profile_slug(profile["dance_name"])

        if not profile["profile_slug"]:
            expected_slug = unique_profile_slug(profile["dance_name"], profile["id"])

            execute_query(
                """
                UPDATE dancer_profiles
                SET profile_slug = :profile_slug
                WHERE id = :profile_id
                """,
                {
                    "profile_slug": expected_slug,
                    "profile_id": profile["id"],
                },
            )


def profile_url(profile):
    slug = profile.get("profile_slug") if hasattr(profile, "get") else profile["profile_slug"]

    if not slug:
        slug = make_profile_slug(profile.get("dance_name", "") if hasattr(profile, "get") else profile["dance_name"])

    return f"/dancers/{slug}"




def make_public_slug(value):
    slug = re.sub(r"[^A-Za-z0-9]+", "", value or "")
    return slug or "Record"


def normalize_public_slug(value):
    return make_public_slug(value).lower()


def get_detail_value(details_json, label):
    details = from_json_filter(details_json or "[]")

    for item in details:
        if item.get("label") == label:
            return item.get("value", "")

    return ""


def event_organizer_name(event):
    return (
        get_detail_value(event["details_json"], "Organizer")
        or get_detail_value(event["details_json"], "Event Host")
        or get_detail_value(event["details_json"], "Organization Name")
        or "Organizer"
    )


def event_public_url(event):
    organizer_slug = make_public_slug(event_organizer_name(event))
    event_slug = make_public_slug(event["title"])
    return f"/{organizer_slug}/{event_slug}"


@app.template_filter("event_public_url")
def event_public_url_filter(event):
    return event_public_url(event)


@app.template_filter("public_slug")
def public_slug_filter(value):
    return make_public_slug(value)


@app.template_filter("profile_url")
def profile_url_filter(profile):
    return profile_url(profile)


def role_tags_to_list(role_tags):
    return [
        role.strip()
        for role in (role_tags or "").split(",")
        if role.strip()
    ]


@app.template_filter("role_list")
def role_list_filter(role_tags):
    return role_tags_to_list(role_tags)


@app.template_filter("people_links")
def people_links_filter(value):
    text_value = str(value or "").strip()

    if not text_value:
        return ""

    ensure_person_role_columns()

    profiles = fetch_all(
        """
        SELECT id, dance_name
        FROM dancer_profiles
        WHERE dance_name IS NOT NULL
        AND TRIM(dance_name) != ''
        AND status IN (
            'Approved',
            'Verified',
            'Community Supported',
            'Needs Verification',
            'Ghost Profile'
        )
        ORDER BY LENGTH(dance_name) DESC
        """
    )

    rendered = str(escape(text_value))

    for profile in profiles:
        name = profile["dance_name"]

        if not name:
            continue

        escaped_name = str(escape(name))
        href = profile_url(profile)
        replacement = f'<a class="person-link" href="{href}">{escaped_name}</a>'

        rendered = re.sub(
            rf"(?<![\w@]){re.escape(escaped_name)}(?![\w@])",
            replacement,
            rendered,
            flags=re.IGNORECASE,
        )

    return Markup(rendered)


def ensure_portal_tables():
    dialect = engine.dialect.name

    if dialect == "postgresql":
        request_id = "id SERIAL PRIMARY KEY"
    else:
        request_id = "id INTEGER PRIMARY KEY AUTOINCREMENT"

    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS role_requests (
                    {request_id},
                    user_id INTEGER NOT NULL,
                    requested_role TEXT NOT NULL,
                    reason TEXT,
                    status TEXT DEFAULT 'Pending Review',
                    created_at TEXT NOT NULL
                )
                """
            )
        )

        if dialect == "postgresql":
            conn.execute(text("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS contributor_user_id INTEGER"))
            conn.execute(text("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS anonymous_submission INTEGER DEFAULT 0"))
        else:
            existing_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(submissions)")).fetchall()
            }

            if "contributor_user_id" not in existing_columns:
                conn.execute(text("ALTER TABLE submissions ADD COLUMN contributor_user_id INTEGER"))

            if "anonymous_submission" not in existing_columns:
                conn.execute(text("ALTER TABLE submissions ADD COLUMN anonymous_submission INTEGER DEFAULT 0"))


@app.context_processor
def inject_logged_in_user():
    return {"logged_in_user": current_user()}


def get_contribution_points(user_id):
    submission_count = fetch_all(
        """
        SELECT COUNT(*) AS total
        FROM submissions
        WHERE contributor_user_id = :user_id
        """,
        {"user_id": user_id},
    )[0]["total"]

    profile_count = fetch_all(
        """
        SELECT COUNT(*) AS total
        FROM dancer_profiles
        WHERE user_id = :user_id
        """,
        {"user_id": user_id},
    )[0]["total"]

    return {
        "submission_count": submission_count,
        "profile_count": profile_count,
        "points": (submission_count * 5) + (profile_count * 10),
    }


def create_role_request(user_id, requested_role, reason):
    existing = fetch_all(
        """
        SELECT id
        FROM role_requests
        WHERE user_id = :user_id
        AND requested_role = :requested_role
        AND status = 'Pending Review'
        LIMIT 1
        """,
        {
            "user_id": user_id,
            "requested_role": requested_role,
        },
    )

    if existing:
        return

    execute_query(
        """
        INSERT INTO role_requests (
            user_id,
            requested_role,
            reason,
            status,
            created_at
        )
        VALUES (
            :user_id,
            :requested_role,
            :reason,
            :status,
            :created_at
        )
        """,
        {
            "user_id": user_id,
            "requested_role": requested_role,
            "reason": reason,
            "status": "Pending Review",
            "created_at": datetime.now().isoformat(timespec="seconds"),
        },
    )


@app.route("/contributor")
def contributor_portal():
    user = current_user()

    if not user:
        return render_template(
            "portal_gate.html",
            portal_title="Contributor Portal",
            portal_body="Log in or create an account to track your submissions, contribution points, role requests, and Ledger activity.",
        )

    contribution_summary = get_contribution_points(user["id"])

    requests = fetch_all(
        """
        SELECT *
        FROM role_requests
        WHERE user_id = :user_id
        ORDER BY created_at DESC
        """,
        {"user_id": user["id"]},
    )

    contributions = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE contributor_user_id = :user_id
        ORDER BY created_at DESC
        """,
        {"user_id": user["id"]},
    )

    return render_template(
        "contributor_portal.html",
        user=user,
        contribution_summary=contribution_summary,
        requests=requests,
        contributions=contributions,
    )


@app.route("/contributor/request-role", methods=["POST"])
def contributor_request_role():
    user = current_user()

    if not user:
        return redirect(url_for("account_login"))

    requested_role = request.form.get("requested_role", "").strip()
    reason = request.form.get("reason", "").strip()

    allowed_roles = {"affiliate_host", "admin"}

    if requested_role in allowed_roles:
        create_role_request(user["id"], requested_role, reason)

    return redirect(url_for("contributor_portal"))


@app.route("/event-affiliates")
def event_affiliates_portal():
    user = current_user()

    if not user:
        return render_template(
            "portal_gate.html",
            portal_title="Event Affiliates",
            portal_body="Log in or create an account to request Event Affiliate access. Approved affiliates will be able to submit and manage their own events.",
        )

    if user["role"] not in {"affiliate_host", "admin"}:
        requests = fetch_all(
            """
            SELECT *
            FROM role_requests
            WHERE user_id = :user_id
            AND requested_role = 'affiliate_host'
            ORDER BY created_at DESC
            """,
            {"user_id": user["id"]},
        )

        return render_template(
            "event_affiliate_request.html",
            user=user,
            requests=requests,
        )

    events = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE submission_type = 'event'
        AND contributor_user_id = :user_id
        ORDER BY created_at DESC
        """,
        {"user_id": user["id"]},
    )

    return render_template(
        "event_affiliate_portal.html",
        user=user,
        events=events,
    )


@app.route("/admin/role-requests")
def admin_role_requests():
    requests = fetch_all(
        """
        SELECT role_requests.*, archive_users.display_name, archive_users.email, archive_users.role
        FROM role_requests
        JOIN archive_users ON role_requests.user_id = archive_users.id
        ORDER BY role_requests.created_at DESC
        """
    )

    return render_template("admin_role_requests.html", requests=requests)


@app.route("/admin/role-requests/<int:request_id>/status", methods=["POST"])
def update_role_request_status(request_id):
    new_status = normalize_people_profile_status(request.form.get("status", "").strip())

    allowed_statuses = {"Pending Review", "Approved", "Rejected"}

    if new_status not in allowed_statuses:
        return redirect(url_for("admin_role_requests"))

    role_requests = fetch_all(
        """
        SELECT *
        FROM role_requests
        WHERE id = :request_id
        LIMIT 1
        """,
        {"request_id": request_id},
    )

    if not role_requests:
        return redirect(url_for("admin_role_requests"))

    role_request = role_requests[0]

    execute_query(
        """
        UPDATE role_requests
        SET status = :status
        WHERE id = :request_id
        """,
        {
            "status": new_status,
            "request_id": request_id,
        },
    )

    if new_status == "Approved":
        execute_query(
            """
            UPDATE archive_users
            SET role = :role
            WHERE id = :user_id
            """,
            {
                "role": role_request["requested_role"],
                "user_id": role_request["user_id"],
            },
        )

    return redirect(url_for("admin_role_requests"))


def init_db():
    dialect = engine.dialect.name

    if dialect == "postgresql":
        submission_id = "id SERIAL PRIMARY KEY"
        vote_id = "id SERIAL PRIMARY KEY"
    else:
        submission_id = "id INTEGER PRIMARY KEY AUTOINCREMENT"
        vote_id = "id INTEGER PRIMARY KEY AUTOINCREMENT"

    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS submissions (
                    {submission_id},
                    submission_type TEXT,
                    title TEXT,
                    related_to TEXT,
                    source_url TEXT,
                    submitter_name TEXT,
                    submitter_role TEXT,
                    contact TEXT,
                    needs_verification INTEGER DEFAULT 1,
                    review_status TEXT DEFAULT 'Pending Review',
                    details_json TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
        )

        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS verification_votes (
                    {vote_id},
                    submission_id INTEGER NOT NULL,
                    vote_type TEXT NOT NULL,
                    voter_name TEXT,
                    voter_role TEXT,
                    contact TEXT,
                    source_url TEXT,
                    note TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
        )

        if dialect == "postgresql":
            conn.execute(text("ALTER TABLE verification_votes ADD COLUMN IF NOT EXISTS contact TEXT"))
            conn.execute(text("ALTER TABLE verification_votes ADD COLUMN IF NOT EXISTS source_url TEXT"))
        else:
            existing_vote_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(verification_votes)")).fetchall()
            }

            if "contact" not in existing_vote_columns:
                conn.execute(text("ALTER TABLE verification_votes ADD COLUMN contact TEXT"))

            if "source_url" not in existing_vote_columns:
                conn.execute(text("ALTER TABLE verification_votes ADD COLUMN source_url TEXT"))



        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS archive_users (
                    {vote_id},
                    display_name TEXT,
                    email TEXT UNIQUE,
                    password_hash TEXT,
                    role TEXT DEFAULT 'contributor',
                    organization_name TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
        )




def database_is_postgres():
    try:
        return engine.url.get_backend_name().startswith("postgres")
    except Exception:
        return False


def ledger_primary_key_sql():
    if database_is_postgres():
        return "id SERIAL PRIMARY KEY"
    return "id INTEGER PRIMARY KEY AUTOINCREMENT"


def fetch_all(query, params=None):
    with engine.connect() as conn:
        result = conn.execute(text(query), params or {})
        return result.mappings().all()


def execute_query(query, params=None):
    with engine.begin() as conn:
        conn.execute(text(query), params or {})



def ensure_account_review_columns():
    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("archive_users")}

    if "account_status" not in columns:
        execute_query(
            "ALTER TABLE archive_users ADD COLUMN account_status TEXT NOT NULL DEFAULT 'pending'"
        )

    if "account_status_note" not in columns:
        execute_query(
            "ALTER TABLE archive_users ADD COLUMN account_status_note TEXT"
        )

    # Admin accounts should not get trapped in the pending queue.
    execute_query(
        """
        UPDATE archive_users
        SET account_status = 'approved'
        WHERE role = 'admin'
        AND account_status = 'pending'
        """
    )



def normalize_match_name(value):
    value = (value or "").lower().strip()
    keep = []
    for char in value:
        if char.isalnum() or char.isspace():
            keep.append(char)
    return " ".join("".join(keep).split())


def name_similarity(a, b):
    a = normalize_match_name(a)
    b = normalize_match_name(b)

    if not a or not b:
        return 0

    if a == b:
        return 100

    if a in b or b in a:
        return 92

    return int(SequenceMatcher(None, a, b).ratio() * 100)


def ensure_profile_link_tables():
    id_column = ledger_primary_key_sql()

    execute_query(
        f"""
        CREATE TABLE IF NOT EXISTS profile_account_links (
            {id_column},
            user_id INTEGER NOT NULL,
            profile_type TEXT NOT NULL DEFAULT 'dancer',
            profile_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            requested_at TEXT NOT NULL,
            reviewed_at TEXT,
            admin_note TEXT
        )
        """
    )

    execute_query(
        f"""
        CREATE TABLE IF NOT EXISTS profile_visibility_requests (
            {id_column},
            user_id INTEGER NOT NULL,
            profile_type TEXT NOT NULL DEFAULT 'dancer',
            profile_id INTEGER NOT NULL,
            field_name TEXT NOT NULL,
            requested_action TEXT NOT NULL DEFAULT 'hide_from_public_profile',
            reason TEXT,
            public_profile_status TEXT NOT NULL DEFAULT 'pending',
            ledger_record_status TEXT NOT NULL DEFAULT 'retained',
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            admin_note TEXT
        )
        """
    )

def find_similar_dancer_profiles_for_user(user, limit=8):
    ensure_profile_link_tables()

    display_name = user["display_name"] if user and "display_name" in user else ""
    email = user["email"] if user and "email" in user else ""

    search_terms = [
        display_name,
        email.split("@")[0] if email else "",
    ]

    profiles = fetch_all(
        """
        SELECT id, dance_name, real_name, team_affiliation, profile_slug
        FROM dancer_profiles
        ORDER BY dance_name ASC
        """
    )

    matches = []

    for profile in profiles:
        profile_names = [
            profile["dance_name"] or "",
            profile["real_name"] or "",
        ]

        best_score = 0

        for term in search_terms:
            for profile_name in profile_names:
                best_score = max(best_score, name_similarity(term, profile_name))

        if best_score >= 55:
            matches.append(
                {
                    "profile": profile,
                    "score": best_score,
                }
            )

    matches.sort(key=lambda item: item["score"], reverse=True)
    return matches[:limit]




def ensure_profile_match_dismissals_table():
    id_column = ledger_primary_key_sql() if "ledger_primary_key_sql" in globals() else "id INTEGER PRIMARY KEY AUTOINCREMENT"

    execute_query(
        f"""
        CREATE TABLE IF NOT EXISTS profile_match_dismissals (
            {id_column},
            user_id INTEGER NOT NULL,
            profile_type TEXT NOT NULL DEFAULT 'dancer',
            profile_id INTEGER NOT NULL,
            dismissed_at TEXT NOT NULL,
            dismissed_by TEXT,
            admin_note TEXT
        )
        """
    )


def get_dismissed_profile_ids_for_user(user_id, profile_type="dancer"):
    ensure_profile_match_dismissals_table()

    rows = fetch_all(
        """
        SELECT profile_id
        FROM profile_match_dismissals
        WHERE user_id = :user_id
        AND profile_type = :profile_type
        """,
        {
            "user_id": user_id,
            "profile_type": profile_type,
        },
    )

    return {row["profile_id"] for row in rows}


def get_existing_profile_link_ids_for_user(user_id, profile_type="dancer"):
    ensure_profile_link_tables()

    rows = fetch_all(
        """
        SELECT profile_id
        FROM profile_account_links
        WHERE user_id = :user_id
        AND profile_type = :profile_type
        """,
        {
            "user_id": user_id,
            "profile_type": profile_type,
        },
    )

    return {row["profile_id"] for row in rows}


def filter_available_profile_suggestions(user_id, suggested_profiles, profile_type="dancer"):
    dismissed_ids = get_dismissed_profile_ids_for_user(user_id, profile_type)
    existing_link_ids = get_existing_profile_link_ids_for_user(user_id, profile_type)

    filtered = []

    for item in suggested_profiles:
        profile = item.get("profile") if isinstance(item, dict) else None
        if not profile:
            continue

        profile_id = profile["id"]

        if profile_id in dismissed_ids:
            continue

        if profile_id in existing_link_ids:
            continue

        filtered.append(item)

    return filtered


def current_user_required():
    user = get_current_user()
    if not user:
        return None
    return user


def check_admin_login(username, password):
    expected_username = os.environ.get("ADMIN_USERNAME", "").strip()
    expected_password = os.environ.get("ADMIN_PASSWORD", "").strip()

    if not expected_username or not expected_password:
        return False

    return username == expected_username and password == expected_password



def current_user():
    user_id = session.get("user_id")

    if not user_id:
        return None

    users = fetch_all(
        "SELECT * FROM archive_users WHERE id = :user_id LIMIT 1",
        {"user_id": user_id},
    )

    return users[0] if users else None


def current_user_is_affiliate_host():
    user = current_user()
    return bool(user and user["role"] in {"affiliate_host", "admin"})


def current_user_is_admin():
    user = current_user()
    return bool(user and user["role"] == "admin")

def get_submission_title(form_data):
    return (
        form_data.get("event_title")
        or form_data.get("source_title")
        or form_data.get("battle_event")
        or form_data.get("dancer_name")
        or form_data.get("award_category")
        or form_data.get("correction_target")
        or form_data.get("claim_text")
        or form_data.get("move_name")
        or form_data.get("host_name")
        or form_data.get("other_details")
        or ""
    ).strip()


def get_clean_details(form_data):
    labels = {
        "event_title": "Event Name",
        "event_org": "Organization Name",
        "event_name": "Event Name",
        "event_date": "Event Date",
        "event_time": "Event Time",
        "event_location": "Event Location",
        "event_host": "Event Host",
        "event_battle_type": "Battle Type",
        "event_battle_list": "Battle List",
        "event_judges": "Judges",
        "event_details": "Event Details",
        "battle_event": "Battle Event",
        "battle_date": "Battle Date",
        "dancer_one": "Dancer 1",
        "dancer_two": "Dancer 2",
        "winner": "Winner",
        "battle_context": "Battle Context",
        "dancer_name": "Dancer Name / Alias",
        "crew": "Crew / Affiliation",
        "location": "Location / Scene",
        "known_for": "Known For",
        "award_year": "Award Year",
        "award_category": "Award Category",
        "award_winner": "Award Winner",
        "award_context": "Award Context",
        "source_title": "Source Title",
        "source_context": "Source Context",
        "source_platform": "Source Platform",
        "correction_target": "Correction Target",
        "current_info": "Current Info",
        "corrected_info": "Corrected Info",
        "claim_text": "Claim Text",
        "claim_confidence": "Claim Confidence",
        "move_name": "Move / Style Name",
        "move_origin": "Move Origin / Context",
        "move_example": "Move Example Link",
        "host_name": "Host / Organization Name",
        "host_social": "Host Social / Website",
        "host_request": "Host Request",
        "other_details": "Other Details",
    }

    clean_details = []

    for key, label in labels.items():
        value = form_data.get(key, "").strip()
        if value:
            clean_details.append({"label": label, "value": value})

    return clean_details


def validate_submission(form_data):
    errors = []
    submission_type = form_data.get("submission_type", "").strip()
    title = get_submission_title(form_data)

    if not submission_type:
        errors.append("Choose what kind of ledger info you are sharing.")

    if len(title) < 2:
        errors.append("Add at least one clear detail for this submission.")

    return errors


def get_vote_counts_for_submissions(submissions):
    vote_rows = fetch_all(
        """
        SELECT submission_id, vote_type, COUNT(*) AS total
        FROM verification_votes
        GROUP BY submission_id, vote_type
        """
    )

    vote_counts = {}

    for submission in submissions:
        vote_counts[submission["id"]] = {
            "true": 0,
            "false": 0,
            "debatable": 0,
        }

    for row in vote_rows:
        submission_id = row["submission_id"]
        vote_type = row["vote_type"]

        if submission_id in vote_counts:
            vote_counts[submission_id][vote_type] = row["total"]

    return vote_counts


def seed_litefeet_research_records():
    try:
        from litefeet_seed_data import LITEFEET_RESEARCH_RECORDS
    except ImportError:
        return

    execute_query(
        "DELETE FROM submissions WHERE title = :title",
        {"title": "Shoe Tricks / Hat Tricks"},
    )

    for record in LITEFEET_RESEARCH_RECORDS:
        existing = fetch_all(
            "SELECT id FROM submissions WHERE title = :title LIMIT 1",
            {"title": record["title"]},
        )

        if existing:
            continue

        execute_query(
            """
            INSERT INTO submissions (
                submission_type,
                title,
                related_to,
                source_url,
                submitter_name,
                submitter_role,
                contact,
                needs_verification,
                review_status,
                details_json,
                created_at
            )
            VALUES (
                :submission_type,
                :title,
                :related_to,
                :source_url,
                :submitter_name,
                :submitter_role,
                :contact,
                :needs_verification,
                :review_status,
                :details_json,
                :created_at
            )
            """,
            {
                "submission_type": record["submission_type"],
                "title": record["title"],
                "related_to": record.get("related_to", ""),
                "source_url": record.get("source_url", ""),
                "submitter_name": "LiteFeet Ledger",
                "submitter_role": "Ledger Research Seed",
                "contact": "",
                "needs_verification": 1,
                "review_status": record["review_status"],
                "details_json": json.dumps(
                    [
                        {"label": label, "value": value}
                        for label, value in record.get("details", [])
                        if value
                    ],
                    ensure_ascii=False,
                ),
                "created_at": datetime.now().isoformat(timespec="seconds"),
            },
        )




def get_detail_value(record_or_details_json, label):
    if isinstance(record_or_details_json, str):
        details = from_json_filter(record_or_details_json or "[]")
    elif hasattr(record_or_details_json, "get"):
        details = from_json_filter(record_or_details_json.get("details_json", "[]"))
    else:
        details = []

    for item in details:
        if item.get("label") == label:
            return item.get("value", "")

    return ""


def event_sort_date(record):
    date_value = get_detail_value(record, "Event Date")

    try:
        return datetime.fromisoformat(date_value).date()
    except ValueError:
        return None


def split_event_records(records):
    today = datetime.now().date()
    two_weeks_from_now = today.replace() + __import__("datetime").timedelta(days=14)

    upcoming_soon = []
    upcoming_later = []
    past_events = []
    undated_events = []

    for record in records:
        event_date = event_sort_date(record)

        if not event_date:
            undated_events.append(record)
        elif today <= event_date <= two_weeks_from_now:
            upcoming_soon.append(record)
        elif event_date > two_weeks_from_now:
            upcoming_later.append(record)
        else:
            past_events.append(record)

    upcoming_soon.sort(key=lambda record: event_sort_date(record) or today)
    upcoming_later.sort(key=lambda record: event_sort_date(record) or today)
    past_events.sort(key=lambda record: event_sort_date(record) or today, reverse=True)

    return upcoming_soon, upcoming_later, past_events, undated_events


def ensure_dancer_tables():
    dialect = engine.dialect.name

    if dialect == "postgresql":
        profile_id = "id SERIAL PRIMARY KEY"
        suggestion_id = "id SERIAL PRIMARY KEY"
        flower_id = "id SERIAL PRIMARY KEY"
    else:
        profile_id = "id INTEGER PRIMARY KEY AUTOINCREMENT"
        suggestion_id = "id INTEGER PRIMARY KEY AUTOINCREMENT"
        flower_id = "id INTEGER PRIMARY KEY AUTOINCREMENT"

    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS dancer_profiles (
                    {profile_id},
                    user_id INTEGER,
                    dance_name TEXT NOT NULL,
                    real_name TEXT,
                    team_affiliation TEXT,
                    borough_scene TEXT,
                    bio TEXT,
                    source_url TEXT,
                    status TEXT DEFAULT 'Pending Review',
                    created_at TEXT NOT NULL
                )
                """
            )
        )

        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS dancer_suggestions (
                    {suggestion_id},
                    dancer_profile_id INTEGER NOT NULL,
                    suggestion_text TEXT NOT NULL,
                    source_url TEXT,
                    submitter_name TEXT,
                    submitter_role TEXT,
                    contact TEXT,
                    status TEXT DEFAULT 'Pending Review',
                    created_at TEXT NOT NULL
                )
                """
            )
        )

        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS dancer_flowers (
                    {flower_id},
                    dancer_profile_id INTEGER NOT NULL,
                    flower_text TEXT NOT NULL,
                    submitter_name TEXT,
                    submitter_role TEXT,
                    contact TEXT,
                    status TEXT DEFAULT 'Pending Review',
                    created_at TEXT NOT NULL
                )
                """
            )
        )




# --- Admin analytics and controversy helpers ---
def ensure_admin_analytics_tables():
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS site_visits (
                    id SERIAL PRIMARY KEY,
                    path TEXT,
                    method TEXT,
                    user_id INTEGER,
                    is_admin INTEGER DEFAULT 0,
                    referrer TEXT,
                    user_agent TEXT,
                    ip_hash TEXT,
                    visitor_id TEXT,
                    created_at TEXT
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS admin_activity_dismissals (
                    id SERIAL PRIMARY KEY,
                    activity_key TEXT UNIQUE,
                    dismissed_at TEXT
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS music_play_events (
                    id SERIAL PRIMARY KEY,
                    media_item_id INTEGER,
                    user_id INTEGER,
                    is_admin INTEGER DEFAULT 0,
                    created_at TEXT
                )
            """))
        else:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS site_visits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT,
                    method TEXT,
                    user_id INTEGER,
                    is_admin INTEGER DEFAULT 0,
                    referrer TEXT,
                    user_agent TEXT,
                    ip_hash TEXT,
                    visitor_id TEXT,
                    created_at TEXT
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS admin_activity_dismissals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    activity_key TEXT UNIQUE,
                    dismissed_at TEXT
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS music_play_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_item_id INTEGER,
                    user_id INTEGER,
                    is_admin INTEGER DEFAULT 0,
                    created_at TEXT
                )
            """))


    # Existing production tables need the new column too. Never drop historical rows.
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE site_visits ADD COLUMN IF NOT EXISTS visitor_id TEXT"))
        else:
            columns = {row[1] for row in conn.execute(text("PRAGMA table_info(site_visits)"))}
            if "visitor_id" not in columns:
                conn.execute(text("ALTER TABLE site_visits ADD COLUMN visitor_id TEXT"))


def lf_analytics_visitor_id():
    """Random first-party browser identifier, not an IP/device fingerprint."""
    value = request.cookies.get("lf_visitor_id", "")
    if len(value) == 32 and all(c in "0123456789abcdef" for c in value):
        return value
    value = getattr(g, "lf_analytics_new_visitor_id", None)
    if not value:
        value = secrets.token_hex(16)
        g.lf_analytics_new_visitor_id = value
    return value


@app.after_request
def lf_analytics_set_visitor_cookie(response):
    value = getattr(g, "lf_analytics_new_visitor_id", None)
    if value:
        response.set_cookie(
            "lf_visitor_id", value, max_age=60 * 60 * 24 * 365,
            secure=request.is_secure, httponly=True, samesite="Lax", path="/"
        )
    return response


def anonymous_ip_hash():
    raw_ip = (
        request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        or request.headers.get("X-Real-IP", "").strip()
        or request.remote_addr
        or ""
    )
    if not raw_ip:
        return ""
    return hashlib.sha256(raw_ip.encode("utf-8")).hexdigest()[:24]


def dismissed_activity_keys():
    ensure_admin_analytics_tables()
    rows = fetch_all("SELECT activity_key FROM admin_activity_dismissals", {})
    return {row["activity_key"] for row in rows}


def activity_is_visible(activity_key, dismissed_keys):
    return activity_key not in dismissed_keys


def build_admin_activity_feed(limit=30):
    dismissed = dismissed_activity_keys()
    activity = []

    def add_item(activity_key, activity_type, title, description="", target_url="", created_at=""):
        if activity_is_visible(activity_key, dismissed):
            activity.append({
                "activity_key": activity_key,
                "activity_type": activity_type,
                "title": title,
                "description": description,
                "target_url": target_url,
                "created_at": created_at or "",
            })

    accounts = fetch_all("""
        SELECT id, display_name, email, role, created_at
        FROM archive_users
        ORDER BY created_at DESC
        LIMIT 20
    """, {})

    for account in accounts:
        add_item(
            f"account:{account['id']}",
            "New Account",
            account["display_name"] or account["email"] or "New account",
            f"{account['email'] or ''} · role: {account['role'] or 'member'}",
            "/admin/users",
            account["created_at"],
        )

    submissions = fetch_all("""
        SELECT id, submission_type, title, related_to, review_status, created_at
        FROM submissions
        ORDER BY created_at DESC
        LIMIT 30
    """, {})

    for submission in submissions:
        add_item(
            f"submission:{submission['id']}",
            "New Ledger Record",
            submission["title"] or "Untitled ledger record",
            f"{submission['submission_type'] or 'record'} · {submission['review_status'] or 'No status'} · {submission['related_to'] or ''}",
            f"/admin/submissions/{submission['id']}/edit",
            submission["created_at"],
        )

    role_requests = fetch_all("""
        SELECT role_requests.id, role_requests.requested_role, role_requests.status, role_requests.created_at,
               archive_users.display_name, archive_users.email
        FROM role_requests
        JOIN archive_users ON role_requests.user_id = archive_users.id
        ORDER BY role_requests.created_at DESC
        LIMIT 20
    """, {})

    for role_request in role_requests:
        add_item(
            f"role_request:{role_request['id']}",
            "Role Request",
            role_request["display_name"] or role_request["email"] or "Role request",
            f"Requested: {role_request['requested_role']} · Status: {role_request['status']}",
            "/admin/role-requests",
            role_request["created_at"],
        )

    try:
        music_rows = fetch_all("""
            SELECT id, title, artist_or_creator, media_type, created_at
            FROM media_items
            ORDER BY created_at DESC
            LIMIT 20
        """, {})

        for item in music_rows:
            add_item(
                f"music:{item['id']}",
                "Music Added",
                item["title"] or "Untitled music item",
                f"{item['artist_or_creator'] or 'Unknown'} · {item['media_type'] or 'music'}",
                f"/litefeet-music/release/{item['id']}",
                item["created_at"],
            )
    except Exception:
        pass

    activity.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return activity[:limit]


def controversy_reason_and_score(record, counts):
    true_count = int(counts.get("true") or 0)
    false_count = int(counts.get("false") or 0)
    debatable_count = int(counts.get("debatable") or 0)
    total_votes = true_count + false_count + debatable_count

    review_status = (record.get("review_status") or "").strip()
    submission_type = (record.get("submission_type") or "").strip()
    needs_verification = int(record.get("needs_verification") or 0)

    reasons = []
    score = 0

    if review_status == "Disputed":
        reasons.append("Disputed")
        score += 100

    if debatable_count > 0:
        reasons.append("Debatable votes")
        score += 60 + (debatable_count * 5)

    if true_count > 0 and false_count > 0:
        spread = abs(true_count - false_count)
        if spread <= 1:
            reasons.append("Close True/False split")
            score += 50 + total_votes

    if needs_verification == 1:
        # Keep explicit review-worthy records, but do not flood the queue with imported
        # dancer/move seed records that have 0 votes and no controversy yet.
        if submission_type not in {"dancer_profile", "move_info"} or total_votes > 0 or review_status in {"Needs Verification", "Disputed"} and submission_type in {"event", "battle_result", "award_info", "historical_claim"}:
            reasons.append("Flagged for verification")
            score += 25

    if review_status == "Needs Verification" and total_votes > 0:
        reasons.append("Community review active")
        score += 15

    if not reasons:
        return "", 0

    return ", ".join(dict.fromkeys(reasons)), score


def build_controversy_queue():
    ensure_verification_tables()

    submissions = fetch_all("""
        SELECT *
        FROM submissions
        WHERE needs_verification = 1
           OR review_status IN ('Needs Verification', 'Disputed')
           OR id IN (
                SELECT DISTINCT submission_id
                FROM verification_votes
           )
        ORDER BY created_at DESC
    """, {})

    counts_map = get_vote_counts_for_submissions(submissions)
    rows = []

    for submission in submissions:
        counts = counts_map.get(submission["id"], {"true": 0, "false": 0, "debatable": 0})
        reason, score = controversy_reason_and_score(submission, counts)

        if not reason:
            continue

        total_votes = int(counts.get("true") or 0) + int(counts.get("false") or 0) + int(counts.get("debatable") or 0)

        # Avoid showing generic imported dancer/move records with no actual controversy.
        if total_votes == 0 and submission["submission_type"] in {"dancer_profile", "move_info"}:
            continue

        item = dict(submission)
        item["true_count"] = int(counts.get("true") or 0)
        item["false_count"] = int(counts.get("false") or 0)
        item["debatable_count"] = int(counts.get("debatable") or 0)
        item["total_votes"] = total_votes
        item["controversy_reason"] = reason
        item["controversy_score"] = score
        rows.append(item)

    rows.sort(key=lambda item: (item["controversy_score"], item["total_votes"], item.get("created_at") or ""), reverse=True)
    return rows


@app.before_request
def track_public_site_visit():
    from dca_rebuild.traffic_classification import classify_traffic
    if request.cookies.get("lfv_shared_browser") == "1" or classify_traffic(request.headers.get("User-Agent"))[0] != "human":
        return
    if request.endpoint == "static":
        return

    if request.method != "GET":
        return

    if request.path.startswith("/static"):
        return

    ensure_admin_analytics_tables()

    user = current_user()
    user_id = user.get("id") if user else None
    is_admin = 1 if session.get("admin_logged_in") or current_user_is_admin() else 0

    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO site_visits (
                    path,
                    method,
                    user_id,
                    is_admin,
                    referrer,
                    user_agent,
                    ip_hash,
                    visitor_id,
                    created_at
                )
                VALUES (
                    :path,
                    :method,
                    :user_id,
                    :is_admin,
                    :referrer,
                    :user_agent,
                    :ip_hash,
                    :visitor_id,
                    :created_at
                )
            """),
            {
                "path": request.path,
                "method": request.method,
                "user_id": user_id,
                "is_admin": is_admin,
                "referrer": request.referrer or "",
                "user_agent": request.headers.get("User-Agent", "")[:500],
                "ip_hash": anonymous_ip_hash(),
                "visitor_id": lf_analytics_visitor_id(),
                "created_at": datetime.now().isoformat(timespec="seconds"),
            },
        )


@app.route("/admin/activity/dismiss", methods=["POST"])
def dismiss_admin_activity():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))

    ensure_admin_analytics_tables()

    activity_key = request.form.get("activity_key", "").strip()
    if activity_key:
        with engine.begin() as conn:
            try:
                conn.execute(
                    text("""
                        INSERT INTO admin_activity_dismissals (
                            activity_key,
                            dismissed_at
                        )
                        VALUES (
                            :activity_key,
                            :dismissed_at
                        )
                    """),
                    {
                        "activity_key": activity_key,
                        "dismissed_at": datetime.now().isoformat(timespec="seconds"),
                    },
                )
            except Exception:
                pass

    return redirect(request.referrer or url_for("admin_home"))



# --- Safe return-to-admin route override ---
@app.before_request
def safe_return_to_admin_override():
    if request.path != "/admin/return-to-admin":
        return

    if not session.get("admin_logged_in") and not current_user_is_admin():
        return redirect(url_for("admin_login"))

    # Clear any public-view/admin-preview flags that may exist.
    for key in [
        "view_site_as_public",
        "viewing_site_as_public",
        "admin_public_view",
        "public_view",
        "force_public_view",
    ]:
        session.pop(key, None)

    return redirect(url_for("admin_home"))


@app.route("/admin")
def admin_home():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))

    ensure_admin_analytics_tables()
    ensure_music_play_count_columns()

    if engine.dialect.name == "postgresql":
        visits_today = fetch_all("""
            SELECT COUNT(*) AS count
            FROM site_visits
            WHERE created_at >= TO_CHAR(CURRENT_DATE, 'YYYY-MM-DD')
        """, {})[0]["count"]

        hourly_visits = fetch_all("""
            SELECT SUBSTRING(created_at, 1, 13) AS bucket, COUNT(*) AS count
            FROM site_visits
            WHERE created_at >= TO_CHAR(CURRENT_DATE, 'YYYY-MM-DD')
            GROUP BY SUBSTRING(created_at, 1, 13)
            ORDER BY bucket DESC
            LIMIT 24
        """, {})

        daily_visits = fetch_all("""
            SELECT SUBSTRING(created_at, 1, 10) AS bucket, COUNT(*) AS count
            FROM site_visits
            GROUP BY SUBSTRING(created_at, 1, 10)
            ORDER BY bucket DESC
            LIMIT 14
        """, {})
    else:
        visits_today = fetch_all("""
            SELECT COUNT(*) AS count
            FROM site_visits
            WHERE created_at >= date('now')
        """, {})[0]["count"]

        hourly_visits = fetch_all("""
            SELECT substr(created_at, 1, 13) AS bucket, COUNT(*) AS count
            FROM site_visits
            WHERE created_at >= date('now')
            GROUP BY substr(created_at, 1, 13)
            ORDER BY bucket DESC
            LIMIT 24
        """, {})

        daily_visits = fetch_all("""
            SELECT substr(created_at, 1, 10) AS bucket, COUNT(*) AS count
            FROM site_visits
            GROUP BY substr(created_at, 1, 10)
            ORDER BY bucket DESC
            LIMIT 14
        """, {})

    top_pages = fetch_all("""
        SELECT path, COUNT(*) AS count
        FROM site_visits
        WHERE is_admin = 0
        GROUP BY path
        ORDER BY count DESC
        LIMIT 10
    """, {})

    new_accounts_today = fetch_all("""
        SELECT COUNT(*) AS count
        FROM archive_users
        WHERE created_at >= :today
    """, {"today": datetime.now().date().isoformat()})[0]["count"]

    total_accounts = fetch_all("SELECT COUNT(*) AS count FROM archive_users", {})[0]["count"]
    pending_role_requests = fetch_all("SELECT COUNT(*) AS count FROM role_requests WHERE status = 'Pending'", {})[0]["count"]
    pending_submissions = fetch_all("SELECT COUNT(*) AS count FROM submissions WHERE review_status = 'Pending Review'", {})[0]["count"]

    try:
        total_music_releases = fetch_all("SELECT COUNT(*) AS count FROM media_items WHERE media_type = 'music_release'", {})[0]["count"]
        total_ledger_plays = fetch_all("SELECT COALESCE(SUM(play_count), 0) AS count FROM media_items", {})[0]["count"]
    except Exception:
        total_music_releases = 0
        total_ledger_plays = 0

    controversy_queue = build_controversy_queue()
    activity_feed = build_admin_activity_feed()

    return render_template(
        "admin_home.html",
        visits_today=visits_today,
        hourly_visits=hourly_visits,
        daily_visits=daily_visits,
        top_pages=top_pages,
        new_accounts_today=new_accounts_today,
        total_accounts=total_accounts,
        pending_role_requests=pending_role_requests,
        pending_submissions=pending_submissions,
        total_music_releases=total_music_releases,
        total_ledger_plays=total_ledger_plays,
        controversy_count=len(controversy_queue),
        controversy_queue=controversy_queue[:8],
        activity_feed=activity_feed,
    )

@app.route("/admin/submissions/new", methods=["GET", "POST"])
def admin_submission_new():
    allowed_statuses = [
        "Pending Review",
        "Needs Verification",
        "Community Supported",
        "Verified",
        "Disputed",
        "Rejected",
    ]

    allowed_types = [
        "event",
        "battle_result",
        "historical_claim",
        "award_info",
        "dancer_profile",
        "move_info",
        "source_link",
        "host_affiliation",
    ]

    if request.method == "POST":
        submission_type = request.form.get("submission_type", "").strip()
        title = request.form.get("title", "").strip()
        related_to = request.form.get("related_to", "").strip()
        source_url = request.form.get("source_url", "").strip()
        review_status = request.form.get("review_status", "").strip()
        submitter_name = request.form.get("submitter_name", "").strip() or "LiteFeet Ledger Admin"
        submitter_role = request.form.get("submitter_role", "").strip() or "Admin"
        contact = request.form.get("contact", "").strip()

        if submission_type not in allowed_types:
            submission_type = "historical_claim"

        if review_status not in allowed_statuses:
            review_status = "Pending Review"

        labels = request.form.getlist("detail_label")
        values = request.form.getlist("detail_value")

        details = []

        for label, value in zip(labels, values):
            label = label.strip()
            value = value.strip()

            if label or value:
                details.append({"label": label, "value": value})

        if title:
            execute_query(
                """
                INSERT INTO submissions (
                    submission_type,
                    title,
                    related_to,
                    source_url,
                    submitter_name,
                    submitter_role,
                    contact,
                    needs_verification,
                    review_status,
                    details_json,
                    created_at
                )
                VALUES (
                    :submission_type,
                    :title,
                    :related_to,
                    :source_url,
                    :submitter_name,
                    :submitter_role,
                    :contact,
                    :needs_verification,
                    :review_status,
                    :details_json,
                    :created_at
                )
                """,
                {
                    "submission_type": submission_type,
                    "title": title,
                    "related_to": related_to,
                    "source_url": source_url,
                    "submitter_name": submitter_name,
                    "submitter_role": submitter_role,
                    "contact": contact,
                    "needs_verification": 1,
                    "review_status": review_status,
                    "details_json": json.dumps(details, ensure_ascii=False),
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                },
            )

        return redirect(url_for("admin_submissions"))

    return render_template(
        "admin_submission_edit.html",
        submission=None,
        details=[],
        allowed_statuses=allowed_statuses,
        allowed_types=allowed_types,
        mode="new",
    )


@app.route("/admin/submissions/<int:submission_id>/edit", methods=["GET", "POST"])
def admin_submission_edit(submission_id):
    allowed_statuses = [
        "Pending Review",
        "Needs Verification",
        "Community Supported",
        "Verified",
        "Disputed",
        "Rejected",
    ]

    allowed_types = [
        "event",
        "battle_result",
        "historical_claim",
        "award_info",
        "dancer_profile",
        "move_info",
        "source_link",
        "host_affiliation",
    ]

    submissions = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE id = :submission_id
        LIMIT 1
        """,
        {"submission_id": submission_id},
    )

    if not submissions:
        return redirect(url_for("admin_submissions"))

    submission = submissions[0]

    if request.method == "POST":
        submission_type = request.form.get("submission_type", "").strip()
        title = request.form.get("title", "").strip()
        related_to = request.form.get("related_to", "").strip()
        source_url = request.form.get("source_url", "").strip()
        review_status = request.form.get("review_status", "").strip()
        submitter_name = request.form.get("submitter_name", "").strip()
        submitter_role = request.form.get("submitter_role", "").strip()
        contact = request.form.get("contact", "").strip()

        if submission_type not in allowed_types:
            submission_type = submission["submission_type"]

        if review_status not in allowed_statuses:
            review_status = submission["review_status"]

        labels = request.form.getlist("detail_label")
        values = request.form.getlist("detail_value")

        details = []

        for label, value in zip(labels, values):
            label = label.strip()
            value = value.strip()

            if label or value:
                details.append({"label": label, "value": value})

        execute_query(
            """
            UPDATE submissions
            SET submission_type = :submission_type,
                title = :title,
                related_to = :related_to,
                source_url = :source_url,
                submitter_name = :submitter_name,
                submitter_role = :submitter_role,
                contact = :contact,
                review_status = :review_status,
                details_json = :details_json
            WHERE id = :submission_id
            """,
            {
                "submission_type": submission_type,
                "title": title or submission["title"],
                "related_to": related_to,
                "source_url": source_url,
                "submitter_name": submitter_name,
                "submitter_role": submitter_role,
                "contact": contact,
                "review_status": review_status,
                "details_json": json.dumps(details, ensure_ascii=False),
                "submission_id": submission_id,
            },
        )

        updated = fetch_all(
            """
            SELECT *
            FROM submissions
            WHERE id = :submission_id
            LIMIT 1
            """,
            {"submission_id": submission_id},
        )[0]

        if updated["submission_type"] == "event":
            return redirect(event_public_url(updated))

        return redirect(url_for("admin_submissions"))

    return render_template(
        "admin_submission_edit.html",
        submission=submission,
        details=from_json_filter(submission["details_json"]),
        allowed_statuses=allowed_statuses,
        allowed_types=allowed_types,
        mode="edit",
    )


@app.route("/admin/people/<int:dancer_id>/edit", methods=["GET", "POST"])
def admin_person_edit(dancer_id):
    ensure_person_role_columns()
    ensure_profile_slug_column()

    allowed_statuses = [
        "Pending Review",
        "Approved",
        "Verified",
        "Community Supported",
        "Needs Verification",
        "Rejected",
        "Ghost Profile",
    ]

    profiles = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE id = :dancer_id
        LIMIT 1
        """,
        {"dancer_id": dancer_id},
    )

    if not profiles:
        return redirect(url_for("dancers"))

    profile = profiles[0]

    if request.method == "POST":
        dance_name = request.form.get("dance_name", "").strip()
        role_tags = request.form.get("role_tags", "").strip()
        team_affiliation = request.form.get("team_affiliation", "").strip()
        borough_scene = request.form.get("borough_scene", "").strip()
        bio = request.form.get("bio", "").strip()
        source_url = request.form.get("source_url", "").strip()
        status = normalize_people_profile_status(request.form.get("status", "").strip())

        if status not in allowed_statuses:
            status = profile["status"]

        if not dance_name:
            dance_name = profile["dance_name"]

        profile_slug = unique_profile_slug(dance_name, dancer_id)

        execute_query(
            """
            UPDATE dancer_profiles
            SET dance_name = :dance_name,
                profile_slug = :profile_slug,
                role_tags = :role_tags,
                team_affiliation = :team_affiliation,
                borough_scene = :borough_scene,
                bio = :bio,
                source_url = :source_url,
                status = :status
            WHERE id = :dancer_id
            """,
            {
                "dance_name": dance_name,
                "profile_slug": profile_slug,
                "role_tags": role_tags,
                "team_affiliation": team_affiliation,
                "borough_scene": borough_scene,
                "bio": bio,
                "source_url": source_url,
                "status": normalize_people_profile_status(status),
                "dancer_id": dancer_id,
            },
        )

        updated_profile = fetch_all(
            """
            SELECT *
            FROM dancer_profiles
            WHERE id = :dancer_id
            LIMIT 1
            """,
            {"dancer_id": dancer_id},
        )[0]

        return redirect(profile_url(updated_profile))

    return render_template(
        "admin_person_edit.html",
        profile=profile,
        allowed_statuses=allowed_statuses,
    )


def seed_ghost_dancer_profiles():
    try:
        from ghost_dancer_seed_data import GHOST_DANCER_PROFILES
    except ImportError:
        return

    for ghost in GHOST_DANCER_PROFILES:
        existing = fetch_all(
            """
            SELECT id
            FROM dancer_profiles
            WHERE LOWER(dance_name) = LOWER(:dance_name)
            LIMIT 1
            """,
            {"dance_name": ghost["dance_name"]},
        )

        if existing:
            continue

        bio_parts = [
            "This is a ghost profile created from community form responses.",
            ghost.get("source_note", ""),
            "The dancer can claim this profile and submit full profile details for review."
        ]

        bio = " ".join(part for part in bio_parts if part)

        execute_query(
            """
            INSERT INTO dancer_profiles (
                user_id,
                dance_name,
                real_name,
                team_affiliation,
                borough_scene,
                bio,
                source_url,
                status,
                created_at
            )
            VALUES (
                :user_id,
                :dance_name,
                :real_name,
                :team_affiliation,
                :borough_scene,
                :bio,
                :source_url,
                :status,
                :created_at
            )
            """,
            {
                "user_id": None,
                "dance_name": ghost["dance_name"],
                "real_name": "",
                "team_affiliation": ghost.get("aliases", ""),
                "borough_scene": "",
                "bio": bio,
                "source_url": "",
                "status": "Ghost Profile",
                "created_at": datetime.now().isoformat(timespec="seconds"),
            },
        )


@app.context_processor
def inject_user_context():
    return {
        "current_user": current_user()
    }



def ensure_verification_flag_column():
    dialect = engine.dialect.name

    with engine.begin() as conn:
        if dialect == "postgresql":
            conn.execute(text("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS needs_verification INTEGER DEFAULT 0"))
            conn.execute(text("UPDATE submissions SET needs_verification = 0 WHERE needs_verification IS NULL"))
        else:
            existing_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(submissions)")).fetchall()
            }

            if "needs_verification" not in existing_columns:
                conn.execute(text("ALTER TABLE submissions ADD COLUMN needs_verification INTEGER DEFAULT 0"))

            conn.execute(text("UPDATE submissions SET needs_verification = 0 WHERE needs_verification IS NULL"))



def hide_seeded_records_from_verify_queue():
    execute_query(
        """
        UPDATE submissions
        SET needs_verification = 0
        WHERE needs_verification IS NULL
        OR needs_verification != 1
        """
    )







def ensure_person_tier_columns():
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN IF NOT EXISTS public_tier TEXT"))
            conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN IF NOT EXISTS hall_of_fame_status TEXT"))
        else:
            cols = conn.execute(text("PRAGMA table_info(dancer_profiles)")).fetchall()
            existing = {col[1] for col in cols}
            if "public_tier" not in existing:
                conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN public_tier TEXT"))
            if "hall_of_fame_status" not in existing:
                conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN hall_of_fame_status TEXT"))


def ensure_activity_status_column():
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN IF NOT EXISTS activity_status TEXT DEFAULT 'unknown'"))
        else:
            cols = conn.execute(text("PRAGMA table_info(dancer_profiles)")).fetchall()
            existing = {col[1] for col in cols}
            if "activity_status" not in existing:
                conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN activity_status TEXT DEFAULT 'unknown'"))


def ensure_media_items_table():
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS media_items (
                        id SERIAL PRIMARY KEY,
                        media_type TEXT NOT NULL,
                        title TEXT NOT NULL,
                        artist_or_creator TEXT,
                        url TEXT NOT NULL,
                        platform TEXT,
                        release_date TEXT,
                        event_name TEXT,
                        description TEXT,
                        status TEXT DEFAULT 'Published',
                        created_at TEXT
                    )
                    """
                )
            )
        else:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS media_items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        media_type TEXT NOT NULL,
                        title TEXT NOT NULL,
                        artist_or_creator TEXT,
                        url TEXT NOT NULL,
                        platform TEXT,
                        release_date TEXT,
                        event_name TEXT,
                        description TEXT,
                        status TEXT DEFAULT 'Published',
                        created_at TEXT
                    )
                    """
                )
            )


def detect_media_platform(url):
    value = (url or "").lower()

    if "youtube.com" in value or "youtu.be" in value or "music.youtube.com" in value:
        return "YouTube"
    if "soundcloud.com" in value:
        return "SoundCloud"
    if "spotify.com" in value:
        return "Spotify"
    if "music.apple.com" in value or "itunes.apple.com" in value:
        return "Apple Music"
    if "untitled.stream" in value:
        return "Untitled"

    return "Link"



def spotify_embed_url(url):
    parsed = urlparse(url or "")
    parts = [part for part in parsed.path.split("/") if part]

    if "open.spotify.com" not in parsed.netloc.lower():
        return ""

    if len(parts) >= 2:
        return f"https://open.spotify.com/embed/{parts[0]}/{parts[1]}"

    return ""


def apple_music_embed_url(url):
    parsed = urlparse(url or "")

    if "music.apple.com" not in parsed.netloc.lower():
        return ""

    return "https://embed.music.apple.com" + parsed.path + (("?" + parsed.query) if parsed.query else "")


@app.template_filter("media_embed_url")


def extract_youtube_video_id(url):
    value = (url or "").strip()
    if not value:
        return ""

    parsed = urlparse(value)
    host = parsed.netloc.lower().replace("www.", "")
    path_parts = [part for part in parsed.path.split("/") if part]

    if host in {"youtube.com", "music.youtube.com", "m.youtube.com"}:
        query = parse_qs(parsed.query)
        if query.get("v"):
            return query["v"][0]

        if path_parts and path_parts[0] in {"shorts", "live", "embed"} and len(path_parts) > 1:
            return path_parts[1]

    if host == "youtu.be" and path_parts:
        return path_parts[0]

    return ""


def clean_youtube_watch_url(url):
    video_id = extract_youtube_video_id(url)
    if not video_id:
        return url or ""

    return f"https://www.youtube.com/watch?v={video_id}"


def youtube_embed_url(url):
    video_id = extract_youtube_video_id(url)
    if not video_id:
        return ""

    return f"https://www.youtube.com/embed/{video_id}"


def fetch_youtube_metadata(url):
    video_id = extract_youtube_video_id(url)
    if not video_id:
        return {}

    watch_url = clean_youtube_watch_url(url)
    oembed_url = "https://www.youtube.com/oembed?url=" + quote(watch_url, safe="") + "&format=json"

    try:
        response = requests.get(
            oembed_url,
            timeout=10,
            headers={"User-Agent": "LiteFeetLedger/1.0"},
        )

        if response.status_code >= 300:
            return {
                "title": "",
                "artist_or_creator": "",
                "platform": "YouTube",
                "url": watch_url,
                "embed_url": youtube_embed_url(watch_url),
                "description": "Imported from YouTube.",
                "tracks": [],
            }

        data = response.json()

        return {
            "title": (data.get("title") or "").strip(),
            "artist_or_creator": (data.get("author_name") or "").strip(),
            "platform": "YouTube",
            "url": watch_url,
            "embed_url": youtube_embed_url(watch_url),
            "description": "Imported from YouTube.",
            "tracks": [],
        }

    except Exception as exc:
        print("YouTube metadata pull failed:", exc)
        return {
            "title": "",
            "artist_or_creator": "",
            "platform": "YouTube",
            "url": watch_url,
            "embed_url": youtube_embed_url(watch_url),
            "description": "Imported from YouTube.",
            "tracks": [],
        }


def media_embed_url(url):
    platform = detect_media_platform(url)

    if platform == "YouTube":
        return youtube_embed_url(url)
    if platform == "SoundCloud":
        return (
            "https://w.soundcloud.com/player/?url="
            + quote(url or "", safe="")
            + "&auto_play=false&hide_related=true&show_comments=false"
            + "&show_user=true&show_reposts=false&show_teaser=false&visual=false"
        )
    if platform == "Spotify":
        return spotify_embed_url(url)
    if platform == "Apple Music":
        return apple_music_embed_url(url)

    return ""


@app.template_filter("media_platform")
def media_platform(url):
    return detect_media_platform(url)


@app.route("/admin/media", methods=["GET", "POST"])
def admin_media():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login", next=request.path))

    ensure_media_items_table()

    if request.method == "POST":
        media_type = request.form.get("media_type", "").strip()
        submission_type = request.form.get("submission_type", "single").strip() or "single"
        title = request.form.get("title", "").strip()
        artist_or_creator = request.form.get("artist_or_creator", "").strip()
        url = request.form.get("url", "").strip()
        release_date = request.form.get("release_date", "").strip()
        event_name = request.form.get("event_name", "").strip()
        description = request.form.get("description", "").strip()
        embed_code = request.form.get("embed_code", "").strip()
        embed_url = extract_embed_src(embed_code)
        status = request.form.get("status", "Published").strip() or "Published"
        platform = detect_media_platform(url)

        if media_type and title and url:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO media_items (
                            media_type,
                            title,
                            artist_or_creator,
                            url,
                            platform,
                            release_date,
                            event_name,
                            description,
                            status,
                            created_at
                        )
                        VALUES (
                            :media_type,
                            :title,
                            :artist_or_creator,
                            :url,
                            :platform,
                            :release_date,
                            :event_name,
                            :description,
                            :status,
                            :created_at
                        )
                        """
                    ),
                    {
                        "media_type": media_type,
                        "title": title,
                        "artist_or_creator": artist_or_creator,
                        "url": url,
                        "platform": platform,
                        "release_date": release_date,
                        "event_name": event_name,
                        "description": description,
                        "status": normalize_people_profile_status(status),
                        "created_at": datetime.now().isoformat(timespec="seconds"),
                    },
                )

        return redirect(url_for("admin_media"))

    media_items = fetch_all(
        """
        SELECT *
        FROM media_items
        ORDER BY
            CASE WHEN release_date IS NULL OR release_date = '' THEN created_at ELSE release_date END DESC,
            created_at DESC
        """
    )

    return render_template("admin_media.html", media_items=media_items)


@app.route("/admin/media/<int:item_id>/delete", methods=["POST"])
def admin_media_delete(item_id):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login", next=request.path))

    ensure_media_items_table()

    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM media_items WHERE id = :id"),
            {"id": item_id},
        )

    return redirect(url_for("admin_media"))


@app.route("/")
def home():
    ensure_media_items_table()

    latest_battle_videos = fetch_all(
        """
        SELECT *
        FROM media_items
        WHERE media_type = 'battle_video'
          AND status = 'Published'
        ORDER BY
            CASE WHEN release_date IS NULL OR release_date = '' THEN created_at ELSE release_date END DESC,
            created_at DESC
        LIMIT 6
        """
    )
    latest_music_releases = []


    approved_events = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE submission_type = 'event'
        AND review_status IN ('Verified', 'Community Supported')
        ORDER BY created_at DESC
        """
    )

    upcoming_soon, upcoming_later, past_events, undated_events = split_event_records(approved_events)

    upcoming_calendar_items = list(upcoming_soon or []) + list(upcoming_later or [])
    next_calendar_item = upcoming_calendar_items[0] if upcoming_calendar_items else None
    homepage_calendar_items = upcoming_calendar_items[1:4] if len(upcoming_calendar_items) > 1 else []

    return render_template(
        "home.html",
        latest_battle_videos=latest_battle_videos,
        latest_music_releases=latest_music_releases,
        next_calendar_item=next_calendar_item,
        homepage_calendar_items=homepage_calendar_items,
    )


@app.route("/about")
def about():
    return render_template("about.html")



@app.route("/account/signup", methods=["GET", "POST"])
def account_signup():
    error = ""

    if request.method == "POST":
        display_name = request.form.get("display_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "").strip()
        organization_name = request.form.get("organization_name", "").strip()

        if len(display_name) < 2:
            error = "Add your name or alias."
        elif "@" not in email:
            error = "Add a valid email."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        else:
            existing = fetch_all(
                "SELECT id FROM archive_users WHERE email = :email LIMIT 1",
                {"email": email},
            )

            if existing:
                error = "An account with that email already exists."
            else:
                execute_query(
                    """
                    INSERT INTO archive_users (
                        display_name,
                        email,
                        password_hash,
                        role,
                        organization_name,
                        created_at
                    )
                    VALUES (
                        :display_name,
                        :email,
                        :password_hash,
                        :role,
                        :organization_name,
                        :created_at
                    )
                    """,
                    {
                        "display_name": display_name,
                        "email": email,
                        "password_hash": generate_password_hash(password),
                        "role": "contributor",
                        "organization_name": organization_name,
                        "created_at": datetime.now().isoformat(timespec="seconds"),
                    },
                )

                user = fetch_all(
                    "SELECT * FROM archive_users WHERE email = :email LIMIT 1",
                    {"email": email},
                )[0]

                session["user_id"] = user["id"]
                session["user_role"] = user["role"]
                return redirect(url_for("home"))

    return render_template("account_signup.html", error=error)


@app.route("/account/login", methods=["GET", "POST"])
def account_login():
    error = ""

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "").strip()

        users = fetch_all(
            "SELECT * FROM archive_users WHERE email = :email LIMIT 1",
            {"email": email},
        )

        if not users or not check_password_hash(users[0]["password_hash"], password):
            error = "That login did not work. Check your email and password."
        else:
            user = users[0]
            session["user_id"] = user["id"]
            session["user_role"] = user["role"]
            return redirect(url_for("home"))

    return render_template("account_login.html", error=error)


@app.route("/account/logout")
def account_logout():
    session.pop("user_id", None)
    session.pop("user_role", None)
    return redirect(url_for("home"))


@app.route("/admin/users")
def admin_users():
    ensure_account_review_columns()

    users = fetch_all(
        """
        SELECT *
        FROM archive_users
        ORDER BY created_at DESC
        """
    )

    grouped_users = {
        "pending": [],
        "approved": [],
        "rejected": [],
    }

    for user in users:
        status = user["account_status"] or "pending"
        if status not in grouped_users:
            status = "pending"
        grouped_users[status].append(user)

    return render_template(
        "admin_users.html",
        users=users,
        grouped_users=grouped_users,
    )




@app.route("/admin/users/<int:user_id>")
def admin_user_detail(user_id):
    ensure_account_review_columns()
    ensure_profile_link_tables()

    user_rows = fetch_all(
        """
        SELECT *
        FROM archive_users
        WHERE id = :user_id
        LIMIT 1
        """,
        {"user_id": user_id},
    )

    if not user_rows:
        flash("User account not found.", "error")
        return redirect(url_for("admin_users"))

    user = user_rows[0]

    suggested_profiles = find_similar_dancer_profiles_for_user(user, limit=12)
    suggested_profiles = filter_available_profile_suggestions(user_id, suggested_profiles)

    profile_links = fetch_all(
        """
        SELECT profile_account_links.*,
               dancer_profiles.dance_name,
               dancer_profiles.real_name,
               dancer_profiles.team_affiliation,
               dancer_profiles.profile_slug
        FROM profile_account_links
        JOIN dancer_profiles ON profile_account_links.profile_id = dancer_profiles.id
        WHERE profile_account_links.user_id = :user_id
        AND profile_account_links.profile_type = 'dancer'
        ORDER BY
            CASE profile_account_links.status
                WHEN 'approved' THEN 1
                WHEN 'pending' THEN 2
                WHEN 'rejected' THEN 3
                ELSE 4
            END,
            profile_account_links.requested_at DESC
        """,
        {"user_id": user_id},
    )

    linked_profile_ids = {link["profile_id"] for link in profile_links}

    return render_template(
        "admin_user_detail.html",
        user=user,
        suggested_profiles=suggested_profiles,
        profile_links=profile_links,
        linked_profile_ids=linked_profile_ids,
    )


@app.route("/admin/users/<int:user_id>/profile-links/<int:profile_id>/attach", methods=["POST"])
def admin_attach_profile_to_user(user_id, profile_id):
    ensure_account_review_columns()
    ensure_profile_link_tables()

    user_rows = fetch_all(
        """
        SELECT id, display_name, email
        FROM archive_users
        WHERE id = :user_id
        LIMIT 1
        """,
        {"user_id": user_id},
    )

    if not user_rows:
        flash("User account not found.", "error")
        return redirect(url_for("admin_users"))

    profile_rows = fetch_all(
        """
        SELECT id, dance_name, real_name
        FROM dancer_profiles
        WHERE id = :profile_id
        LIMIT 1
        """,
        {"profile_id": profile_id},
    )

    if not profile_rows:
        flash("Profile card not found.", "error")
        return redirect(url_for("admin_user_detail", user_id=user_id))

    existing = fetch_all(
        """
        SELECT id
        FROM profile_account_links
        WHERE user_id = :user_id
        AND profile_type = 'dancer'
        AND profile_id = :profile_id
        LIMIT 1
        """,
        {
            "user_id": user_id,
            "profile_id": profile_id,
        },
    )

    now_value = datetime.now().isoformat(timespec="seconds")
    admin_note = request.form.get("admin_note", "").strip() or "Attached by admin."

    if existing:
        execute_query(
            """
            UPDATE profile_account_links
            SET status = 'approved',
                reviewed_at = :reviewed_at,
                admin_note = :admin_note
            WHERE id = :link_id
            """,
            {
                "reviewed_at": now_value,
                "admin_note": admin_note,
                "link_id": existing[0]["id"],
            },
        )
    else:
        execute_query(
            """
            INSERT INTO profile_account_links (
                user_id,
                profile_type,
                profile_id,
                status,
                requested_at,
                reviewed_at,
                admin_note
            )
            VALUES (
                :user_id,
                'dancer',
                :profile_id,
                'approved',
                :requested_at,
                :reviewed_at,
                :admin_note
            )
            """,
            {
                "user_id": user_id,
                "profile_id": profile_id,
                "requested_at": now_value,
                "reviewed_at": now_value,
                "admin_note": admin_note,
            },
        )

    flash("Profile card attached to account.", "success")
    return redirect(url_for("admin_user_detail", user_id=user_id))




@app.route("/admin/users/<int:user_id>/profile-links/<int:profile_id>/dismiss", methods=["POST"])
def admin_dismiss_profile_suggestion(user_id, profile_id):
    ensure_profile_link_tables()
    ensure_profile_match_dismissals_table()

    user_rows = fetch_all(
        """
        SELECT id
        FROM archive_users
        WHERE id = :user_id
        LIMIT 1
        """,
        {"user_id": user_id},
    )

    if not user_rows:
        flash("User account not found.", "error")
        return redirect(url_for("admin_users"))

    profile_rows = fetch_all(
        """
        SELECT id
        FROM dancer_profiles
        WHERE id = :profile_id
        LIMIT 1
        """,
        {"profile_id": profile_id},
    )

    if not profile_rows:
        flash("Profile card not found.", "error")
        return redirect(url_for("admin_user_detail", user_id=user_id))

    existing = fetch_all(
        """
        SELECT id
        FROM profile_match_dismissals
        WHERE user_id = :user_id
        AND profile_type = 'dancer'
        AND profile_id = :profile_id
        LIMIT 1
        """,
        {
            "user_id": user_id,
            "profile_id": profile_id,
        },
    )

    if not existing:
        execute_query(
            """
            INSERT INTO profile_match_dismissals (
                user_id,
                profile_type,
                profile_id,
                dismissed_at,
                dismissed_by,
                admin_note
            )
            VALUES (
                :user_id,
                'dancer',
                :profile_id,
                :dismissed_at,
                'admin',
                :admin_note
            )
            """,
            {
                "user_id": user_id,
                "profile_id": profile_id,
                "dismissed_at": datetime.now().isoformat(timespec="seconds"),
                "admin_note": request.form.get("admin_note", "").strip(),
            },
        )

    flash("Suggested profile card dismissed for this account.", "success")
    return redirect(url_for("admin_user_detail", user_id=user_id))


@app.route("/admin/users/<int:user_id>/profile-links/<int:link_id>/status", methods=["POST"])
def admin_update_user_profile_link_status(user_id, link_id):
    ensure_profile_link_tables()

    status = request.form.get("status", "").strip()
    admin_note = request.form.get("admin_note", "").strip()

    if status not in {"pending", "approved", "rejected"}:
        flash("Invalid profile link status.", "error")
        return redirect(url_for("admin_user_detail", user_id=user_id))

    execute_query(
        """
        UPDATE profile_account_links
        SET status = :status,
            reviewed_at = :reviewed_at,
            admin_note = :admin_note
        WHERE id = :link_id
        AND user_id = :user_id
        """,
        {
            "status": status,
            "reviewed_at": datetime.now().isoformat(timespec="seconds"),
            "admin_note": admin_note,
            "link_id": link_id,
            "user_id": user_id,
        },
    )

    flash("Profile link status updated.", "success")
    return redirect(url_for("admin_user_detail", user_id=user_id))


@app.route("/admin/users/<int:user_id>/role", methods=["POST"])
def update_user_role(user_id):
    ensure_account_review_columns()

    new_role = request.form.get("role", "").strip()

    allowed_roles = {
        "contributor",
        "affiliate_host",
        "admin",
        "suspended",
    }

    if new_role not in allowed_roles:
        flash("Invalid role selected.", "error")
        return redirect(url_for("admin_users"))

    execute_query(
        """
        UPDATE archive_users
        SET role = :role
        WHERE id = :user_id
        """,
        {
            "role": new_role,
            "user_id": user_id,
        },
    )

    flash("User role updated.", "success")
    return redirect(url_for("admin_users"))




def send_account_approval_email(user):
    resend_api_key = os.environ.get("RESEND_API_KEY", "").strip()

    if not resend_api_key:
        print("Account approval email skipped: RESEND_API_KEY is not configured.")
        return False

    recipient = (user["email"] or "").strip()

    if not recipient or "@" not in recipient:
        print("Account approval email skipped: user email missing.")
        return False

    sender = (
        os.environ.get("ACCOUNT_APPROVAL_EMAIL_FROM", "").strip()
        or os.environ.get("PROFILE_SUGGESTION_EMAIL_FROM", "").strip()
        or os.environ.get("PROOF_EMAIL_FROM", "LiteFeet Ledger <proof@thelitefeetvault.com>").strip()
    )

    if not sender:
        print("Account approval email skipped: sender missing.")
        return False

    display_name = user["display_name"] or "there"
    role = (user["role"] or "contributor").replace("_", " ").title()
    site_url = get_public_site_url()
    account_url = f"{site_url}/account" if site_url else "/account"

    subject = "Your LiteFeet Ledger account was approved"

    body = f"""Hi {display_name},

Your LiteFeet Ledger account has been approved.

Account role: {role}

You can now log in and use your approved account features here:
{account_url}

If you believe your account should be connected to an existing dancer or producer profile, use the profile connection option inside your account.

- LiteFeet Ledger
"""

    response = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": sender,
            "to": [recipient],
            "subject": subject,
            "text": body,
        },
        timeout=20,
    )

    if response.status_code >= 300:
        print(f"Account approval email failed: {response.status_code} {response.text}")
        return False

    return True


@app.route("/admin/users/<int:user_id>/status", methods=["POST"])
def update_user_status(user_id):
    ensure_account_review_columns()

    new_status = request.form.get("account_status", "").strip()
    note = request.form.get("account_status_note", "").strip()

    allowed_statuses = {
        "pending",
        "approved",
        "rejected",
    }

    if new_status not in allowed_statuses:
        flash("Invalid account status selected.", "error")
        return redirect(url_for("admin_users"))

    user_rows = fetch_all(
        """
        SELECT id, display_name, email, role, account_status
        FROM archive_users
        WHERE id = :user_id
        LIMIT 1
        """,
        {"user_id": user_id},
    )

    if not user_rows:
        flash("User account not found.", "error")
        return redirect(url_for("admin_users"))

    user_before = user_rows[0]
    old_status = user_before["account_status"] or "pending"

    execute_query(
        """
        UPDATE archive_users
        SET account_status = :account_status,
            account_status_note = :account_status_note
        WHERE id = :user_id
        """,
        {
            "account_status": new_status,
            "account_status_note": note,
            "user_id": user_id,
        },
    )

    flash("Account status updated.", "success")

    if old_status != "approved" and new_status == "approved":
        try:
            sent = send_account_approval_email(user_before)
            if sent:
                flash("Approval email sent.", "success")
            else:
                flash("Account approved, but approval email was skipped. Check email settings.", "error")
        except Exception as exc:
            print("Account approval email failed:", exc)
            flash("Account approved, but the approval email failed.", "error")

    return redirect(url_for("admin_users"))





@app.route("/account/profile-link")
def account_profile_link():
    user = current_user_required()
    if not user:
        return redirect(url_for("account_login"))

    ensure_profile_link_tables()

    existing_links = fetch_all(
        """
        SELECT profile_account_links.*,
               dancer_profiles.dance_name,
               dancer_profiles.real_name,
               dancer_profiles.team_affiliation
        FROM profile_account_links
        LEFT JOIN dancer_profiles ON profile_account_links.profile_id = dancer_profiles.id
        WHERE profile_account_links.user_id = :user_id
        AND profile_account_links.profile_type = 'dancer'
        ORDER BY profile_account_links.requested_at DESC
        """,
        {"user_id": user["id"]},
    )

    suggested_profiles = find_similar_dancer_profiles_for_user(user)
    suggested_profiles = filter_available_profile_suggestions(user["id"], suggested_profiles)

    return render_template(
        "account_profile_link.html",
        user=user,
        suggested_profiles=suggested_profiles,
        existing_links=existing_links,
    )


@app.route("/account/profile-link/<int:profile_id>/request", methods=["POST"])
def request_profile_link(profile_id):
    user = current_user_required()
    if not user:
        return redirect(url_for("account_login"))

    ensure_profile_link_tables()

    profile_rows = fetch_all(
        """
        SELECT id
        FROM dancer_profiles
        WHERE id = :profile_id
        LIMIT 1
        """,
        {"profile_id": profile_id},
    )

    if not profile_rows:
        flash("Profile card not found.", "error")
        return redirect(url_for("account_profile_link"))

    existing = fetch_all(
        """
        SELECT id
        FROM profile_account_links
        WHERE user_id = :user_id
        AND profile_type = 'dancer'
        AND profile_id = :profile_id
        LIMIT 1
        """,
        {
            "user_id": user["id"],
            "profile_id": profile_id,
        },
    )

    if existing:
        flash("This profile connection is already in review.", "success")
        return redirect(url_for("account_profile_link"))

    execute_query(
        """
        INSERT INTO profile_account_links (
            user_id,
            profile_type,
            profile_id,
            status,
            requested_at,
            admin_note
        )
        VALUES (
            :user_id,
            'dancer',
            :profile_id,
            'pending',
            :requested_at,
            :admin_note
        )
        """,
        {
            "user_id": user["id"],
            "profile_id": profile_id,
            "requested_at": datetime.now().isoformat(timespec="seconds"),
            "admin_note": "Requested by account holder.",
        },
    )

    flash("Profile connection request submitted.", "success")
    return redirect(url_for("account_profile_link"))


@app.route("/account/profile-visibility", methods=["GET", "POST"])
def account_profile_visibility():
    user = current_user_required()
    if not user:
        return redirect(url_for("account_login"))

    ensure_profile_link_tables()

    approved_links = fetch_all(
        """
        SELECT profile_account_links.*,
               dancer_profiles.dance_name,
               dancer_profiles.real_name
        FROM profile_account_links
        JOIN dancer_profiles ON profile_account_links.profile_id = dancer_profiles.id
        WHERE profile_account_links.user_id = :user_id
        AND profile_account_links.profile_type = 'dancer'
        AND profile_account_links.status = 'approved'
        ORDER BY dancer_profiles.dance_name ASC
        """,
        {"user_id": user["id"]},
    )

    if request.method == "POST":
        profile_id = request.form.get("profile_id", "").strip()
        field_name = request.form.get("field_name", "").strip()
        reason = request.form.get("reason", "").strip()

        approved_profile_ids = {str(link["profile_id"]) for link in approved_links}

        if profile_id not in approved_profile_ids:
            flash("You can only request changes for an approved linked profile.", "error")
            return redirect(url_for("account_profile_visibility"))

        if not field_name:
            flash("Add the profile detail you want reviewed.", "error")
            return redirect(url_for("account_profile_visibility"))

        execute_query(
            """
            INSERT INTO profile_visibility_requests (
                user_id,
                profile_type,
                profile_id,
                field_name,
                requested_action,
                reason,
                public_profile_status,
                ledger_record_status,
                created_at
            )
            VALUES (
                :user_id,
                'dancer',
                :profile_id,
                :field_name,
                'hide_from_public_profile',
                :reason,
                'pending',
                'retained',
                :created_at
            )
            """,
            {
                "user_id": user["id"],
                "profile_id": int(profile_id),
                "field_name": field_name,
                "reason": reason,
                "created_at": datetime.now().isoformat(timespec="seconds"),
            },
        )

        flash("Visibility request submitted. Ledger records remain retained unless separately corrected or disputed.", "success")
        return redirect(url_for("account_profile_visibility"))

    requests = fetch_all(
        """
        SELECT profile_visibility_requests.*,
               dancer_profiles.dance_name,
               dancer_profiles.real_name
        FROM profile_visibility_requests
        JOIN dancer_profiles ON profile_visibility_requests.profile_id = dancer_profiles.id
        WHERE profile_visibility_requests.user_id = :user_id
        ORDER BY profile_visibility_requests.created_at DESC
        """,
        {"user_id": user["id"]},
    )

    return render_template(
        "account_profile_visibility.html",
        user=user,
        approved_links=approved_links,
        requests=requests,
    )


@app.route("/admin/profile-links")
def admin_profile_links():
    ensure_profile_link_tables()

    links = fetch_all(
        """
        SELECT profile_account_links.*,
               archive_users.display_name,
               archive_users.email,
               archive_users.organization_name,
               dancer_profiles.dance_name,
               dancer_profiles.real_name,
               dancer_profiles.team_affiliation
        FROM profile_account_links
        JOIN archive_users ON profile_account_links.user_id = archive_users.id
        JOIN dancer_profiles ON profile_account_links.profile_id = dancer_profiles.id
        WHERE profile_account_links.profile_type = 'dancer'
        ORDER BY profile_account_links.requested_at DESC
        """
    )

    grouped_links = {
        "pending": [],
        "approved": [],
        "rejected": [],
    }

    for link in links:
        status = link["status"] or "pending"
        if status not in grouped_links:
            status = "pending"
        grouped_links[status].append(link)

    return render_template("admin_profile_links.html", grouped_links=grouped_links)


@app.route("/admin/profile-links/<int:link_id>/status", methods=["POST"])
def admin_update_profile_link_status(link_id):
    ensure_profile_link_tables()

    status = request.form.get("status", "").strip()
    admin_note = request.form.get("admin_note", "").strip()

    if status not in {"pending", "approved", "rejected"}:
        flash("Invalid profile link status.", "error")
        return redirect(url_for("admin_profile_links"))

    execute_query(
        """
        UPDATE profile_account_links
        SET status = :status,
            reviewed_at = :reviewed_at,
            admin_note = :admin_note
        WHERE id = :link_id
        """,
        {
            "status": status,
            "reviewed_at": datetime.now().isoformat(timespec="seconds"),
            "admin_note": admin_note,
            "link_id": link_id,
        },
    )

    flash("Profile link request updated.", "success")
    return redirect(url_for("admin_profile_links"))


@app.route("/admin/profile-visibility-requests")
def admin_profile_visibility_requests():
    ensure_profile_link_tables()

    requests = fetch_all(
        """
        SELECT profile_visibility_requests.*,
               archive_users.display_name,
               archive_users.email,
               dancer_profiles.dance_name,
               dancer_profiles.real_name
        FROM profile_visibility_requests
        JOIN archive_users ON profile_visibility_requests.user_id = archive_users.id
        JOIN dancer_profiles ON profile_visibility_requests.profile_id = dancer_profiles.id
        ORDER BY profile_visibility_requests.created_at DESC
        """
    )

    return render_template("admin_profile_visibility_requests.html", requests=requests)


@app.route("/admin/profile-visibility-requests/<int:request_id>/status", methods=["POST"])
def admin_update_profile_visibility_request(request_id):
    ensure_profile_link_tables()

    public_profile_status = request.form.get("public_profile_status", "").strip()
    admin_note = request.form.get("admin_note", "").strip()

    if public_profile_status not in {"pending", "approved", "rejected"}:
        flash("Invalid visibility request status.", "error")
        return redirect(url_for("admin_profile_visibility_requests"))

    execute_query(
        """
        UPDATE profile_visibility_requests
        SET public_profile_status = :public_profile_status,
            ledger_record_status = 'retained',
            reviewed_at = :reviewed_at,
            admin_note = :admin_note
        WHERE id = :request_id
        """,
        {
            "public_profile_status": public_profile_status,
            "reviewed_at": datetime.now().isoformat(timespec="seconds"),
            "admin_note": admin_note,
            "request_id": request_id,
        },
    )

    flash("Visibility request updated. Ledger record status remains retained.", "success")
    return redirect(url_for("admin_profile_visibility_requests"))


@app.route("/submit", methods=["GET", "POST"])
def submit_info():
    if request.method == "POST":
        form_data = request.form.to_dict()
        errors = validate_submission(form_data)

        if errors:
            return render_template("submit.html", errors=errors), 400

        execute_query(
            """
            INSERT INTO submissions (
                submission_type,
                title,
                related_to,
                source_url,
                submitter_name,
                submitter_role,
                contact,
                needs_verification,
                review_status,
                details_json,
                created_at
            )
            VALUES (
                :submission_type,
                :title,
                :related_to,
                :source_url,
                :submitter_name,
                :submitter_role,
                :contact,
                :needs_verification,
                :review_status,
                :details_json,
                :created_at
            )
            """,
            {
                "submission_type": form_data.get("submission_type", "").strip(),
                "title": get_submission_title(form_data),
                "related_to": form_data.get("related_to", "").strip(),
                "source_url": form_data.get("source_url", "").strip(),
                "submitter_name": form_data.get("submitter_name", "").strip(),
                "submitter_role": form_data.get("submitter_role", "").strip(),
                "contact": form_data.get("contact", "").strip(),
                "needs_verification": 1,
                "review_status": "Pending Review",
                "details_json": json.dumps(get_clean_details(form_data), ensure_ascii=False),
                "created_at": datetime.now().isoformat(timespec="seconds"),
            },
        )

        return redirect(url_for("submit_success"))

    return render_template("submit.html", errors=[])


@app.route("/submit/success")
def submit_success():
    return render_template("submit_success.html")



@app.route("/calendar/add", methods=["GET", "POST"])
@app.route("/events/submit", methods=["GET", "POST"])
def submit_event():
    ensure_phase2_ledger_tables()

    if request.method == "POST":
        form_data = request.form.to_dict()

        errors = []

        event_org = form_data.get("event_org", "").strip()
        event_name = form_data.get("event_name", "").strip()
        event_date = form_data.get("event_date", "").strip()
        event_time = form_data.get("event_time", "").strip()
        event_location = form_data.get("event_location", "").strip()

        if len(event_org) < 2:
            errors.append("Add the organization or host name.")

        if len(event_name) < 2:
            errors.append("Add the calendar item name.")

        if not event_date:
            errors.append("Add the date.")

        if not event_time:
            errors.append("Add the time.")

        if len(event_location) < 2:
            errors.append("Add the location.")

        if errors:
            return render_template("event_submit.html", errors=errors), 400

        is_affiliate = current_user_is_affiliate_host()
        user = current_user()
        review_status = "Community Supported" if is_affiliate else "Pending Review"

        details = [
            {"label": "Event Timing", "value": form_data.get("event_timing", "").strip()},
            {"label": "Calendar Type", "value": form_data.get("calendar_type", "").strip()},
            {"label": "Organization Name", "value": event_org},
            {"label": "Event Name", "value": event_name},
            {"label": "Event Date", "value": event_date},
            {"label": "Event Time", "value": event_time},
            {"label": "Event Location", "value": event_location},
            {"label": "Borough", "value": form_data.get("borough", "").strip()},
            {"label": "Venue Name", "value": form_data.get("venue_name", "").strip()},
            {"label": "Cost", "value": form_data.get("cost_text", "").strip()},
            {"label": "Recurring Rule", "value": form_data.get("recurrence_rule", "").strip()},
            {"label": "Host Names", "value": form_data.get("host_names", "").strip()},
            {"label": "DJ Names", "value": form_data.get("dj_names", "").strip()},
            {"label": "Battle Type", "value": form_data.get("event_battle_type", "").strip()},
            {"label": "Planned Battle List", "value": form_data.get("event_battle_list", "").strip()},
            {"label": "Judges", "value": form_data.get("event_judges", "").strip()},
            {"label": "Event Details", "value": form_data.get("event_details", "").strip()},
            {"label": "Event Results", "value": form_data.get("event_results", "").strip()},
            {"label": "Planned Battles Status", "value": form_data.get("planned_battles_status", "").strip()},
            {"label": "Battle Rescheduled", "value": "Yes" if form_data.get("battle_issue_rescheduled") == "yes" else ""},
            {"label": "Battle Cancelled", "value": "Yes" if form_data.get("battle_issue_cancelled") == "yes" else ""},
            {"label": "One Dancer on Milk Carton", "value": "Yes" if form_data.get("battle_issue_one_milk_carton") == "yes" else ""},
            {"label": "Both Dancers on Milk Carton", "value": "Yes" if form_data.get("battle_issue_both_milk_carton") == "yes" else ""},
            {"label": "Battle Issue Details", "value": form_data.get("battle_issue_details", "").strip()},
        ]

        details = [item for item in details if item["value"]]

        submitter_name = form_data.get("submitter_name", "").strip()
        contact = form_data.get("contact", "").strip()

        if user:
            submitter_name = submitter_name or user["display_name"] or ""
            contact = contact or user["email"] or ""

        now_value = datetime.now().isoformat(timespec="seconds")

        submission_id = phase2_safe_insert_and_get_id(
            "submissions",
            {
                "submission_type": "event",
                "title": event_name,
                "related_to": event_org,
                "source_url": form_data.get("source_url", "").strip() or form_data.get("flyer_url", "").strip(),
                "submitter_name": submitter_name,
                "submitter_role": form_data.get("submitter_role", "").strip(),
                "contact": contact,
                "needs_verification": 0 if is_affiliate else 1,
                "review_status": review_status,
                "details_json": json.dumps(details, ensure_ascii=False),
                "created_at": now_value,
                "contributor_user_id": user["id"] if user else None,
                "anonymous_submission": 0,
            },
        )

        upsert_calendar_metadata(submission_id, form_data)

        return redirect(url_for("event_detail", event_id=submission_id))

    return render_template("event_submit.html", errors=[])



@app.route("/calendar")
@app.route("/events")
def events():
    approved_events = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE submission_type = 'event'
        AND review_status IN ('Verified', 'Community Supported')
        ORDER BY created_at DESC
        """
    )

    upcoming_soon, upcoming_later, past_events, undated_events = split_event_records(approved_events)

    return render_template(
        "events.html",
        approved_events=approved_events,
        upcoming_soon=upcoming_soon,
        upcoming_later=upcoming_later,
        past_events=past_events,
        undated_events=undated_events,
    )




@app.route("/dancers")
def dancers_index_redirect():
    return redirect(url_for("dancers"), code=302)


@app.route("/people/dancers/create")
def people_dancers_create_redirect():
    return redirect(url_for("create_dancer_profile"), code=302)


@app.route("/people")
def people_hub():
    return redirect(url_for("dancers"))



@app.route("/events/<int:event_id>")
def event_detail(event_id):
    public_status_filter = ""
    params = {"event_id": event_id}

    if not session.get("admin_logged_in"):
        public_status_filter = "AND review_status IN ('Verified', 'Community Supported')"

    events = fetch_all(
        f"""
        SELECT *
        FROM submissions
        WHERE id = :event_id
        AND submission_type = 'event'
        {public_status_filter}
        LIMIT 1
        """,
        params,
    )

    if not events:
        return redirect(url_for("events"))

    return render_template("event_detail.html", event=events[0])


@app.route("/admin/events/<int:event_id>/edit", methods=["GET", "POST"])
def admin_event_edit(event_id):
    allowed_statuses = [
        "Pending Review",
        "Needs Verification",
        "Community Supported",
        "Verified",
        "Disputed",
        "Rejected",
    ]

    events = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE id = :event_id
        AND submission_type = 'event'
        LIMIT 1
        """,
        {"event_id": event_id},
    )

    if not events:
        return redirect(url_for("admin_submissions"))

    event = events[0]

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        related_to = request.form.get("related_to", "").strip()
        source_url = request.form.get("source_url", "").strip()
        review_status = request.form.get("review_status", "").strip()

        if review_status not in allowed_statuses:
            review_status = event["review_status"]

        labels = request.form.getlist("detail_label")
        values = request.form.getlist("detail_value")

        details = []
        for label, value in zip(labels, values):
            label = label.strip()
            value = value.strip()

            if label or value:
                details.append({"label": label, "value": value})

        execute_query(
            """
            UPDATE submissions
            SET title = :title,
                related_to = :related_to,
                source_url = :source_url,
                review_status = :review_status,
                details_json = :details_json
            WHERE id = :event_id
            """,
            {
                "title": title or event["title"],
                "related_to": related_to,
                "source_url": source_url,
                "review_status": review_status,
                "details_json": json.dumps(details, ensure_ascii=False),
                "event_id": event_id,
            },
        )

        return redirect(url_for("event_detail", event_id=event_id))

    details = from_json_filter(event["details_json"])

    return render_template(
        "admin_event_edit.html",
        event=event,
        details=details,
        allowed_statuses=allowed_statuses,
    )

@app.route("/dancers")
@app.route("/people-teams")
@app.route("/people-and-teams")
@app.route("/people/dancers")
def dancers():
    for fn_name in [
        "ensure_person_role_columns",
        "ensure_profile_slug_column",
        "ensure_profile_alias_columns",
    ]:
        fn = globals().get(fn_name)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    rows = fetch_all(
        """
        SELECT
            id,
            user_id,
            dance_name,
            real_name,
            team_affiliation,
            borough_scene,
            bio,
            source_url,
            status,
            created_at,
            role_tags,
            profile_slug,
            recent_battle,
            aliases,
            era,
            style_notes,
            signature_moves,
            battle_history,
            legacy_notes
        FROM dancer_profiles
        ORDER BY LOWER(COALESCE(dance_name, '')) ASC
        """,
        {},
    )

    profiles = []
    for row in rows:
        item = dict(row)
        item["directory_status"] = normalize_people_profile_status(item.get("status"))
        profiles.append(item)

    return render_template(
        "dancers.html",
        profiles=profiles,
    )


@app.route("/producers")
@app.route("/people/producers")
def producers():
    ensure_person_role_columns()

    producer_profiles = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE status IN (
            'Approved',
            'Verified',
            'Community Supported',
            'Needs Verification',
            'Ghost Profile'
        )
        AND role_tags LIKE '%Producer%'
        ORDER BY lower(dance_name) ASC
        """
    )

    return render_template(
        "producers.html",
        producer_profiles=producer_profiles,
    )




def fetch_music_releases_for_profile_name(profile_name):
    if not profile_name:
        return []

    ensure_media_items_table()
    ensure_music_play_count_columns()
    ensure_music_platform_stat_columns()

    return fetch_all(
        """
        SELECT *
        FROM media_items
        WHERE media_type = 'music_release'
          AND status = 'Published'
          AND LOWER(COALESCE(artist_or_creator, '')) = LOWER(:profile_name)
        ORDER BY
            CASE WHEN release_date IS NULL OR release_date = '' THEN created_at ELSE release_date END DESC
        LIMIT 20
        """,
        {"profile_name": profile_name},
    )


@app.route("/dancers/create", methods=["GET", "POST"])
def create_dancer_profile():
    user = current_user()

    if not user:
        return redirect(url_for("account_login"))

    error = ""

    if request.method == "POST":
        dance_name = request.form.get("dance_name", "").strip()
        real_name = request.form.get("real_name", "").strip()
        team_affiliation = request.form.get("team_affiliation", "").strip()
        borough_scene = request.form.get("borough_scene", "").strip()
        bio = request.form.get("bio", "").strip()
        source_url = request.form.get("source_url", "").strip()

        if len(dance_name) < 2:
            error = "Add your dancer name or alias."
        else:
            execute_query(
                """
                INSERT INTO dancer_profiles (
                    user_id,
                    dance_name,
                    real_name,
                    team_affiliation,
                    borough_scene,
                    bio,
                    source_url,
                    status,
                    created_at
                )
                VALUES (
                    :user_id,
                    :dance_name,
                    :real_name,
                    :team_affiliation,
                    :borough_scene,
                    :bio,
                    :source_url,
                    :status,
                    :created_at
                )
                """,
                {
                    "user_id": user["id"],
                    "dance_name": dance_name,
                    "real_name": real_name,
                    "team_affiliation": team_affiliation,
                    "borough_scene": borough_scene,
                    "bio": bio,
                    "source_url": source_url,
                    "status": "Pending Review",
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                },
            )

            return redirect(url_for("dancers"))

    return render_template("dancer_create.html", error=error)




@app.route("/dancers/<int:dancer_id>")
def dancer_profile_detail_by_id(dancer_id):
    ensure_person_role_columns()
    ensure_profile_slug_column()

    profiles = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE id = :dancer_id
        LIMIT 1
        """,
        {"dancer_id": dancer_id},
    )

    if not profiles:
        return redirect(url_for("dancers"))

    return redirect(profile_url(profiles[0]))


@app.route("/dancers/<profile_slug>")
def dancer_profile_detail(profile_slug):
    ensure_profile_enrichment_columns()
    ensure_person_role_columns()
    ensure_profile_slug_column()

    profiles = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE profile_slug = :profile_slug
        AND status IN (
            'Approved',
            'Verified',
            'Community Supported',
            'Needs Verification',
            'Ghost Profile'
        )
        LIMIT 1
        """,
        {"profile_slug": profile_slug},
    )

    if not profiles:
        return redirect(url_for("dancers"))

    profile = profiles[0]
    dancer_id = profile["id"]
    profile_name = profile["dance_name"]
    search_term = f"%{profile_name.lower()}%"

    flowers = fetch_all(
        """
        SELECT *
        FROM dancer_flowers
        WHERE dancer_profile_id = :dancer_id
        AND status = 'Approved'
        ORDER BY created_at DESC
        """,
        {"dancer_id": dancer_id},
    )

    suggestions = fetch_all(
        """
        SELECT *
        FROM dancer_suggestions
        WHERE dancer_profile_id = :dancer_id
        AND status = 'Approved'
        ORDER BY created_at DESC
        """,
        {"dancer_id": dancer_id},
    )

    mention_rows = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE LOWER(COALESCE(title, '')) LIKE :search_term
           OR LOWER(COALESCE(related_to, '')) LIKE :search_term
           OR LOWER(COALESCE(details_json, '')) LIKE :search_term
        ORDER BY created_at DESC
        LIMIT 75
        """,
        {"search_term": search_term},
    )

    ledger_mentions = []
    lower_name = profile_name.lower()

    for row in mention_rows:
        mention = dict(row)
        labels = []

        if lower_name in (row["title"] or "").lower():
            labels.append("Title")

        if lower_name in (row["related_to"] or "").lower():
            labels.append("Related To")

        for item in from_json_filter(row["details_json"]):
            label = item.get("label", "")
            value = item.get("value", "")

            if lower_name in value.lower():
                labels.append(label)

        if not labels:
            continue

        mention["mention_labels"] = ", ".join(sorted(set(labels)))

        if row["submission_type"] == "event":
            mention["public_url"] = event_public_url(row)
        elif row["submission_type"] == "historical_claim":
            mention["public_url"] = f"/verify/{row['id']}"
        else:
            mention["public_url"] = ""

        ledger_mentions.append(mention)

    similar_profiles = find_similar_profiles(profile)
    has_enrichment = profile_has_enrichment(profile)
    profile_releases = fetch_music_releases_for_profile_name(profile_name)

    return render_template(
        "dancer_profile_detail.html",
        profile=profile,
        flowers=flowers,
        suggestions=suggestions,
        ledger_mentions=ledger_mentions,
        similar_profiles=similar_profiles,
        has_enrichment=has_enrichment,
        profile_releases=profile_releases,
    )


@app.route("/dancers/<int:dancer_id>/flowers", methods=["POST"])
def give_dancer_flowers(dancer_id):
    flower_text = request.form.get("flower_text", "").strip()
    submitter_name = request.form.get("submitter_name", "").strip()
    submitter_role = request.form.get("submitter_role", "").strip()
    contact = request.form.get("contact", "").strip()
    anonymous_submission = request.form.get("anonymous_submission") == "1"
    user = current_user()

    if anonymous_submission:
        submitter_name = "Anonymous"
    elif user and not submitter_name:
        submitter_name = user["display_name"]

    if flower_text:
        execute_query(
            """
            INSERT INTO dancer_flowers (
                dancer_profile_id,
                flower_text,
                submitter_name,
                submitter_role,
                contact,
                status,
                created_at
            )
            VALUES (
                :dancer_profile_id,
                :flower_text,
                :submitter_name,
                :submitter_role,
                :contact,
                :status,
                :created_at
            )
            """,
            {
                "dancer_profile_id": dancer_id,
                "flower_text": flower_text,
                "submitter_name": submitter_name,
                "submitter_role": submitter_role,
                "contact": contact,
                "status": "Pending Review",
                "created_at": datetime.now().isoformat(timespec="seconds"),
            },
        )

    return redirect(url_for("dancer_profile_detail", dancer_id=dancer_id))




def split_email_list(value):
    emails = []
    seen = set()

    for raw_email in (value or "").replace(";", ",").split(","):
        email = raw_email.strip()
        if not email or "@" not in email:
            continue

        lowered = email.lower()
        if lowered not in seen:
            emails.append(email)
            seen.add(lowered)

    return emails


def get_public_site_url():
    configured_url = os.environ.get("PUBLIC_SITE_URL", "").strip().rstrip("/")
    if configured_url:
        return configured_url

    try:
        return request.url_root.rstrip("/")
    except RuntimeError:
        return ""


def get_dancer_profile_notification_recipients(dancer_id):
    ensure_profile_link_tables()

    rows = fetch_all(
        """
        SELECT archive_users.email
        FROM profile_account_links
        JOIN archive_users ON profile_account_links.user_id = archive_users.id
        WHERE profile_account_links.profile_type = 'dancer'
        AND profile_account_links.profile_id = :dancer_id
        AND profile_account_links.status = 'approved'
        AND archive_users.email IS NOT NULL
        AND archive_users.email != ''
        """,
        {"dancer_id": dancer_id},
    )

    recipients = []
    seen = set()

    for row in rows:
        email = (row["email"] or "").strip()
        if not email or "@" not in email:
            continue

        lowered = email.lower()
        if lowered not in seen:
            recipients.append(email)
            seen.add(lowered)

    # Fallback keeps unclaimed profiles from losing notifications completely.
    fallback_to = (
        os.environ.get("PROFILE_SUGGESTION_EMAIL_TO", "").strip()
        or os.environ.get("PROOF_EMAIL_TO", "").strip()
    )

    for email in split_email_list(fallback_to):
        lowered = email.lower()
        if lowered not in seen:
            recipients.append(email)
            seen.add(lowered)

    return recipients


def send_profile_suggestion_email(dancer_id, suggestion_text, submitter_name="", submitter_role="", contact="", source_url=""):
    resend_api_key = os.environ.get("RESEND_API_KEY", "").strip()
    if not resend_api_key:
        print("Profile suggestion email skipped: RESEND_API_KEY is not configured.")
        return False

    sender = (
        os.environ.get("PROFILE_SUGGESTION_EMAIL_FROM", "").strip()
        or os.environ.get("PROOF_EMAIL_FROM", "LiteFeet Ledger <proof@thelitefeetvault.com>").strip()
    )

    recipients = get_dancer_profile_notification_recipients(dancer_id)

    if not sender or not recipients:
        print("Profile suggestion email skipped: sender or recipients missing.")
        return False

    profile_rows = fetch_all(
        """
        SELECT id, dance_name, real_name, profile_slug
        FROM dancer_profiles
        WHERE id = :dancer_id
        LIMIT 1
        """,
        {"dancer_id": dancer_id},
    )

    if profile_rows:
        profile = profile_rows[0]
        profile_name = profile["dance_name"] or profile["real_name"] or f"Profile #{dancer_id}"
    else:
        profile_name = f"Profile #{dancer_id}"

    site_url = get_public_site_url()
    profile_url = f"{site_url}/dancers/{dancer_id}" if site_url else f"/dancers/{dancer_id}"
    admin_url = f"{site_url}/admin/dancer-feedback" if site_url else "/admin/dancer-feedback"

    subject = f"New suggestion on your LiteFeet Ledger profile: {profile_name}"

    body = f"""A new community suggestion was submitted for this LiteFeet Ledger profile.

Profile: {profile_name}
Profile link: {profile_url}

Suggestion:
{suggestion_text}

Submitted by: {submitter_name or 'Not provided'}
Submitter role: {submitter_role or 'Not provided'}
Contact: {contact or 'Not provided'}
Source: {source_url or 'Not provided'}

This suggestion is pending admin review before it appears publicly.

Admin review:
{admin_url}
"""

    payload = {
        "from": sender,
        "to": recipients,
        "subject": subject,
        "text": body,
    }

    if contact and "@" in contact:
        payload["reply_to"] = contact

    response = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {resend_api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=20,
    )

    if response.status_code >= 300:
        print(f"Profile suggestion email failed: {response.status_code} {response.text}")
        return False

    return True


@app.route("/dancers/<int:dancer_id>/suggest", methods=["POST"])
@app.route("/dancers/<int:dancer_id>/suggestions", methods=["POST"])
def suggest_dancer_update(dancer_id):
    suggestion_text = (
        request.form.get("suggestion_text", "").strip()
        or request.form.get("message", "").strip()
    )
    submitter_name = request.form.get("submitter_name", "").strip()
    submitter_role = request.form.get("submitter_role", "").strip()
    contact = request.form.get("contact", "").strip()
    source_url = request.form.get("source_url", "").strip()

    if not suggestion_text:
        flash("Add a suggestion before submitting.", "error")
        return redirect(url_for("dancer_profile_detail_by_id", dancer_id=dancer_id))

    profile_rows = fetch_all(
        """
        SELECT id
        FROM dancer_profiles
        WHERE id = :dancer_id
        LIMIT 1
        """,
        {"dancer_id": dancer_id},
    )

    if not profile_rows:
        flash("Dancer profile not found.", "error")
        return redirect(url_for("dancers"))

    execute_query(
        """
        INSERT INTO dancer_suggestions (
            dancer_profile_id,
            suggestion_text,
            submitter_name,
            submitter_role,
            contact,
            source_url,
            status,
            created_at
        )
        VALUES (
            :dancer_profile_id,
            :suggestion_text,
            :submitter_name,
            :submitter_role,
            :contact,
            :source_url,
            'Pending Review',
            :created_at
        )
        """,
        {
            "dancer_profile_id": dancer_id,
            "suggestion_text": suggestion_text,
            "submitter_name": submitter_name,
            "submitter_role": submitter_role,
            "contact": contact,
            "source_url": source_url,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        },
    )

    try:
        send_profile_suggestion_email(
            dancer_id=dancer_id,
            suggestion_text=suggestion_text,
            submitter_name=submitter_name,
            submitter_role=submitter_role,
            contact=contact,
            source_url=source_url,
        )
    except Exception as exc:
        print("Profile suggestion email failed:", exc)

    flash("Suggestion submitted for review.", "success")
    return redirect(url_for("dancer_profile_detail_by_id", dancer_id=dancer_id))



@app.route("/admin/dancer-profiles")
def admin_dancer_profiles():
    profiles = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        ORDER BY created_at DESC
        """
    )

    return render_template("admin_dancer_profiles.html", profiles=profiles)


@app.route("/admin/dancer-profiles/<int:dancer_id>/status", methods=["POST"])
def update_dancer_profile_status(dancer_id):
    new_status = normalize_people_profile_status(request.form.get("status", "").strip())

    allowed_statuses = {
        "Pending Review",
        "Approved",
        "Verified",
        "Community Supported",
        "Needs Verification",
        "Rejected",
        "Ghost Profile",
    }

    if new_status not in allowed_statuses:
        return redirect(url_for("admin_dancer_profiles"))

    execute_query(
        """
        UPDATE dancer_profiles
        SET status = :status
        WHERE id = :dancer_id
        """,
        {
            "status": new_status,
            "dancer_id": dancer_id,
        },
    )

    return redirect(url_for("admin_dancer_profiles"))


@app.route("/admin/dancer-feedback")
def admin_dancer_feedback():
    suggestions = fetch_all(
        """
        SELECT dancer_suggestions.*, dancer_profiles.dance_name
        FROM dancer_suggestions
        JOIN dancer_profiles ON dancer_suggestions.dancer_profile_id = dancer_profiles.id
        ORDER BY dancer_suggestions.created_at DESC
        """
    )

    flowers = fetch_all(
        """
        SELECT dancer_flowers.*, dancer_profiles.dance_name
        FROM dancer_flowers
        JOIN dancer_profiles ON dancer_flowers.dancer_profile_id = dancer_profiles.id
        ORDER BY dancer_flowers.created_at DESC
        """
    )

    return render_template(
        "admin_dancer_feedback.html",
        suggestions=suggestions,
        flowers=flowers,
    )


@app.route("/admin/dancer-suggestions/<int:suggestion_id>/status", methods=["POST"])
def update_dancer_suggestion_status(suggestion_id):
    new_status = normalize_people_profile_status(request.form.get("status", "").strip())

    if new_status not in {"Pending Review", "Approved", "Rejected"}:
        return redirect(url_for("admin_dancer_feedback"))

    execute_query(
        """
        UPDATE dancer_suggestions
        SET status = :status
        WHERE id = :suggestion_id
        """,
        {
            "status": new_status,
            "suggestion_id": suggestion_id,
        },
    )

    return redirect(url_for("admin_dancer_feedback"))


@app.route("/admin/dancer-flowers/<int:flower_id>/status", methods=["POST"])
def update_dancer_flower_status(flower_id):
    new_status = normalize_people_profile_status(request.form.get("status", "").strip())

    if new_status not in {"Pending Review", "Approved", "Rejected"}:
        return redirect(url_for("admin_dancer_feedback"))

    execute_query(
        """
        UPDATE dancer_flowers
        SET status = :status
        WHERE id = :flower_id
        """,
        {
            "status": new_status,
            "flower_id": flower_id,
        },
    )

    return redirect(url_for("admin_dancer_feedback"))



@app.route("/people/teams")
def teams():
    return render_template("teams.html")


@app.route("/battles")
def battles():
    approved_battles = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE submission_type = 'battle_result'
        AND review_status IN ('Verified', 'Community Supported')
        ORDER BY created_at DESC
        """
    )

    return render_template("battles.html", approved_battles=approved_battles)


@app.route("/awards")
def awards():
    approved_awards = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE submission_type = 'award_info'
        AND review_status IN ('Verified', 'Community Supported')
        ORDER BY created_at DESC
        """
    )

    return render_template("awards.html", approved_awards=approved_awards)


@app.route("/ledger-review")
@app.route("/verify")
def verify_claims():
    ensure_verification_tables()

    if "build_controversy_queue" in globals():
        submissions = build_controversy_queue()
    else:
        raw_submissions = fetch_all(
            """
            SELECT *
            FROM submissions
            WHERE needs_verification = 1
               OR review_status IN ('Needs Verification', 'Disputed')
               OR id IN (
                    SELECT DISTINCT submission_id
                    FROM verification_votes
               )
            ORDER BY created_at DESC
            """,
            {},
        )

        vote_counts = get_vote_counts_for_submissions(raw_submissions)
        submissions = []

        for submission in raw_submissions:
            counts = vote_counts.get(submission["id"], {"true": 0, "false": 0, "debatable": 0})
            true_count = int(counts.get("true") or 0)
            false_count = int(counts.get("false") or 0)
            debatable_count = int(counts.get("debatable") or 0)
            total_votes = true_count + false_count + debatable_count

            reasons = []
            score = 0

            if submission["review_status"] == "Disputed":
                reasons.append("Disputed")
                score += 100

            if debatable_count > 0:
                reasons.append("Debatable votes")
                score += 60 + debatable_count

            if true_count > 0 and false_count > 0 and abs(true_count - false_count) <= 1:
                reasons.append("Close True/False split")
                score += 50 + total_votes

            if int(submission["needs_verification"] or 0) == 1:
                # Keep explicit event/battle/award/claim flags, but do not flood with
                # imported dancer/move ghost records that have no votes yet.
                if submission["submission_type"] not in {"dancer_profile", "move_info"} or total_votes > 0:
                    reasons.append("Flagged for verification")
                    score += 25

            if not reasons:
                continue

            if total_votes == 0 and submission["submission_type"] in {"dancer_profile", "move_info"}:
                continue

            row = dict(submission)
            row["true_count"] = true_count
            row["false_count"] = false_count
            row["debatable_count"] = debatable_count
            row["total_votes"] = total_votes
            row["controversy_reason"] = ", ".join(dict.fromkeys(reasons))
            row["controversy_score"] = score
            submissions.append(row)

        submissions.sort(
            key=lambda item: (
                item.get("controversy_score") or 0,
                item.get("total_votes") or 0,
                item.get("created_at") or "",
            ),
            reverse=True,
        )

    return render_template(
        "verify_claims.html",
        submissions=submissions,
    )


@app.route("/verify/<int:submission_id>")
def verify_claim_detail(submission_id):
    submissions = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE id = :submission_id
        LIMIT 1
        """,
        {"submission_id": submission_id},
    )

    if not submissions:
        return redirect(url_for("verify_claims"))

    submission = submissions[0]
    vote_counts = get_vote_counts_for_submissions([submission])

    return render_template(
        "verify_claim_detail.html",
        submission=submission,
        counts=vote_counts.get(submission_id, {"true": 0, "false": 0, "debatable": 0}),
    )


@app.route("/verify/<int:submission_id>/vote", methods=["POST"])
def vote_on_claim(submission_id):
    vote_type = request.form.get("vote_type", "").strip()
    voter_name = request.form.get("voter_name", "").strip()
    voter_role = request.form.get("voter_role", "").strip()
    contact = request.form.get("contact", "").strip()
    source_url = request.form.get("source_url", "").strip()
    note = request.form.get("note", "").strip()

    if vote_type not in {"true", "false", "debatable"}:
        return redirect(url_for("verify_claims"))

    execute_query(
        """
        INSERT INTO verification_votes (
            submission_id,
            vote_type,
            voter_name,
            voter_role,
            contact,
            source_url,
            note,
            created_at
        )
        VALUES (
            :submission_id,
            :vote_type,
            :voter_name,
            :voter_role,
            :contact,
            :source_url,
            :note,
            :created_at
        )
        """,
        {
            "submission_id": submission_id,
            "vote_type": vote_type,
            "voter_name": voter_name,
            "voter_role": voter_role,
            "contact": contact,
            "source_url": source_url,
            "note": note,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        },
    )

    return redirect(url_for("verify_claim_detail", submission_id=submission_id))



# --- Temporary admin-only gates for unfinished public sections ---
@app.before_request
def gate_unfinished_public_sections():
    gated_paths = {
        "/ask",
        "/battles",
        "/awards",
    }

    if request.path in gated_paths and not current_user_is_admin():
        return redirect(url_for("home"))


@app.route("/ask")
@app.route("/ask", methods=["GET", "POST"])
def ask_archive():
    ensure_phase2_ledger_tables()

    if request.method == "POST":
        return ask_ledger_search_phase3a()

    conversations = []
    user = current_user()
    is_admin = bool(session.get("admin_logged_in"))

    if user or is_admin:
        try:
            conversations = fetch_all(
                """
                SELECT *
                FROM ask_conversations
                ORDER BY updated_at DESC, created_at DESC, id DESC
                LIMIT 12
                """,
                {},
            )
        except Exception:
            conversations = []

    return render_template(
        "ask_archive.html",
        recent_ask_conversations=conversations,
    )



@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    error = ""
    next_url = request.args.get("next") or url_for("admin_submissions")

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        next_url = request.form.get("next_url") or url_for("admin_submissions")

        if check_admin_login(username, password):
            session["admin_logged_in"] = True
            session["admin_username"] = username
            return redirect(next_url)

        error = "That login did not work. Check the admin username and password."

    return render_template("admin_login.html", error=error, next_url=next_url)


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


@app.route("/admin/submissions")
def admin_submissions():
    submissions = fetch_all(
        """
        SELECT *
        FROM submissions
        ORDER BY created_at DESC
        """
    )

    return render_template("admin_submissions.html", submissions=submissions)


@app.route("/admin/submissions/<int:submission_id>/status", methods=["POST"])
def update_submission_status(submission_id):
    new_status = request.form.get("review_status", "").strip()

    allowed_statuses = {
        "Pending Review",
        "Needs Verification",
        "Community Supported",
        "Verified",
        "Disputed",
        "Rejected",
    }

    if new_status not in allowed_statuses:
        return redirect(url_for("admin_submissions"))

    execute_query(
        """
        UPDATE submissions
        SET review_status = :review_status
        WHERE id = :submission_id
        """,
        {
            "review_status": new_status,
            "submission_id": submission_id,
        },
    )

    return redirect(url_for("admin_submissions"))



def ensure_portal_tables():
    dialect = engine.dialect.name

    if dialect == "postgresql":
        request_id = "id SERIAL PRIMARY KEY"
    else:
        request_id = "id INTEGER PRIMARY KEY AUTOINCREMENT"

    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS role_requests (
                    {request_id},
                    user_id INTEGER NOT NULL,
                    requested_role TEXT NOT NULL,
                    reason TEXT,
                    status TEXT DEFAULT 'Pending Review',
                    created_at TEXT NOT NULL
                )
                """
            )
        )

        if dialect == "postgresql":
            conn.execute(text("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS contributor_user_id INTEGER"))
            conn.execute(text("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS anonymous_submission INTEGER DEFAULT 0"))
        else:
            existing_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(submissions)")).fetchall()
            }

            if "contributor_user_id" not in existing_columns:
                conn.execute(text("ALTER TABLE submissions ADD COLUMN contributor_user_id INTEGER"))

            if "anonymous_submission" not in existing_columns:
                conn.execute(text("ALTER TABLE submissions ADD COLUMN anonymous_submission INTEGER DEFAULT 0"))


@app.context_processor
def inject_logged_in_user():
    return {"logged_in_user": current_user()}


def get_contribution_points(user_id):
    submission_count = fetch_all(
        """
        SELECT COUNT(*) AS total
        FROM submissions
        WHERE contributor_user_id = :user_id
        """,
        {"user_id": user_id},
    )[0]["total"]

    profile_count = fetch_all(
        """
        SELECT COUNT(*) AS total
        FROM dancer_profiles
        WHERE user_id = :user_id
        """,
        {"user_id": user_id},
    )[0]["total"]

    return {
        "submission_count": submission_count,
        "profile_count": profile_count,
        "points": (submission_count * 5) + (profile_count * 10),
    }


def create_role_request(user_id, requested_role, reason):
    existing = fetch_all(
        """
        SELECT id
        FROM role_requests
        WHERE user_id = :user_id
        AND requested_role = :requested_role
        AND status = 'Pending Review'
        LIMIT 1
        """,
        {
            "user_id": user_id,
            "requested_role": requested_role,
        },
    )

    if existing:
        return

    execute_query(
        """
        INSERT INTO role_requests (
            user_id,
            requested_role,
            reason,
            status,
            created_at
        )
        VALUES (
            :user_id,
            :requested_role,
            :reason,
            :status,
            :created_at
        )
        """,
        {
            "user_id": user_id,
            "requested_role": requested_role,
            "reason": reason,
            "status": "Pending Review",
            "created_at": datetime.now().isoformat(timespec="seconds"),
        },
    )




init_db()
ensure_dancer_tables()
ensure_portal_tables()






RESERVED_PUBLIC_SLUGS = {
    "admin",
    "account",
    "ask",
    "awards",
    "battles",
    "contributor",
    "dancer",
    "dancers",
    "event",
    "event-affiliates",
    "events",
    "litefeet-music",
    "music",
    "people",
    "producers",
    "releases",
    "robots.txt",
    "sitemap.xml",
    "static",
    "submit",
    "teams",
    "verify",
}


def is_reserved_public_slug(value):
    return (value or "").strip().lower() in RESERVED_PUBLIC_SLUGS


@app.route("/<organizer_slug>")
def organizer_detail(organizer_slug):
    if is_reserved_public_slug(organizer_slug):
        abort(404)

    blocked_slugs = {
        "admin",
        "account",
        "ask",
        "events",
        "people",
        "dancers",
        "producers",
        "battles",
        "awards",
        "verify",
        "about",
        "submit",
        "static",
        "contributor",
        "eventaffiliates",
    }

    if organizer_slug.lower() in blocked_slugs:
        return redirect(url_for("home"))

    all_events = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE submission_type = 'event'
        AND review_status IN ('Verified', 'Community Supported')
        ORDER BY created_at DESC
        """
    )

    organizer_events = []

    for event in all_events:
        organizer_name = event_organizer_name(event)

        if normalize_public_slug(organizer_name) == normalize_public_slug(organizer_slug):
            organizer_events.append(event)

    if not organizer_events:
        return redirect(url_for("events"))

    organizer_name = event_organizer_name(organizer_events[0])

    return render_template(
        "organizer_detail.html",
        organizer_name=organizer_name,
        organizer_slug=make_public_slug(organizer_name),
        organizer_events=organizer_events,
    )


@app.route("/<organizer_slug>/<event_slug>")
def organizer_event_detail(organizer_slug, event_slug):
    if is_reserved_public_slug(organizer_slug):
        abort(404)

    all_events = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE submission_type = 'event'
        AND review_status IN ('Verified', 'Community Supported')
        ORDER BY created_at DESC
        """
    )

    for event in all_events:
        organizer_match = normalize_public_slug(event_organizer_name(event)) == normalize_public_slug(organizer_slug)
        event_match = normalize_public_slug(event["title"]) == normalize_public_slug(event_slug)

        if organizer_match and event_match:
            return render_template("event_detail.html", event=event)

    return redirect(url_for("events"))



def ensure_profile_enrichment_columns():
    new_columns = {
        "aliases": "TEXT",
        "era": "TEXT",
        "style_notes": "TEXT",
        "signature_moves": "TEXT",
        "battle_history": "TEXT",
        "legacy_notes": "TEXT",
        "private_notes": "TEXT",
        "csv_source_note": "TEXT",
        "updated_from_csv_at": "TEXT",
    }

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            for column_name, column_type in new_columns.items():
                conn.execute(
                    text(f"ALTER TABLE dancer_profiles ADD COLUMN IF NOT EXISTS {column_name} {column_type}")
                )
        else:
            existing_columns = {
                row[1]
                for row in conn.execute(text("PRAGMA table_info(dancer_profiles)")).fetchall()
            }

            for column_name, column_type in new_columns.items():
                if column_name not in existing_columns:
                    conn.execute(
                        text(f"ALTER TABLE dancer_profiles ADD COLUMN {column_name} {column_type}")
                    )


def ensure_profile_claim_columns():
    dialect = engine.dialect.name

    with engine.begin() as conn:
        if dialect == "postgresql":
            conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN IF NOT EXISTS recent_battle TEXT"))
            conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN IF NOT EXISTS claimed_at TEXT"))
        else:
            existing_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(dancer_profiles)")).fetchall()
            }

            if "recent_battle" not in existing_columns:
                conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN recent_battle TEXT"))

            if "claimed_at" not in existing_columns:
                conn.execute(text("ALTER TABLE dancer_profiles ADD COLUMN claimed_at TEXT"))


def get_profile_by_slug(profile_slug):
    ensure_person_role_columns()
    ensure_profile_slug_column()
    ensure_profile_claim_columns()

    profiles = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE profile_slug = :profile_slug
        LIMIT 1
        """,
        {"profile_slug": profile_slug},
    )

    return profiles[0] if profiles else None


@app.route("/profiles/<profile_slug>/claim", methods=["GET", "POST"])
@app.route("/dancers/<profile_slug>/claim", methods=["GET", "POST"])
def claim_profile(profile_slug):
    profile = get_profile_by_slug(profile_slug)

    if not profile:
        return redirect(url_for("dancers"))

    user = current_user()
    error = ""

    if request.method == "POST":
        display_name = request.form.get("display_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "").strip()

        profile_name = request.form.get("dance_name", "").strip()
        team_affiliation = request.form.get("team_affiliation", "").strip()
        borough_scene = request.form.get("borough_scene", "").strip()
        recent_battle = request.form.get("recent_battle", "").strip()
        role_tags = request.form.get("role_tags", "").strip()

        if not user:
            if not email or not password:
                error = "Create an account or log in before claiming this profile."
            else:
                existing_users = fetch_all(
                    """
                    SELECT *
                    FROM archive_users
                    WHERE lower(email) = lower(:email)
                    LIMIT 1
                    """,
                    {"email": email},
                )

                if existing_users:
                    existing_user = existing_users[0]

                    if not check_password_hash(existing_user["password_hash"], password):
                        error = "That email already exists. Use the correct password or log in first."
                    else:
                        session["user_id"] = existing_user["id"]
                        user = existing_user
                else:
                    execute_query(
                        """
                        INSERT INTO archive_users (
                            display_name,
                            email,
                            password_hash,
                            role,
                            organization_name,
                            created_at
                        )
                        VALUES (
                            :display_name,
                            :email,
                            :password_hash,
                            :role,
                            :organization_name,
                            :created_at
                        )
                        """,
                        {
                            "display_name": display_name or profile_name or profile["dance_name"],
                            "email": email,
                            "password_hash": generate_password_hash(password),
                            "role": "contributor",
                            "organization_name": "",
                            "created_at": datetime.now().isoformat(timespec="seconds"),
                        },
                    )

                    new_user = fetch_all(
                        """
                        SELECT *
                        FROM archive_users
                        WHERE lower(email) = lower(:email)
                        LIMIT 1
                        """,
                        {"email": email},
                    )[0]

                    session["user_id"] = new_user["id"]
                    user = new_user

        if user and not error:
            final_name = profile_name or profile["dance_name"]
            final_slug = unique_profile_slug(final_name, profile["id"])

            execute_query(
                """
                UPDATE dancer_profiles
                SET user_id = :user_id,
                    dance_name = :dance_name,
                    profile_slug = :profile_slug,
                    team_affiliation = :team_affiliation,
                    borough_scene = :borough_scene,
                    recent_battle = :recent_battle,
                    role_tags = :role_tags,
                    status = :status,
                    claimed_at = :claimed_at
                WHERE id = :profile_id
                """,
                {
                    "user_id": user["id"],
                    "dance_name": final_name,
                    "profile_slug": final_slug,
                    "team_affiliation": team_affiliation,
                    "borough_scene": borough_scene,
                    "recent_battle": recent_battle,
                    "role_tags": role_tags or profile["role_tags"] or "Dancer",
                    "status": "Pending Review",
                    "claimed_at": datetime.now().isoformat(timespec="seconds"),
                    "profile_id": profile["id"],
                },
            )

            updated_profile = fetch_all(
                """
                SELECT *
                FROM dancer_profiles
                WHERE id = :profile_id
                LIMIT 1
                """,
                {"profile_id": profile["id"]},
            )[0]

            return redirect(profile_url(updated_profile))

    return render_template(
        "profile_claim.html",
        profile=profile,
        user=user,
        error=error,
    )


def format_ledger_date(value):
    if not value:
        return ""

    raw = str(value).strip()

    formats = [
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%y",
    ]

    for fmt in formats:
        try:
            parsed = datetime.strptime(raw[:19], fmt)
            return parsed.strftime("%A, %d %B, %Y")
        except ValueError:
            continue

    return raw




def parse_ledger_date_value(value):
    if not value:
        return None

    value = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y"):
        try:
            return datetime.strptime(value[:19], fmt).date()
        except ValueError:
            continue

    return None


@app.template_filter("music_release_date")
def music_release_date_filter(value):
    date_value = parse_ledger_date_value(value)
    if not date_value:
        return "Unknown"

    today = datetime.now().date()
    days_old = (today - date_value).days

    # Last two weeks gets weekday.
    if 0 <= days_old <= 14:
        return date_value.strftime("%A, %B %-d, %Y")

    # Older dates stay cleaner.
    return date_value.strftime("%B %-d, %Y")


@app.template_filter("ledger_date")
def ledger_date_filter(value):
    return format_ledger_date(value)


def normalize_profile_match_name(value):
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def profile_has_enrichment(profile):
    fields = [
        "team_affiliation",
        "borough_scene",
        "era",
        "style_notes",
        "signature_moves",
        "battle_history",
        "legacy_notes",
    ]

    return any((profile.get(field) or "").strip() for field in fields)


def find_similar_profiles(profile):
    if not profile:
        return []

    current_id = profile.get("id")
    current_name = profile.get("dance_name", "")
    current_key = normalize_profile_match_name(current_name)

    if not current_key:
        return []

    rows = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE id != :current_id
        ORDER BY lower(dance_name) ASC
        """,
        {"current_id": current_id},
    )

    matches = []

    for row in rows:
        row_key = normalize_profile_match_name(row.get("dance_name", ""))

        if not row_key:
            continue

        if current_key == row_key:
            matches.append(row)
            continue

        if current_key in row_key or row_key in current_key:
            matches.append(row)
            continue

    return matches[:8]


def merge_profile_text(primary, duplicate, field):
    primary_value = (primary.get(field) or "").strip()
    duplicate_value = (duplicate.get(field) or "").strip()

    if not duplicate_value:
        return primary_value

    if not primary_value:
        return duplicate_value

    if duplicate_value.lower() in primary_value.lower():
        return primary_value

    return primary_value + "\\n\\n" + duplicate_value


def merge_profile_roles(primary_roles, duplicate_roles):
    roles = []

    for role_set in [primary_roles, duplicate_roles]:
        for role in (role_set or "").replace("|", ",").split(","):
            role = role.strip()
            if role and role not in roles:
                roles.append(role)

    return ", ".join(roles)


@app.route("/admin/people/<int:primary_id>/merge/<int:duplicate_id>", methods=["POST"])
def admin_merge_people(primary_id, duplicate_id):
    ensure_person_role_columns()
    ensure_profile_enrichment_columns()

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login"))

    primary = fetch_one(
        "SELECT * FROM dancer_profiles WHERE id = :id",
        {"id": primary_id},
    )

    duplicate = fetch_one(
        "SELECT * FROM dancer_profiles WHERE id = :id",
        {"id": duplicate_id},
    )

    if not primary or not duplicate:
        return redirect(url_for("dancers"))

    merge_fields = [
        "aliases",
        "team_affiliation",
        "borough_scene",
        "era",
        "style_notes",
        "signature_moves",
        "battle_history",
        "bio",
        "legacy_notes",
        "source_url",
        "csv_source_note",
    ]

    values = {
        "id": primary_id,
        "role_tags": merge_profile_roles(primary.get("role_tags"), duplicate.get("role_tags")),
    }

    for field in merge_fields:
        values[field] = merge_profile_text(primary, duplicate, field)

    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE dancer_profiles
                SET aliases = :aliases,
                    team_affiliation = :team_affiliation,
                    borough_scene = :borough_scene,
                    era = :era,
                    style_notes = :style_notes,
                    signature_moves = :signature_moves,
                    battle_history = :battle_history,
                    bio = :bio,
                    legacy_notes = :legacy_notes,
                    source_url = :source_url,
                    csv_source_note = :csv_source_note,
                    role_tags = :role_tags
                WHERE id = :id
                """
            ),
            values,
        )

        conn.execute(
            text("DELETE FROM dancer_profiles WHERE id = :duplicate_id"),
            {"duplicate_id": duplicate_id},
        )

    return redirect(profile_url(primary))


@app.context_processor


# --- Global fetch_one fallback hotfix ---
# Some newer routes/context processors expect fetch_one.
# Keep it globally available and safe so one missing helper does not crash public pages.
def fetch_one(query, params=None):
    try:
        rows = fetch_all(query, params or {})
        return rows[0] if rows else None
    except Exception as exc:
        print(f"fetch_one fallback failed: {exc}")
        return None

def inject_nav_account_context():
    user = current_user()

    claimed_profile = None

    if user:
        claimed_profile = fetch_one(
            """
            SELECT *
            FROM dancer_profiles
            WHERE user_id = :user_id
            ORDER BY id DESC
            LIMIT 1
            """,
            {"user_id": user["id"]},
        )

    return {
        "nav_current_user": user,
        "nav_claimed_profile": claimed_profile,
        "nav_is_admin": bool(session.get("admin_logged_in")),
        "nav_anonymous_mode": bool(session.get("anonymous_mode")),
    }


@app.route("/account")
def account_home():
    user = current_user()

    if not user and not session.get("admin_logged_in"):
        return redirect(url_for("account_login"))

    claimed_profile = None
    contributions = []

    if user:
        claimed_profile = fetch_one(
            """
            SELECT *
            FROM dancer_profiles
            WHERE user_id = :user_id
            ORDER BY id DESC
            LIMIT 1
            """,
            {"user_id": user["id"]},
        )

        contributions = fetch_all(
            """
            SELECT *
            FROM submissions
            WHERE lower(contact) = lower(:email)
               OR lower(submitter_name) = lower(:display_name)
            ORDER BY created_at DESC
            LIMIT 50
            """,
            {
                "email": user.get("email", ""),
                "display_name": user.get("display_name", ""),
            },
        )

    if session.get("admin_logged_in") and not contributions:
        contributions = fetch_all(
            """
            SELECT *
            FROM submissions
            ORDER BY created_at DESC
            LIMIT 50
            """
        )

    return render_template(
        "account_home.html",
        user=user,
        claimed_profile=claimed_profile,
        contributions=contributions,
        anonymous_mode=bool(session.get("anonymous_mode")),
        is_admin=bool(session.get("admin_logged_in")),
    )


@app.route("/account/anonymous-mode", methods=["POST"])
def toggle_anonymous_mode():
    session["anonymous_mode"] = not bool(session.get("anonymous_mode"))
    return redirect(request.referrer or url_for("account_home"))








def extract_embed_src(value):
    value = (value or "").strip()

    if not value:
        return ""

    # If they paste a full iframe embed code, keep only the iframe src.
    match = re.search(r'''src=["']([^"']+)["']''', value)
    if match:
        return match.group(1).strip()

    # If they paste a normal URL, keep the URL.
    if value.startswith("http://") or value.startswith("https://"):
        return value

    return ""


def ensure_media_embed_column():
    ensure_media_items_table()

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE media_items ADD COLUMN IF NOT EXISTS embed_url TEXT"))
        else:
            cols = conn.execute(text("PRAGMA table_info(media_items)")).fetchall()
            existing = {col[1] for col in cols}
            if "embed_url" not in existing:
                conn.execute(text("ALTER TABLE media_items ADD COLUMN embed_url TEXT"))


def normalize_music_text(value):
    value = (value or "").lower().strip()
    value = value.replace("&", "and")
    value = re.sub(r"\\b(feat|ft|featuring)\\b\\.?"," ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    value = re.sub(r"\\s+", " ", value).strip()
    return value


def music_release_key(title, artist_or_creator):
    title_key = normalize_music_text(title)
    artist_key = normalize_music_text(artist_or_creator)
    return f"{artist_key}::{title_key}".strip(":")


def ensure_media_release_key_column():
    ensure_media_items_table()

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE media_items ADD COLUMN IF NOT EXISTS canonical_release_key TEXT"))
        else:
            cols = conn.execute(text("PRAGMA table_info(media_items)")).fetchall()
            existing = {col[1] for col in cols}
            if "canonical_release_key" not in existing:
                conn.execute(text("ALTER TABLE media_items ADD COLUMN canonical_release_key TEXT"))








def fetch_public_page_html(url):
    url = (url or "").strip()

    if not url.startswith(("http://", "https://")):
        return ""

    try:
        request_obj = Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 LiteFeetLedgerBot/1.0"
            },
        )

        with urlopen(request_obj, timeout=8) as response:
            content_type = response.headers.get("Content-Type", "")

            if "text/html" not in content_type and "application/xhtml" not in content_type:
                return ""

            raw = response.read(800000)

        return raw.decode("utf-8", errors="ignore")
    except Exception:
        return ""


def extract_meta_content(html, property_name):
    if not html:
        return ""

    patterns = [
        rf'<meta[^>]+property=["\\\']{re.escape(property_name)}["\\\'][^>]+content=["\\\']([^"\\\']+)["\\\']',
        rf'<meta[^>]+content=["\\\']([^"\\\']+)["\\\'][^>]+property=["\\\']{re.escape(property_name)}["\\\']',
        rf'<meta[^>]+name=["\\\']{re.escape(property_name)}["\\\'][^>]+content=["\\\']([^"\\\']+)["\\\']',
        rf'<meta[^>]+content=["\\\']([^"\\\']+)["\\\'][^>]+name=["\\\']{re.escape(property_name)}["\\\']',
    ]

    for pattern in patterns:
        match = re.search(pattern, html, flags=re.I | re.S)
        if match:
            return unescape(match.group(1)).strip()

    return ""


def extract_page_title(html):
    value = extract_meta_content(html, "og:title")

    if value:
        return value

    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", flags=re.I | re.S)

    if match:
        return unescape(re.sub(r"\s+", " ", match.group(1))).strip()

    return ""


def clean_imported_track_title(value):
    value = unescape(value or "").strip()
    value = re.sub(r"\s+", " ", value).strip()

    if not value:
        return ""

    junk_values = {
        "play",
        "pause",
        "copy link",
        "embed",
        "save to library",
        "share",
        "shuffle",
        "repeat",
    }

    if value.lower() in junk_values:
        return ""

    if len(value) > 140:
        return ""

    return value


def extract_possible_track_titles(html):
    if not html:
        return []

    candidates = []

    # Pull repeated JSON-ish titles from modern web apps.
    for match in re.finditer(r'"title"\s*:\s*"([^"]{2,140})"', html):
        candidates.append(match.group(1))

    for match in re.finditer(r'"name"\s*:\s*"([^"]{2,140})"', html):
        candidates.append(match.group(1))

    # Pull aria-labels that sometimes contain track names.
    for match in re.finditer(r'aria-label=["\\\']([^"\\\']{2,140})["\\\']', html):
        candidates.append(match.group(1))

    cleaned = []
    seen = set()

    for candidate in candidates:
        value = clean_imported_track_title(candidate)
        key = normalize_music_text(value)

        if not value or not key:
            continue

        if key in seen:
            continue

        # Avoid importing the whole page title as a track too often.
        if key in {"home", "library", "login", "sign up"}:
            continue

        seen.add(key)
        cleaned.append(value)

    return cleaned[:40]


def infer_project_title_from_link(url, html):
    title = extract_page_title(html)

    if title:
        # Clean common suffixes but keep actual project wording.
        title = re.sub(r"\s+[-|]\s+(Untitled|SoundCloud|Spotify|Apple Music|YouTube).*$", "", title, flags=re.I).strip()
        return title

    parsed = urlparse(url or "")
    slug = parsed.path.rstrip("/").split("/")[-1]
    slug = re.sub(r"[-_]+", " ", slug).strip()

    return slug.title() if slug else "Untitled Project"


def fetch_music_link_metadata(url):
    platform = detect_media_platform(url)

    # YouTube pages contain a lot of interface text like Like, Dislike, Save,
    # comments, recommendations, and generic site descriptions.
    # Do not use the generic scraper for YouTube.
    if platform == "YouTube":
        return fetch_youtube_metadata(url)

    html = fetch_public_page_html(url)
    if not html:
        return {
            "title": "",
            "artist_or_creator": "",
            "platform": platform or detect_media_platform(url),
            "url": url,
            "description": "",
            "tracks": [],
        }

    title = infer_project_title_from_link(url, html)
    description = (
        extract_meta_content(html, "og:description")
        or extract_meta_content(html, "description")
        or ""
    )

    return {
        "title": title,
        "artist_or_creator": "",
        "platform": platform or detect_media_platform(url),
        "url": url,
        "description": description,
        "tracks": extract_possible_track_titles(html),
    }

def ensure_music_projects_table():
    ensure_media_items_table()

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS music_projects (
                        id SERIAL PRIMARY KEY,
                        title TEXT NOT NULL,
                        artist_or_creator TEXT,
                        url TEXT,
                        platform TEXT,
                        release_date TEXT,
                        description TEXT,
                        status TEXT DEFAULT 'Published',
                        created_at TEXT
                    )
                    """
                )
            )

            conn.execute(text("ALTER TABLE media_items ADD COLUMN IF NOT EXISTS music_project_id INTEGER"))
            conn.execute(text("ALTER TABLE media_items ADD COLUMN IF NOT EXISTS track_number INTEGER"))
            conn.execute(text("ALTER TABLE media_items ADD COLUMN IF NOT EXISTS playable_url TEXT"))
        else:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS music_projects (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title TEXT NOT NULL,
                        artist_or_creator TEXT,
                        url TEXT,
                        platform TEXT,
                        release_date TEXT,
                        description TEXT,
                        status TEXT DEFAULT 'Published',
                        created_at TEXT
                    )
                    """
                )
            )

            cols = conn.execute(text("PRAGMA table_info(media_items)")).fetchall()
            existing = {col[1] for col in cols}

            if "music_project_id" not in existing:
                conn.execute(text("ALTER TABLE media_items ADD COLUMN music_project_id INTEGER"))
            if "track_number" not in existing:
                conn.execute(text("ALTER TABLE media_items ADD COLUMN track_number INTEGER"))
            if "playable_url" not in existing:
                conn.execute(text("ALTER TABLE media_items ADD COLUMN playable_url TEXT"))


def parse_project_tracklist(tracklist):
    tracks = []

    for raw_line in (tracklist or "").splitlines():
        line = raw_line.strip()

        if not line:
            continue

        line = re.sub(r"^\s*\d+[\.\)]\s*", "", line).strip()
        line = re.sub(r"\s+", " ", line).strip()

        if line:
            tracks.append(line)

    return tracks


def ensure_music_feedback_table():
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS music_feedback (
                        id SERIAL PRIMARY KEY,
                        media_item_id INTEGER NOT NULL,
                        rating INTEGER,
                        would_lab INTEGER DEFAULT 0,
                        would_shoot_video INTEGER DEFAULT 0,
                        would_battle INTEGER DEFAULT 0,
                        feedback TEXT,
                        submitter_name TEXT,
                        voter_key TEXT,
                        created_at TEXT
                    )
                    """
                )
            )
            conn.execute(text("ALTER TABLE music_feedback ADD COLUMN IF NOT EXISTS voter_key TEXT"))
            conn.execute(text("ALTER TABLE music_feedback ADD COLUMN IF NOT EXISTS would_lab INTEGER DEFAULT 0"))
            conn.execute(text("ALTER TABLE music_feedback ADD COLUMN IF NOT EXISTS would_shoot_video INTEGER DEFAULT 0"))
            conn.execute(text("ALTER TABLE music_feedback ADD COLUMN IF NOT EXISTS would_battle INTEGER DEFAULT 0"))
        else:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS music_feedback (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        media_item_id INTEGER NOT NULL,
                        rating INTEGER,
                        would_lab INTEGER DEFAULT 0,
                        would_shoot_video INTEGER DEFAULT 0,
                        would_battle INTEGER DEFAULT 0,
                        feedback TEXT,
                        submitter_name TEXT,
                        voter_key TEXT,
                        created_at TEXT
                    )
                    """
                )
            )
            cols = conn.execute(text("PRAGMA table_info(music_feedback)")).fetchall()
            existing = {col[1] for col in cols}

            if "voter_key" not in existing:
                conn.execute(text("ALTER TABLE music_feedback ADD COLUMN voter_key TEXT"))
            if "would_lab" not in existing:
                conn.execute(text("ALTER TABLE music_feedback ADD COLUMN would_lab INTEGER DEFAULT 0"))
            if "would_shoot_video" not in existing:
                conn.execute(text("ALTER TABLE music_feedback ADD COLUMN would_shoot_video INTEGER DEFAULT 0"))
            if "would_battle" not in existing:
                conn.execute(text("ALTER TABLE music_feedback ADD COLUMN would_battle INTEGER DEFAULT 0"))


def music_voter_key():
    user = current_user()

    if user:
        return "user:" + str(user.get("id") or user.get("email") or user.get("display_name"))

    if not session.get("music_voter_key"):
        session["music_voter_key"] = "session:" + secrets.token_urlsafe(16)

    return session["music_voter_key"]






def ensure_music_play_count_columns():
    ensure_media_items_table()

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE media_items ADD COLUMN IF NOT EXISTS play_count INTEGER DEFAULT 0"))
            conn.execute(text("ALTER TABLE media_items ADD COLUMN IF NOT EXISTS last_played_at TEXT"))
        else:
            cols = conn.execute(text("PRAGMA table_info(media_items)")).fetchall()
            existing = {col[1] for col in cols}

            if "play_count" not in existing:
                conn.execute(text("ALTER TABLE media_items ADD COLUMN play_count INTEGER DEFAULT 0"))

            if "last_played_at" not in existing:
                conn.execute(text("ALTER TABLE media_items ADD COLUMN last_played_at TEXT"))


def ensure_music_release_status_columns():
    ensure_media_items_table()
    ensure_music_projects_table()

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE media_items ADD COLUMN IF NOT EXISTS release_stage TEXT DEFAULT 'released'"))
            conn.execute(text("ALTER TABLE music_projects ADD COLUMN IF NOT EXISTS release_stage TEXT DEFAULT 'released'"))
        else:
            media_cols = conn.execute(text("PRAGMA table_info(media_items)")).fetchall()
            media_existing = {col[1] for col in media_cols}

            if "release_stage" not in media_existing:
                conn.execute(text("ALTER TABLE media_items ADD COLUMN release_stage TEXT DEFAULT 'released'"))

            project_cols = conn.execute(text("PRAGMA table_info(music_projects)")).fetchall()
            project_existing = {col[1] for col in project_cols}

            if "release_stage" not in project_existing:
                conn.execute(text("ALTER TABLE music_projects ADD COLUMN release_stage TEXT DEFAULT 'released'"))


def music_period_cutoff(period):
    today = datetime.now()

    if period == "all":
        return None
    if period == "week":
        return today - timedelta(days=7)
    if period == "30":
        return today - timedelta(days=30)
    if period == "60":
        return today - timedelta(days=60)
    if period == "6months":
        return today - timedelta(days=183)
    if period == "year":
        return today - timedelta(days=365)

    return today - timedelta(days=30)




@app.route("/releases/submit", methods=["GET", "POST"])
def submit_music_release():
    return redirect(url_for("submit_music_project"))

    user = current_user()

    if not user and not session.get("admin_logged_in"):
        return redirect(url_for("account_login", next=request.path))

    ensure_media_items_table()
    ensure_media_release_key_column()
    ensure_media_embed_column()

    error = ""

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        artist_or_creator = request.form.get("artist_or_creator", "").strip()
        url = request.form.get("url", "").strip()
        release_date = request.form.get("release_date", "").strip()
        description = request.form.get("description", "").strip()

        if not title or not artist_or_creator or not release_date:
            error = "Title, producer/artist, and release date are required. The link is optional."
        else:
            try:
                parsed_release_date = datetime.strptime(release_date, "%Y-%m-%d").date()
                today = datetime.now().date()

                if parsed_release_date > today:
                    error = "Release date cannot be in the future."
            except ValueError:
                error = "Use a valid release date."

        if not error:
            canonical_release_key = music_release_key(title, artist_or_creator)
            platform = metadata.get("platform") or detect_media_platform(source_url) if source_url else "No Link Yet"

            existing_releases = fetch_all(
                """
                SELECT id, title, artist_or_creator, canonical_release_key
                FROM media_items
                WHERE media_type = 'music_release'
                """
            )

            duplicate = None
            for release in existing_releases:
                existing_key = release.get("canonical_release_key") or music_release_key(
                    release.get("title"),
                    release.get("artist_or_creator"),
                )

                if existing_key == canonical_release_key:
                    duplicate = release
                    break

            if duplicate:
                return redirect(url_for("litefeet_music", duplicate="1"))

            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO media_items (
                            media_type,
                            title,
                            artist_or_creator,
                            url,
                            platform,
                            release_date,
                            event_name,
                            description,
                            status,
                            canonical_release_key,
                            embed_url,
                            created_at
                        )
                        VALUES (
                            'music_release',
                            :title,
                            :artist_or_creator,
                            :url,
                            :platform,
                            :release_date,
                            '',
                            :description,
                            'Published',
                            :canonical_release_key,
                            :embed_url,
                            :created_at
                        )
                        """
                    ),
                    {
                        "title": title,
                        "artist_or_creator": artist_or_creator,
                        "url": url,
                        "platform": platform,
                        "release_date": release_date,
                        "description": description,
                        "canonical_release_key": canonical_release_key,
                        "embed_url": "",
                        "created_at": datetime.now().isoformat(timespec="seconds"),
                    },
                )

            return redirect(url_for("litefeet_music"))

    return render_template("submit_music_release.html", error=error)






@app.route("/litefeet-music/projects/preview", methods=["POST"])
def preview_music_project():
    ensure_music_projects_table()

    url = request.form.get("url", "").strip()
    embed_code = request.form.get("embed_code", "").strip()
    embed_url = extract_embed_src(embed_code)
    source_url = url or embed_url

    if not source_url:
        return redirect(url_for("submit_music_project", error="source_required"))

    metadata = fetch_music_link_metadata(source_url)
    pulled_tracks = metadata.get("tracks", []) or []

    return render_template(
        "submit_music_project.html",
        error="",
        preview_mode=True,
        pulled_from_link=True,
        title=metadata.get("title", ""),
        artist_or_creator="",
        url=source_url,
        embed_code=embed_code,
        release_date="",
        description=metadata.get("description", ""),
        tracklist="\n".join(pulled_tracks),
        platform=metadata.get("platform", ""),
    )


@app.route("/litefeet-music/projects/submit", methods=["GET", "POST"])
def submit_music_project():
    user = current_user()

    if not user and not session.get("admin_logged_in"):
        return redirect(url_for("account_login", next=request.path))

    ensure_music_projects_table()
    ensure_media_release_key_column()
    ensure_music_release_status_columns()

    error = ""

    if request.method == "POST":
        submission_type = request.form.get("submission_type", "single").strip() or "single"
        title = request.form.get("title", "").strip()
        artist_or_creator = request.form.get("artist_or_creator", "").strip()
        url = request.form.get("url", "").strip()
        embed_code = request.form.get("embed_code", "").strip()
        embed_url = extract_embed_src(embed_code)
        source_url = url or embed_url
        playable_url = request.form.get("playable_url", "").strip()
        release_stage = request.form.get("release_stage", "released").strip() or "released"
        release_date = request.form.get("release_date", "").strip()
        description = request.form.get("description", "").strip()
        tracklist = request.form.get("tracklist", "").strip()

        metadata = fetch_music_link_metadata(source_url) if source_url else {}
        tracks = parse_project_tracklist(tracklist)

        if not tracks and metadata.get("tracks"):
            tracks = [] if detect_media_platform(source_url) == "YouTube" else metadata.get("tracks", [])

        if not title and metadata.get("title"):
            title = metadata.get("title", "")

        if not description and metadata.get("description"):
            description = metadata.get("description", "")

        if not source_url and not title and not tracks:
            error = "Add a music link, embed link, title, or tracklist so the Ledger has something to save."
        elif release_date:
            try:
                parsed_release_date = datetime.strptime(release_date, "%Y-%m-%d").date()
                if parsed_release_date > datetime.now().date() and release_stage == "released":
                    error = "Future dates should be marked as Preview or Coming Soon."
            except ValueError:
                error = "Use a valid release date."

        if not error:
            platform = metadata.get("platform") or detect_media_platform(source_url) if source_url else "No Link Yet"
            now_value = datetime.now().isoformat(timespec="seconds")

            if not title:
                if tracks:
                    title = tracks[0]
                else:
                    title = metadata.get("title") or "Untitled Music Submission"

            if not artist_or_creator:
                artist_or_creator = "Unknown"

            if not release_date:
                release_date = ""

            # SINGLE SONG: save only one media_items record. Do NOT create music_projects row.
            if submission_type == "single":
                canonical_release_key = music_release_key(title, artist_or_creator)

                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            INSERT INTO media_items (
                                media_type,
                                title,
                                artist_or_creator,
                                url,
                                platform,
                                release_date,
                                event_name,
                                description,
                                status,
                                canonical_release_key,
                                release_stage,
                                music_project_id,
                                track_number,
                                playable_url,
                                created_at
                            )
                            VALUES (
                                'music_release',
                                :title,
                                :artist_or_creator,
                                :url,
                                :platform,
                                :release_date,
                                '',
                                :description,
                                'Published',
                                :canonical_release_key,
                                :release_stage,
                                NULL,
                                NULL,
                                :playable_url,
                                :created_at
                            )
                            """
                        ),
                        {
                            "title": title,
                            "artist_or_creator": artist_or_creator,
                            "url": url,
                            "platform": platform,
                            "release_date": release_date,
                            "description": description,
                            "canonical_release_key": canonical_release_key,
                            "release_stage": release_stage,
                            "playable_url": playable_url,
                            "created_at": now_value,
                        },
                    )

                return redirect(url_for("litefeet_music", period="all"))

            # PROJECT / PACK / PLAYLIST: create a project row and track rows.
            if not tracks:
                tracks = [title]

            with engine.begin() as conn:
                result = conn.execute(
                    text(
                        """
                        INSERT INTO music_projects (
                            title,
                            artist_or_creator,
                            url,
                            platform,
                            release_date,
                            description,
                            status,
                            release_stage,
                            created_at
                        )
                        VALUES (
                            :title,
                            :artist_or_creator,
                            :url,
                            :platform,
                            :release_date,
                            :description,
                            'Published',
                            :release_stage,
                            :created_at
                        )
                        RETURNING id
                        """
                    )
                    if engine.dialect.name == "postgresql"
                    else text(
                        """
                        INSERT INTO music_projects (
                            title,
                            artist_or_creator,
                            url,
                            platform,
                            release_date,
                            description,
                            status,
                            release_stage,
                            created_at
                        )
                        VALUES (
                            :title,
                            :artist_or_creator,
                            :url,
                            :platform,
                            :release_date,
                            :description,
                            'Published',
                            :release_stage,
                            :created_at
                        )
                        """
                    ),
                    {
                        "title": title,
                        "artist_or_creator": artist_or_creator,
                        "url": url,
                        "platform": platform,
                        "release_date": release_date,
                        "description": description,
                        "release_stage": release_stage,
                        "created_at": now_value,
                    },
                )

                if engine.dialect.name == "postgresql":
                    project_id = result.scalar()
                else:
                    project_id = conn.execute(text("SELECT last_insert_rowid()")).scalar()

                for index, track_title in enumerate(tracks, start=1):
                    canonical_release_key = music_release_key(track_title, artist_or_creator)

                    conn.execute(
                        text(
                            """
                            INSERT INTO media_items (
                                media_type,
                                title,
                                artist_or_creator,
                                url,
                                platform,
                                release_date,
                                event_name,
                                description,
                                status,
                                canonical_release_key,
                                release_stage,
                                music_project_id,
                                track_number,
                                playable_url,
                                created_at
                            )
                            VALUES (
                                'music_release',
                                :track_title,
                                :artist_or_creator,
                                :url,
                                :platform,
                                :release_date,
                                :event_name,
                                :description,
                                'Published',
                                :canonical_release_key,
                                :release_stage,
                                :music_project_id,
                                :track_number,
                                :playable_url,
                                :created_at
                            )
                            """
                        ),
                        {
                            "track_title": track_title,
                            "artist_or_creator": artist_or_creator,
                            "url": url,
                            "platform": platform,
                            "release_date": release_date,
                            "event_name": title,
                            "description": f"Track {index} from {title}",
                            "canonical_release_key": canonical_release_key,
                            "release_stage": release_stage,
                            "music_project_id": project_id,
                            "track_number": index,
                            "playable_url": playable_url if index == 1 else "",
                            "created_at": now_value,
                        },
                    )

            return redirect(url_for("litefeet_music", period="all"))

    return render_template("submit_music_project.html", error=error)





@app.route("/litefeet-music/release/<int:item_id>")
def music_release_detail(item_id):
    ensure_media_items_table()
    ensure_music_feedback_table()
    ensure_music_play_count_columns()
    ensure_music_platform_stat_columns()

    rows = fetch_all(
        """
        SELECT
            m.*,
            COALESCE(AVG(f.rating), 0) AS average_rating,
            COUNT(f.id) AS feedback_count,
            COALESCE(SUM(f.would_lab), 0) AS lab_count,
            COALESCE(SUM(f.would_shoot_video), 0) AS video_count,
            COALESCE(SUM(f.would_battle), 0) AS battle_count
        FROM media_items m
        LEFT JOIN music_feedback f ON f.media_item_id = m.id
        WHERE m.id = :id
          AND m.media_type = 'music_release'
        GROUP BY m.id
        LIMIT 1
        """,
        {"id": item_id},
    )

    if not rows:
        abort(404)

    item = dict(rows[0])

    producer_profiles = fetch_all(
        """
        SELECT id, dance_name
        FROM dancer_profiles
        WHERE dance_name IS NOT NULL
        """
    )

    producer_profile_map = {
        normalize_name(row["dance_name"]): dict(row)
        for row in producer_profiles
        if row["dance_name"]
    }

    item["producer_profile"] = producer_profile_map.get(
        normalize_name(item.get("artist_or_creator") or "")
    )

    return render_template("music_release_detail.html", item=item)


@app.route("/litefeet-music")
def litefeet_music():
    ensure_media_items_table()
    ensure_music_feedback_table()
    ensure_music_projects_table()

    period = request.args.get("period", "30")
    cutoff_date = music_period_cutoff(period)
    cutoff = cutoff_date.date().isoformat() if cutoff_date else ""
    voter_key = music_voter_key()

    releases = fetch_all(
        """
        SELECT
            m.*,
            COALESCE(AVG(f.rating), 0) AS average_rating,
            COUNT(f.id) AS feedback_count,
            COALESCE(SUM(f.would_lab), 0) AS lab_count,
            COALESCE(SUM(f.would_shoot_video), 0) AS video_count,
            COALESCE(SUM(f.would_battle), 0) AS battle_count
        FROM media_items m
        LEFT JOIN music_feedback f ON f.media_item_id = m.id
        WHERE m.media_type = 'music_release'
          AND m.status = 'Published'
          AND (
                :cutoff = ''
                OR m.release_date >= :cutoff
                OR (m.release_date IS NULL OR m.release_date = '')
          )
        GROUP BY m.id
        ORDER BY
            average_rating DESC,
            feedback_count DESC,
            CASE WHEN m.release_date IS NULL OR m.release_date = '' THEN m.created_at ELSE m.release_date END DESC
        LIMIT 20
        """,
        {"cutoff": cutoff},
    )

    radar_cutoff = (datetime.now().date() - timedelta(days=7)).isoformat()

    music_projects = fetch_all(
        """
        SELECT
            p.*,
            COUNT(m.id) AS track_count
        FROM music_projects p
        LEFT JOIN media_items m ON m.music_project_id = p.id
        WHERE p.status = 'Published'
        GROUP BY p.id
        ORDER BY
            CASE WHEN p.release_date IS NULL OR p.release_date = '' THEN p.created_at ELSE p.release_date END DESC,
            p.created_at DESC
        LIMIT 20
        """
    )

    releases = [dict(item) for item in releases]

    release_radar = fetch_all(
        """
        SELECT
            m.*,
            COALESCE(AVG(f.rating), 0) AS average_rating,
            COUNT(f.id) AS feedback_count,
            COALESCE(SUM(f.would_lab), 0) AS lab_count,
            COALESCE(SUM(f.would_shoot_video), 0) AS video_count,
            COALESCE(SUM(f.would_battle), 0) AS battle_count
        FROM media_items m
        LEFT JOIN music_feedback f ON f.media_item_id = m.id
        WHERE m.media_type = 'music_release'
          AND m.status = 'Published'
          AND m.release_date >= :radar_cutoff
        GROUP BY m.id
        ORDER BY
            m.release_date DESC,
            m.created_at DESC
        LIMIT 20
        """,
        {"radar_cutoff": radar_cutoff},
    )

    release_radar = [dict(item) for item in release_radar]

    producer_profiles = fetch_all(
        """
        SELECT id, dance_name
        FROM dancer_profiles
        WHERE dance_name IS NOT NULL
        """
    )

    producer_profile_map = {
        normalize_music_text(row["dance_name"]): row
        for row in producer_profiles
        if row.get("dance_name")
    }

    for item in releases:
        producer_key = normalize_music_text(item.get("artist_or_creator"))
        item["producer_profile"] = producer_profile_map.get(producer_key)

    for item in release_radar:
        producer_key = normalize_music_text(item.get("artist_or_creator"))
        item["producer_profile"] = producer_profile_map.get(producer_key)

    voter_feedback_rows = fetch_all(
        """
        SELECT media_item_id, rating, would_lab, would_shoot_video, would_battle
        FROM music_feedback
        WHERE voter_key = :voter_key
        """,
        {"voter_key": voter_key},
    )

    voter_feedback = {
        str(row["media_item_id"]): {
            "rating": row.get("rating"),
            "would_lab": row.get("would_lab"),
            "would_shoot_video": row.get("would_shoot_video"),
            "would_battle": row.get("would_battle"),
        }
        for row in voter_feedback_rows
    }

    return render_template(
        "litefeet_music.html",
        releases=releases,
        release_radar=release_radar,
        music_projects=music_projects,
        period=period,
        voter_feedback=voter_feedback,
    )






ALLOWED_PROOF_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".pdf"}
MAX_PROOF_FILE_BYTES = 8 * 1024 * 1024


def proof_file_allowed(filename):
    if not filename:
        return False

    value = filename.lower().strip()
    return any(value.endswith(ext) for ext in ALLOWED_PROOF_EXTENSIONS)


def send_play_count_proof_email(subject, body, file_storage, reply_to=""):
    resend_api_key = os.environ.get("RESEND_API_KEY", "").strip()
    proof_from = os.environ.get("PROOF_EMAIL_FROM", "LiteFeet Ledger <proof@thelitefeetvault.com>").strip()
    proof_to = os.environ.get("PROOF_EMAIL_TO", "teethecreative@gmail.com").strip()

    if not resend_api_key or not proof_from or not proof_to:
        raise RuntimeError("Resend proof email settings are not configured.")

    filename = secure_filename(file_storage.filename or "proof")
    if not proof_file_allowed(filename):
        raise ValueError("Proof must be a PNG, JPG, WEBP, or PDF file.")

    file_bytes = file_storage.read()

    if not file_bytes:
        raise ValueError("Proof file was empty.")

    if len(file_bytes) > MAX_PROOF_FILE_BYTES:
        raise ValueError("Proof file is too large. Max size is 8MB.")

    import base64
    encoded_file = base64.b64encode(file_bytes).decode("utf-8")

    payload = {
        "from": proof_from,
        "to": [proof_to],
        "subject": subject,
        "text": body,
        "attachments": [
            {
                "filename": filename,
                "content": encoded_file,
            }
        ],
    }

    if reply_to:
        payload["reply_to"] = reply_to

    response = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {resend_api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=20,
    )

    if response.status_code >= 300:
        raise RuntimeError(f"Resend email failed: {response.status_code} {response.text}")


@app.route("/music/stats-proof", methods=["POST"])
def music_stats_proof_submit():
    track_title = request.form.get("track_title", "").strip()
    producer = request.form.get("producer", "").strip()
    platform = request.form.get("platform", "").strip()
    submitter_name = request.form.get("submitter_name", "").strip()
    submitter_email = request.form.get("submitter_email", "").strip()
    notes = request.form.get("notes", "").strip()
    proof_file = request.files.get("proof_file")

    if not proof_file or not proof_file.filename:
        return redirect((request.referrer or url_for("litefeet_music")) + "?proof=missing")

    subject = "LiteFeet Ledger Play Count Proof"
    if track_title:
        subject += f" - {track_title}"
    if producer:
        subject += f" - {producer}"

    body = f"""LiteFeet Ledger play count proof submitted.

Track: {track_title or 'Not provided'}
Producer / Artist: {producer or 'Not provided'}
Platform: {platform or 'Not provided'}

Submitted by: {submitter_name or 'Not provided'}
Submitter email: {submitter_email or 'Not provided'}

Notes:
{notes or 'None'}

This proof file was attached to the email and was not stored by the site.
"""

    try:
        send_play_count_proof_email(subject, body, proof_file)
    except Exception as exc:
        print("Proof email failed:", exc)
        return redirect((request.referrer or url_for("litefeet_music")) + "?proof=error")

    return redirect((request.referrer or url_for("litefeet_music")) + "?proof=sent")


@app.route("/music/<int:item_id>/play", methods=["POST"])
def music_play_count(item_id):
    ensure_music_play_count_columns()

    # Admin/testing plays should not affect public Ledger Plays.
    if session.get("admin_logged_in") or current_user_is_admin():
        rows = fetch_all(
            """
            SELECT play_count
            FROM media_items
            WHERE id = :id
            LIMIT 1
            """,
            {"id": item_id},
        )

        row = rows[0] if rows else None

        return {
            "ok": True,
            "play_count": row["play_count"] if row else 0,
            "admin_ignored": True,
        }

    user = current_user()
    user_id = user.get("id") if user else None
    now_value = datetime.now().isoformat(timespec="seconds")

    ensure_admin_analytics_tables()

    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE media_items
                SET play_count = COALESCE(play_count, 0) + 1,
                    last_played_at = :last_played_at
                WHERE id = :id
                """
            ),
            {
                "id": item_id,
                "last_played_at": now_value,
            },
        )

        conn.execute(
            text(
                """
                INSERT INTO music_play_events (
                    media_item_id,
                    user_id,
                    is_admin,
                    created_at
                )
                VALUES (
                    :media_item_id,
                    :user_id,
                    0,
                    :created_at
                )
                """
            ),
            {
                "media_item_id": item_id,
                "user_id": user_id,
                "created_at": now_value,
            },
        )

    rows = fetch_all(
        """
        SELECT play_count
        FROM media_items
        WHERE id = :id
        LIMIT 1
        """,
        {"id": item_id},
    )

    row = rows[0] if rows else None

    return {
        "ok": True,
        "play_count": row["play_count"] if row else 0,
    }


def music_feedback_submit(item_id):
    ensure_music_feedback_table()

    user = current_user()
    if not user:
        return redirect(url_for("account_login", next=request.referrer or url_for("litefeet_music")))

    voter_key = music_voter_key()
    action = request.form.get("action", "").strip()
    feedback = request.form.get("feedback", "").strip()

    rating = None
    rating_raw = request.form.get("rating", "").strip()

    if rating_raw:
        try:
            rating = int(rating_raw)
        except ValueError:
            rating = None

        if rating is not None:
            if rating < 1:
                rating = None
            elif rating > 10:
                rating = 10

    # Public music feedback stays anonymous even though login is required.
    submitter_name = "Anonymous"

    existing_rows = fetch_all(
        """
        SELECT *
        FROM music_feedback
        WHERE media_item_id = :media_item_id
          AND voter_key = :voter_key
        LIMIT 1
        """,
        {"media_item_id": item_id, "voter_key": voter_key},
    )

    existing = existing_rows[0] if existing_rows else None

    current_rating = existing.get("rating") if existing else None
    current_lab = int(existing.get("would_lab") or 0) if existing else 0
    current_video = int(existing.get("would_shoot_video") or 0) if existing else 0
    current_battle = int(existing.get("would_battle") or 0) if existing else 0
    current_feedback = existing.get("feedback") if existing else ""

    # Full form submit: user can choose Lab, Video, and Battle together.
    if not action or action == "full":
        current_rating = rating
        current_lab = 1 if request.form.get("would_lab") else 0
        current_video = 1 if request.form.get("would_shoot_video") else 0
        current_battle = 1 if request.form.get("would_battle") else 0
        current_feedback = feedback

    # Quick toggle support, if any old buttons still post action values.
    elif action == "lab":
        current_lab = 0 if current_lab else 1
    elif action == "video":
        current_video = 0 if current_video else 1
    elif action == "battle":
        current_battle = 0 if current_battle else 1
    elif action == "rating":
        current_rating = rating
    elif action == "feedback":
        current_feedback = feedback

    if existing:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE music_feedback
                    SET rating = :rating,
                        would_lab = :would_lab,
                        would_shoot_video = :would_shoot_video,
                        would_battle = :would_battle,
                        feedback = :feedback,
                        submitter_name = :submitter_name
                    WHERE id = :id
                    """
                ),
                {
                    "id": existing["id"],
                    "rating": current_rating,
                    "would_lab": current_lab,
                    "would_shoot_video": current_video,
                    "would_battle": current_battle,
                    "feedback": current_feedback,
                    "submitter_name": submitter_name,
                },
            )
    else:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO music_feedback (
                        media_item_id,
                        rating,
                        would_lab,
                        would_shoot_video,
                        would_battle,
                        feedback,
                        submitter_name,
                        voter_key,
                        created_at
                    )
                    VALUES (
                        :media_item_id,
                        :rating,
                        :would_lab,
                        :would_shoot_video,
                        :would_battle,
                        :feedback,
                        :submitter_name,
                        :voter_key,
                        :created_at
                    )
                    """
                ),
                {
                    "media_item_id": item_id,
                    "rating": current_rating,
                    "would_lab": current_lab,
                    "would_shoot_video": current_video,
                    "would_battle": current_battle,
                    "feedback": current_feedback,
                    "submitter_name": submitter_name,
                    "voter_key": voter_key,
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                },
            )

    return redirect(request.referrer or url_for("litefeet_music"))


def music_playback_status(item):
    playable_url = item.get("playable_url") if hasattr(item, "get") else ""
    source_url = item.get("url") if hasattr(item, "get") else ""

    if playable_url and audio_url_is_direct_playable(playable_url):
        return {
            "label": "Playable Audio",
            "admin_note": "Direct audio URL exists. This can play in the site audio player.",
            "state": "audio",
        }

    if playable_url:
        return {
            "label": "Playable Link Added",
            "admin_note": "A playable URL exists, but it is not a common direct audio file type. Test it in the browser.",
            "state": "maybe",
        }

    if source_url and media_embed_url(source_url):
        return {
            "label": "Playable Embed",
            "admin_note": "The source link can be embedded. For audio-only playback, add a direct playable URL.",
            "state": "embed",
        }

    if source_url:
        return {
            "label": "Source Only",
            "admin_note": "Source link exists, but the site cannot play it directly. Add a direct audio URL or embeddable track link.",
            "state": "source_only",
        }

    return {
        "label": "Ledgerd Only",
        "admin_note": "No source link or playable URL exists. The Ledger can show metadata, but cannot play this track.",
        "state": "archived",
    }


@app.template_filter("music_playback_status")
def music_playback_status_filter(item):
    return music_playback_status(item)


@app.route("/admin/music/release/<int:item_id>/edit", methods=["GET", "POST"])
def admin_music_release_edit(item_id):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login", next=request.path))

    ensure_media_items_table()
    ensure_media_release_key_column()
    ensure_music_projects_table()

    rows = fetch_all(
        """
        SELECT *
        FROM media_items
        WHERE id = :id
          AND media_type = 'music_release'
        LIMIT 1
        """,
        {"id": item_id},
    )

    if not rows:
        abort(404)

    item = dict(rows[0])

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        artist_or_creator = request.form.get("artist_or_creator", "").strip()
        url = request.form.get("url", "").strip()
        playable_url = request.form.get("playable_url", "").strip()
        release_date = request.form.get("release_date", "").strip()
        platform = request.form.get("platform", "").strip() or detect_media_platform(url)
        event_name = request.form.get("event_name", "").strip()
        description = request.form.get("description", "").strip()
        status = request.form.get("status", "Published").strip() or "Published"
        track_number_raw = request.form.get("track_number", "").strip()

        try:
            track_number = int(track_number_raw) if track_number_raw else None
        except ValueError:
            track_number = None

        canonical_release_key = music_release_key(title, artist_or_creator)

        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE media_items
                    SET title = :title,
                        artist_or_creator = :artist_or_creator,
                        url = :url,
                        playable_url = :playable_url,
                        platform = :platform,
                        release_date = :release_date,
                        event_name = :event_name,
                        description = :description,
                        status = :status,
                        track_number = :track_number,
                        canonical_release_key = :canonical_release_key
                    WHERE id = :id
                    """
                ),
                {
                    "id": item_id,
                    "title": title,
                    "artist_or_creator": artist_or_creator,
                    "url": url,
                    "playable_url": playable_url,
                    "platform": platform,
                    "release_date": release_date,
                    "event_name": event_name,
                    "description": description,
                    "status": normalize_people_profile_status(status),
                    "track_number": track_number,
                    "canonical_release_key": canonical_release_key,
                },
            )

        return redirect(url_for("litefeet_music", period="all"))

    return render_template("admin_music_release_edit.html", item=item)


@app.route("/admin/music/release/<int:item_id>/delete", methods=["POST"])
def admin_music_release_delete(item_id):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login", next=request.path))

    ensure_media_items_table()

    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM music_feedback WHERE media_item_id = :id"),
            {"id": item_id},
        )
        conn.execute(
            text("DELETE FROM media_items WHERE id = :id AND media_type = 'music_release'"),
            {"id": item_id},
        )

    return redirect(request.referrer or url_for("litefeet_music", period="all"))



@app.route("/admin/music/project/<int:project_id>/edit", methods=["GET", "POST"])
def admin_music_project_edit(project_id):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login", next=request.path))

    ensure_music_projects_table()
    ensure_music_release_status_columns()

    rows = fetch_all(
        """
        SELECT *
        FROM music_projects
        WHERE id = :id
        LIMIT 1
        """,
        {"id": project_id},
    )

    if not rows:
        abort(404)

    project = dict(rows[0])

    tracks = fetch_all(
        """
        SELECT *
        FROM media_items
        WHERE music_project_id = :project_id
          AND media_type = 'music_release'
        ORDER BY track_number ASC, id ASC
        """,
        {"project_id": project_id},
    )

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        artist_or_creator = request.form.get("artist_or_creator", "").strip()
        url = request.form.get("url", "").strip()
        platform = request.form.get("platform", "").strip() or detect_media_platform(url)
        release_date = request.form.get("release_date", "").strip()
        release_stage = request.form.get("release_stage", "released").strip() or "released"
        description = request.form.get("description", "").strip()
        status = request.form.get("status", "Published").strip() or "Published"

        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE music_projects
                    SET title = :title,
                        artist_or_creator = :artist_or_creator,
                        url = :url,
                        platform = :platform,
                        release_date = :release_date,
                        release_stage = :release_stage,
                        description = :description,
                        status = :status
                    WHERE id = :id
                    """
                ),
                {
                    "id": project_id,
                    "title": title,
                    "artist_or_creator": artist_or_creator,
                    "url": url,
                    "platform": platform,
                    "release_date": release_date,
                    "release_stage": release_stage,
                    "description": description,
                    "status": normalize_people_profile_status(status),
                },
            )

            conn.execute(
                text(
                    """
                    UPDATE media_items
                    SET artist_or_creator = :artist_or_creator,
                        url = :url,
                        platform = :platform,
                        release_date = :release_date,
                        release_stage = :release_stage,
                        event_name = :event_name,
                        status = :status
                    WHERE music_project_id = :project_id
                      AND media_type = 'music_release'
                    """
                ),
                {
                    "project_id": project_id,
                    "artist_or_creator": artist_or_creator,
                    "url": url,
                    "platform": platform,
                    "release_date": release_date,
                    "release_stage": release_stage,
                    "event_name": title,
                    "status": normalize_people_profile_status(status),
                },
            )

        return redirect(url_for("litefeet_music", period="all"))

    return render_template("admin_music_project_edit.html", project=project, tracks=tracks)


@app.route("/admin/music/project/<int:project_id>/delete", methods=["POST"])
def admin_music_project_delete(project_id):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login", next=request.path))

    ensure_music_projects_table()

    track_rows = fetch_all(
        """
        SELECT id
        FROM media_items
        WHERE music_project_id = :project_id
        """,
        {"project_id": project_id},
    )

    track_ids = [row["id"] for row in track_rows]

    with engine.begin() as conn:
        for track_id in track_ids:
            conn.execute(
                text("DELETE FROM music_feedback WHERE media_item_id = :id"),
                {"id": track_id},
            )

        conn.execute(
            text("DELETE FROM media_items WHERE music_project_id = :project_id"),
            {"project_id": project_id},
        )

        conn.execute(
            text("DELETE FROM music_projects WHERE id = :project_id"),
            {"project_id": project_id},
        )

    return redirect(url_for("litefeet_music", period="all"))



@app.route("/admin/view-as-public", methods=["POST"])
def admin_view_as_public():
    if session.get("admin_logged_in"):
        session["admin_return_available"] = True
        session["admin_logged_in"] = False

    return redirect(request.referrer or url_for("home"))


@app.route("/admin/return-to-admin", methods=["POST"])
def admin_return_to_admin():
    if session.get("admin_return_available"):
        session["admin_logged_in"] = True
        session.pop("admin_return_available", None)

    return redirect(request.referrer or url_for("home"))


# --- Global details_json compatibility helpers ---
def parse_submission_details(record_or_details):
    import json

    if record_or_details is None:
        return {}

    # SQLAlchemy row / dict with details_json
    try:
        if hasattr(record_or_details, "get") and record_or_details.get("details_json") is not None:
            raw = record_or_details.get("details_json")
        else:
            raw = record_or_details
    except Exception:
        raw = record_or_details

    # Row object fallback
    try:
        if not isinstance(raw, (str, list, dict)) and raw["details_json"] is not None:
            raw = raw["details_json"]
    except Exception:
        pass

    if raw is None:
        return {}

    if isinstance(raw, (list, dict)):
        return raw

    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return {}

        try:
            return json.loads(raw)
        except Exception:
            return {}

    return {}


def get_detail_value(record_or_details, label):
    details = parse_submission_details(record_or_details)

    def clean_value(value):
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, list):
            cleaned_items = []
            for item in value:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("title") or item.get("value")
                    note = item.get("note")
                    featuring = item.get("featuring")

                    if name and note:
                        cleaned_items.append(f"{name} ({note})")
                    elif name:
                        cleaned_items.append(str(name))
                    elif featuring:
                        cleaned_items.append(", ".join(str(x) for x in featuring))
                    else:
                        cleaned_items.append(str(item))
                else:
                    cleaned_items.append(str(item))

            return " | ".join(cleaned_items)

        if isinstance(value, dict):
            name = value.get("name") or value.get("title") or value.get("value")
            note = value.get("note")

            if name and note:
                return f"{name} ({note})"
            if name:
                return str(name)

            return ", ".join(f"{k}: {v}" for k, v in value.items())

        return str(value)

    def record_value(key):
        try:
            if hasattr(record_or_details, "get"):
                return record_or_details.get(key)
        except Exception:
            pass

        try:
            return record_or_details[key]
        except Exception:
            return None

    # Legacy format:
    # [{"label": "Event Date", "value": "2026-06-06"}, ...]
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and item.get("label") == label:
                return clean_value(item.get("value"))
        return ""

    # Structured format:
    # {"event_date": "2026-06-06", "time": "...", "battles": [...]}
    if isinstance(details, dict):
        label_key_map = {
            "Event Name": ["event_name", "title"],
            "Organization Name": ["organization_name", "organizer", "series", "presented_by"],
            "Event Date": ["event_date", "date"],
            "Event Time": ["event_time", "time"],
            "Event Location": ["event_location", "location", "venue"],
            "Venue Notes": ["venue_notes", "note", "message"],
            "Battle Type": ["battle_type", "type"],
            "Age Restriction": ["age_restriction", "requirement"],
            "Entry": ["entry"],
            "Host": ["host", "hosted_by"],
            "Judges": ["judges", "special_guest_judges"],
            "Event Results": ["event_results", "results"],
            "Results Status": ["results_status"],
            "Needs Confirmation": ["needs_confirmation", "confirmation_needed"],
            "Ledger Note": ["archive_note", "notes"],
            "Battle List": ["battle_list", "battles"],
            "Studio": ["studio", "venue"],
            "Borough": ["borough"],
            "End Results": ["end_results", "results"],
            "Organizer": ["organizer", "presented_by", "series", "related_to"],
            "Event Host": ["event_host", "host", "hosted_by"],
        }

        possible_keys = label_key_map.get(label, [])
        possible_keys.extend([
            label,
            label.lower(),
            label.lower().replace(" ", "_"),
        ])

        for key in possible_keys:
            if key in details and details.get(key) not in (None, ""):
                return clean_value(details.get(key))

        if label == "Event Name":
            return clean_value(record_value("title"))

        if label in ["Organization Name", "Organizer"]:
            return clean_value(record_value("related_to"))

    return ""


# --- Dancer profile safe event/detail helper overrides ---
def _safe_row_get(row, key, default=""):
    try:
        if hasattr(row, "get"):
            value = row.get(key, default)
        else:
            value = row[key]
    except Exception:
        value = default

    return default if value is None else value


def parse_submission_details(record_or_details):
    import json

    if record_or_details is None:
        return {}

    raw = record_or_details

    try:
        if hasattr(record_or_details, "get") and record_or_details.get("details_json") is not None:
            raw = record_or_details.get("details_json")
    except Exception:
        pass

    try:
        if not isinstance(raw, (str, list, dict)) and raw["details_json"] is not None:
            raw = raw["details_json"]
    except Exception:
        pass

    if raw is None:
        return {}

    if isinstance(raw, (list, dict)):
        return raw

    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return {}

        try:
            return json.loads(raw)
        except Exception:
            return {}

    return {}


def get_detail_value(record_or_details, label):
    details = parse_submission_details(record_or_details)

    def clean_value(value):
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, list):
            output = []
            for item in value:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("title") or item.get("value")
                    note = item.get("note")
                    if name and note:
                        output.append(f"{name} ({note})")
                    elif name:
                        output.append(str(name))
                    else:
                        output.append(str(item))
                else:
                    output.append(str(item))
            return " | ".join(output)
        if isinstance(value, dict):
            name = value.get("name") or value.get("title") or value.get("value")
            note = value.get("note")
            if name and note:
                return f"{name} ({note})"
            if name:
                return str(name)
            return ", ".join(f"{k}: {v}" for k, v in value.items())
        return str(value)

    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and item.get("label") == label:
                return clean_value(item.get("value"))
        return ""

    if isinstance(details, dict):
        label_key_map = {
            "Event Name": ["event_name", "title"],
            "Organization Name": ["organization_name", "organizer", "series", "presented_by"],
            "Event Date": ["event_date", "date"],
            "Event Time": ["event_time", "time"],
            "Event Location": ["event_location", "location", "venue"],
            "Venue Notes": ["venue_notes", "note", "message"],
            "Entry": ["entry"],
            "Host": ["host", "hosted_by"],
            "Judges": ["judges", "special_guest_judges"],
            "Battle List": ["battle_list", "battles"],
            "Organizer": ["organizer", "presented_by", "series", "related_to"],
            "Event Host": ["event_host", "host", "hosted_by"],
        }

        possible_keys = label_key_map.get(label, [])
        possible_keys.extend([
            label,
            label.lower(),
            label.lower().replace(" ", "_"),
        ])

        for key in possible_keys:
            if key in details and details.get(key) not in (None, ""):
                return clean_value(details.get(key))

    return ""


def event_organizer_name(event):
    organizer = (
        get_detail_value(event, "Organizer")
        or get_detail_value(event, "Organization Name")
        or get_detail_value(event, "Event Host")
        or _safe_row_get(event, "related_to", "")
    )
    return organizer or "LiteFeet Ledger"


def event_public_url(event):
    event_id = _safe_row_get(event, "id", "")
    if event_id:
        return f"/events/{event_id}"
    return "/events"


# --- Runtime helper compatibility patch v2 ---
def ensure_music_platform_stat_columns():
    """
    Compatibility shim for profile/music routes that still call the older
    platform-stat setup name.
    """
    for fn_name in [
        "ensure_media_items_table",
        "ensure_music_feedback_table",
        "ensure_music_play_count_columns",
        "ensure_music_release_status_columns",
    ]:
        fn = globals().get(fn_name)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def ensure_verification_tables():
    """
    Compatibility shim for Verify routes.
    Keeps the verification_votes table available across SQLite/Postgres.
    """
    fn = globals().get("ensure_verification_flag_column")
    if callable(fn):
        try:
            fn()
        except Exception:
            pass

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS verification_votes (
                    id SERIAL PRIMARY KEY,
                    submission_id INTEGER,
                    vote_type TEXT,
                    voter_name TEXT,
                    contact TEXT,
                    source_url TEXT,
                    created_at TEXT
                )
            """))
            for col_sql in [
                "ALTER TABLE verification_votes ADD COLUMN IF NOT EXISTS contact TEXT",
                "ALTER TABLE verification_votes ADD COLUMN IF NOT EXISTS source_url TEXT",
                "ALTER TABLE verification_votes ADD COLUMN IF NOT EXISTS voter_name TEXT",
                "ALTER TABLE verification_votes ADD COLUMN IF NOT EXISTS created_at TEXT",
            ]:
                try:
                    conn.execute(text(col_sql))
                except Exception:
                    pass
        else:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS verification_votes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    submission_id INTEGER,
                    vote_type TEXT,
                    voter_name TEXT,
                    contact TEXT,
                    source_url TEXT,
                    created_at TEXT
                )
            """))

            cols = conn.execute(text("PRAGMA table_info(verification_votes)")).fetchall()
            existing = {col[1] for col in cols}

            for col_name, col_type in [
                ("contact", "TEXT"),
                ("source_url", "TEXT"),
                ("voter_name", "TEXT"),
                ("created_at", "TEXT"),
            ]:
                if col_name not in existing:
                    conn.execute(text(f"ALTER TABLE verification_votes ADD COLUMN {col_name} {col_type}"))


def parse_submission_details(record_or_details):
    import json

    if record_or_details is None:
        return {}

    raw = record_or_details

    try:
        if hasattr(record_or_details, "get") and record_or_details.get("details_json") is not None:
            raw = record_or_details.get("details_json")
    except Exception:
        pass

    try:
        if not isinstance(raw, (str, list, dict)) and raw["details_json"] is not None:
            raw = raw["details_json"]
    except Exception:
        pass

    if raw is None:
        return {}

    if isinstance(raw, (list, dict)):
        return raw

    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return {}

        try:
            return json.loads(raw)
        except Exception:
            return {}

    return {}


def get_detail_value(record_or_details, label):
    details = parse_submission_details(record_or_details)

    def clean_value(value):
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float)):
            return str(value)

        if isinstance(value, list):
            output = []
            for item in value:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("title") or item.get("value")
                    note = item.get("note")
                    featuring = item.get("featuring")

                    if name and note:
                        output.append(f"{name} ({note})")
                    elif name:
                        output.append(str(name))
                    elif featuring:
                        output.append(", ".join(str(x) for x in featuring))
                    else:
                        output.append(str(item))
                else:
                    output.append(str(item))

            return " | ".join(output)

        if isinstance(value, dict):
            name = value.get("name") or value.get("title") or value.get("value")
            note = value.get("note")

            if name and note:
                return f"{name} ({note})"
            if name:
                return str(name)

            return ", ".join(f"{k}: {v}" for k, v in value.items())

        return str(value)

    def record_value(key):
        try:
            if hasattr(record_or_details, "get"):
                return record_or_details.get(key)
        except Exception:
            pass

        try:
            return record_or_details[key]
        except Exception:
            return None

    # Legacy format:
    # [{"label": "Event Date", "value": "2026-06-06"}, ...]
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and item.get("label") == label:
                return clean_value(item.get("value"))
        return ""

    # Structured format:
    # {"event_date": "2026-06-06", "time": "..."}
    if isinstance(details, dict):
        label_key_map = {
            "Event Name": ["event_name", "title"],
            "Organization Name": ["organization_name", "organizer", "series", "presented_by"],
            "Event Date": ["event_date", "date"],
            "Event Time": ["event_time", "time"],
            "Event Location": ["event_location", "location", "venue"],
            "Venue Notes": ["venue_notes", "note", "message"],
            "Battle Type": ["battle_type", "type"],
            "Age Restriction": ["age_restriction", "requirement"],
            "Entry": ["entry"],
            "Host": ["host", "hosted_by"],
            "Judges": ["judges", "special_guest_judges"],
            "Event Results": ["event_results", "results"],
            "Results Status": ["results_status"],
            "Needs Confirmation": ["needs_confirmation", "confirmation_needed"],
            "Ledger Note": ["archive_note", "notes"],
            "Battle List": ["battle_list", "battles"],
            "Studio": ["studio", "venue"],
            "Borough": ["borough"],
            "End Results": ["end_results", "results"],
            "Organizer": ["organizer", "presented_by", "series", "related_to"],
            "Event Host": ["event_host", "host", "hosted_by"],
        }

        possible_keys = label_key_map.get(label, [])
        possible_keys.extend([
            label,
            label.lower(),
            label.lower().replace(" ", "_"),
        ])

        for key in possible_keys:
            if key in details and details.get(key) not in (None, ""):
                return clean_value(details.get(key))

        if label == "Event Name":
            return clean_value(record_value("title"))

        if label in ["Organization Name", "Organizer"]:
            return clean_value(record_value("related_to"))

    return ""


def detail_value_filter(record_or_details, label):
    return get_detail_value(record_or_details, label)


def event_organizer_name(event):
    return (
        get_detail_value(event, "Organizer")
        or get_detail_value(event, "Organization Name")
        or get_detail_value(event, "Event Host")
        or (event.get("related_to") if hasattr(event, "get") else "")
        or "LiteFeet Ledger"
    )


def event_public_url(event):
    try:
        event_id = event.get("id") if hasattr(event, "get") else event["id"]
    except Exception:
        event_id = ""

    if event_id:
        return f"/events/{event_id}"

    return "/events"


# Re-register filters so templates stop using the old list-only filter from line 60.
try:
    app.jinja_env.filters["detail_value"] = detail_value_filter
    app.jinja_env.filters["event_public_url"] = event_public_url
except Exception:
    pass


# --- People profile status simplification ---
def normalize_people_profile_status(status):
    value = (status or "").strip().lower()

    if value in {
        "active",
        "approved",
        "verified",
        "community supported",
        "claimed",
    }:
        return "Active"

    return "Inactive"



# --- Phase 2 Ledger data model helpers ---
def ledger_table_columns(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def ledger_add_column_if_missing(conn, table_name, column_name, column_sql):
    existing_columns = ledger_table_columns(conn, table_name)

    if column_name in existing_columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase2_ledger_tables():
    id_column = "id SERIAL PRIMARY KEY" if maintenance_uses_postgres() else "id INTEGER PRIMARY KEY AUTOINCREMENT"

    with engine.begin() as conn:
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS ask_conversations (
                {id_column},
                user_id INTEGER,
                visitor_key TEXT,
                title TEXT,
                status TEXT DEFAULT 'open',
                source_context TEXT,
                created_at TEXT,
                updated_at TEXT
            )
        """))

        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS ask_messages (
                {id_column},
                conversation_id INTEGER,
                sender_type TEXT,
                message_text TEXT,
                verification_status TEXT,
                source_url TEXT,
                created_at TEXT
            )
        """))

        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS community_perspectives (
                {id_column},
                related_type TEXT,
                related_id INTEGER,
                submission_id INTEGER,
                user_id INTEGER,
                perspective_text TEXT,
                source_url TEXT,
                perspective_status TEXT DEFAULT 'Pending Review',
                review_label TEXT,
                created_at TEXT,
                updated_at TEXT
            )
        """))

        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS profile_claims (
                {id_column},
                user_id INTEGER,
                profile_type TEXT DEFAULT 'dancer',
                profile_id INTEGER,
                claimant_name TEXT,
                claimant_contact TEXT,
                claim_reason TEXT,
                proof_url TEXT,
                claim_status TEXT DEFAULT 'Pending Review',
                reviewed_by INTEGER,
                reviewed_at TEXT,
                created_at TEXT
            )
        """))

        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS saved_items (
                {id_column},
                user_id INTEGER,
                item_type TEXT,
                item_id INTEGER,
                label TEXT,
                notes TEXT,
                created_at TEXT
            )
        """))

        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS calendar_item_metadata (
                {id_column},
                submission_id INTEGER,
                calendar_type TEXT,
                recurrence_rule TEXT,
                borough TEXT,
                venue_name TEXT,
                flyer_url TEXT,
                cost_text TEXT,
                dj_names TEXT,
                host_names TEXT,
                judges_text TEXT,
                visibility_status TEXT DEFAULT 'public',
                created_at TEXT,
                updated_at TEXT
            )
        """))

        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS battle_records (
                {id_column},
                submission_id INTEGER,
                event_submission_id INTEGER,
                battle_type TEXT,
                competitor_one TEXT,
                competitor_two TEXT,
                competitor_one_team TEXT,
                competitor_two_team TEXT,
                winner TEXT,
                official_winner TEXT,
                judges_text TEXT,
                video_url TEXT,
                controversy_score INTEGER DEFAULT 0,
                community_input_status TEXT DEFAULT 'None',
                review_status TEXT DEFAULT 'Needs Review',
                created_at TEXT,
                updated_at TEXT
            )
        """))

        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS team_access_grants (
                {id_column},
                team_name TEXT,
                team_profile_id INTEGER,
                user_id INTEGER,
                access_role TEXT,
                granted_by_user_id INTEGER,
                status TEXT DEFAULT 'Pending Review',
                created_at TEXT,
                updated_at TEXT
            )
        """))

        table_columns = {
            "ask_conversations": {
                "user_id": "INTEGER",
                "visitor_key": "TEXT",
                "title": "TEXT",
                "status": "TEXT DEFAULT 'open'",
                "source_context": "TEXT",
                "created_at": "TEXT",
                "updated_at": "TEXT",
            },
            "ask_messages": {
                "conversation_id": "INTEGER",
                "sender_type": "TEXT",
                "message_text": "TEXT",
                "verification_status": "TEXT",
                "source_url": "TEXT",
                "created_at": "TEXT",
            },
            "community_perspectives": {
                "related_type": "TEXT",
                "related_id": "INTEGER",
                "submission_id": "INTEGER",
                "user_id": "INTEGER",
                "perspective_text": "TEXT",
                "source_url": "TEXT",
                "perspective_status": "TEXT DEFAULT 'Pending Review'",
                "review_label": "TEXT",
                "created_at": "TEXT",
                "updated_at": "TEXT",
            },
            "profile_claims": {
                "user_id": "INTEGER",
                "profile_type": "TEXT DEFAULT 'dancer'",
                "profile_id": "INTEGER",
                "claimant_name": "TEXT",
                "claimant_contact": "TEXT",
                "claim_reason": "TEXT",
                "proof_url": "TEXT",
                "claim_status": "TEXT DEFAULT 'Pending Review'",
                "reviewed_by": "INTEGER",
                "reviewed_at": "TEXT",
                "created_at": "TEXT",
            },
            "saved_items": {
                "user_id": "INTEGER",
                "item_type": "TEXT",
                "item_id": "INTEGER",
                "label": "TEXT",
                "notes": "TEXT",
                "created_at": "TEXT",
            },
            "calendar_item_metadata": {
                "submission_id": "INTEGER",
                "calendar_type": "TEXT",
                "recurrence_rule": "TEXT",
                "borough": "TEXT",
                "venue_name": "TEXT",
                "flyer_url": "TEXT",
                "cost_text": "TEXT",
                "dj_names": "TEXT",
                "host_names": "TEXT",
                "judges_text": "TEXT",
                "visibility_status": "TEXT DEFAULT 'public'",
                "created_at": "TEXT",
                "updated_at": "TEXT",
            },
            "battle_records": {
                "submission_id": "INTEGER",
                "event_submission_id": "INTEGER",
                "battle_type": "TEXT",
                "competitor_one": "TEXT",
                "competitor_two": "TEXT",
                "competitor_one_team": "TEXT",
                "competitor_two_team": "TEXT",
                "winner": "TEXT",
                "official_winner": "TEXT",
                "judges_text": "TEXT",
                "video_url": "TEXT",
                "controversy_score": "INTEGER DEFAULT 0",
                "community_input_status": "TEXT DEFAULT 'None'",
                "review_status": "TEXT DEFAULT 'Needs Review'",
                "created_at": "TEXT",
                "updated_at": "TEXT",
            },
            "team_access_grants": {
                "team_name": "TEXT",
                "team_profile_id": "INTEGER",
                "user_id": "INTEGER",
                "access_role": "TEXT",
                "granted_by_user_id": "INTEGER",
                "status": "TEXT DEFAULT 'Pending Review'",
                "created_at": "TEXT",
                "updated_at": "TEXT",
            },
        }

        for table_name, columns in table_columns.items():
            for column_name, column_sql in columns.items():
                ledger_add_column_if_missing(conn, table_name, column_name, column_sql)


try:
    ensure_phase2_ledger_tables()
except Exception as phase2_error:
    print(f"Phase 2 Ledger table setup skipped: {phase2_error}")


# --- Phase 2C Ask beta routes ---
def ledger_insert_and_get_id(table_name, values):
    columns = list(values.keys())
    columns_sql = ", ".join(columns)
    values_sql = ", ".join(f":{column}" for column in columns)

    with engine.begin() as conn:
        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql})"),
            values,
        )
        return result.lastrowid


def ask_beta_user_key():
    import uuid

    user = current_user()
    if user:
        return user["id"], None

    if session.get("admin_logged_in"):
        visitor_key = session.get("ask_admin_visitor_key")
        if not visitor_key:
            visitor_key = f"admin-{uuid.uuid4().hex}"
            session["ask_admin_visitor_key"] = visitor_key
        return None, visitor_key

    visitor_key = session.get("ask_visitor_key")
    if not visitor_key:
        visitor_key = f"visitor-{uuid.uuid4().hex}"
        session["ask_visitor_key"] = visitor_key

    return None, visitor_key


def fetch_ask_conversation(conversation_id):
    ensure_phase2_ledger_tables()

    rows = fetch_all(
        """
        SELECT *
        FROM ask_conversations
        WHERE id = :conversation_id
        LIMIT 1
        """,
        {"conversation_id": conversation_id},
    )

    return rows[0] if rows else None


def can_view_ask_conversation(conversation):
    if not conversation:
        return False

    if session.get("admin_logged_in"):
        return True

    user = current_user()
    if user and conversation["user_id"] == user["id"]:
        return True

    visitor_key = session.get("ask_visitor_key") or session.get("ask_admin_visitor_key")
    if visitor_key and conversation["visitor_key"] == visitor_key:
        return True

    return False


@app.context_processor
def inject_ask_beta_context():
    try:
        ensure_phase2_ledger_tables()

        if not (current_user() or session.get("admin_logged_in")):
            return {"recent_ask_conversations": []}

        user_id, visitor_key = ask_beta_user_key()

        if user_id:
            conversations = fetch_all(
                """
                SELECT *
                FROM ask_conversations
                WHERE user_id = :user_id
                ORDER BY updated_at DESC, created_at DESC
                LIMIT 8
                """,
                {"user_id": user_id},
            )
        elif session.get("admin_logged_in"):
            conversations = fetch_all(
                """
                SELECT *
                FROM ask_conversations
                ORDER BY updated_at DESC, created_at DESC
                LIMIT 8
                """,
                {},
            )
        else:
            conversations = fetch_all(
                """
                SELECT *
                FROM ask_conversations
                WHERE visitor_key = :visitor_key
                ORDER BY updated_at DESC, created_at DESC
                LIMIT 8
                """,
                {"visitor_key": visitor_key},
            )

        return {"recent_ask_conversations": conversations}
    except Exception:
        return {"recent_ask_conversations": []}


@app.route("/ask/submit", methods=["POST"])
def ask_beta_submit():
    ensure_phase2_ledger_tables()

    if not (current_user() or session.get("admin_logged_in")):
        return redirect(url_for("account_login"))

    question = request.form.get("question", "").strip()
    source_url = request.form.get("source_url", "").strip()
    context_note = request.form.get("context_note", "").strip()

    if len(question) < 3:
        return redirect(url_for("ask_archive"))

    now_value = datetime.now().isoformat(timespec="seconds")
    user_id, visitor_key = ask_beta_user_key()

    title = question[:80]
    if len(question) > 80:
        title = title.rstrip() + "..."

    conversation_id = ledger_insert_and_get_id(
        "ask_conversations",
        {
            "user_id": user_id,
            "visitor_key": visitor_key,
            "title": title,
            "status": "open",
            "source_context": context_note,
            "created_at": now_value,
            "updated_at": now_value,
        },
    )

    ledger_insert_and_get_id(
        "ask_messages",
        {
            "conversation_id": conversation_id,
            "sender_type": "user",
            "message_text": question,
            "verification_status": "Submitted",
            "source_url": source_url,
            "created_at": now_value,
        },
    )

    beta_reply = (
        "This Ask beta record was saved. The next build step will connect questions to real Ledger search, "
        "separate Verified / Community Supported / Debated / Unknown context, and allow community perspective records "
        "when someone disagrees or adds proof."
    )

    ledger_insert_and_get_id(
        "ask_messages",
        {
            "conversation_id": conversation_id,
            "sender_type": "ledger",
            "message_text": beta_reply,
            "verification_status": "Beta Placeholder",
            "source_url": "",
            "created_at": now_value,
        },
    )

    return redirect(url_for("ask_conversation_detail", conversation_id=conversation_id))


@app.route("/ask/conversations/<int:conversation_id>")
def ask_conversation_detail(conversation_id):
    ensure_phase2_ledger_tables()

    conversation = fetch_ask_conversation(conversation_id)
    if not can_view_ask_conversation(conversation):
        return redirect(url_for("ask_archive"))

    messages = fetch_all(
        """
        SELECT *
        FROM ask_messages
        WHERE conversation_id = :conversation_id
        ORDER BY created_at ASC, id ASC
        """,
        {"conversation_id": conversation_id},
    )

    return render_template(
        "ask_conversation.html",
        conversation=conversation,
        messages=messages,
    )


# --- Phase 2D profile claims and saved items ---
@app.context_processor
def inject_account_phase2_dashboard_data():
    try:
        ensure_phase2_ledger_tables()

        user = current_user()
        if not user:
            return {
                "profile_claims": [],
                "saved_items": [],
                "user_submissions": [],
            }

        user_submissions = fetch_all(
            """
            SELECT *
            FROM submissions
            WHERE contributor_user_id = :user_id
               OR lower(contact) = lower(:email)
               OR lower(submitter_name) = lower(:display_name)
            ORDER BY created_at DESC
            LIMIT 20
            """,
            {
                "user_id": user["id"],
                "email": user["email"] or "",
                "display_name": user["display_name"] or "",
            },
        )

        profile_claims = fetch_all(
            """
            SELECT profile_claims.*,
                   dancer_profiles.dance_name,
                   dancer_profiles.profile_slug,
                   dancer_profiles.team_affiliation
            FROM profile_claims
            LEFT JOIN dancer_profiles
              ON profile_claims.profile_type = 'dancer'
             AND profile_claims.profile_id = dancer_profiles.id
            WHERE profile_claims.user_id = :user_id
            ORDER BY profile_claims.created_at DESC
            LIMIT 20
            """,
            {"user_id": user["id"]},
        )

        saved_items = fetch_all(
            """
            SELECT *
            FROM saved_items
            WHERE user_id = :user_id
            ORDER BY created_at DESC
            LIMIT 30
            """,
            {"user_id": user["id"]},
        )

        return {
            "user_submissions": user_submissions,
            "profile_claims": profile_claims,
            "saved_items": saved_items,
        }
    except Exception:
        return {
            "profile_claims": [],
            "saved_items": [],
            "user_submissions": [],
        }


@app.route("/account/profile-claims", methods=["POST"])
def submit_profile_claim_phase2():
    ensure_phase2_ledger_tables()

    user = current_user()
    if not user:
        return redirect(url_for("account_login"))

    profile_type = request.form.get("profile_type", "dancer").strip() or "dancer"
    profile_id_raw = request.form.get("profile_id", "").strip()
    claim_reason = request.form.get("claim_reason", "").strip()
    proof_url = request.form.get("proof_url", "").strip()

    try:
        profile_id = int(profile_id_raw)
    except Exception:
        return redirect(url_for("dancers"))

    now_value = datetime.now().isoformat(timespec="seconds")

    existing = fetch_all(
        """
        SELECT id
        FROM profile_claims
        WHERE user_id = :user_id
          AND profile_type = :profile_type
          AND profile_id = :profile_id
          AND claim_status IN ('Pending Review', 'Approved')
        LIMIT 1
        """,
        {
            "user_id": user["id"],
            "profile_type": profile_type,
            "profile_id": profile_id,
        },
    )

    if not existing:
        execute_query(
            """
            INSERT INTO profile_claims (
                user_id,
                profile_type,
                profile_id,
                claimant_name,
                claimant_contact,
                claim_reason,
                proof_url,
                claim_status,
                created_at
            )
            VALUES (
                :user_id,
                :profile_type,
                :profile_id,
                :claimant_name,
                :claimant_contact,
                :claim_reason,
                :proof_url,
                :claim_status,
                :created_at
            )
            """,
            {
                "user_id": user["id"],
                "profile_type": profile_type,
                "profile_id": profile_id,
                "claimant_name": user["display_name"] or "",
                "claimant_contact": user["email"] or "",
                "claim_reason": claim_reason,
                "proof_url": proof_url,
                "claim_status": "Pending Review",
                "created_at": now_value,
            },
        )

    return redirect(request.referrer or url_for("account_home"))


@app.route("/account/save-item", methods=["POST"])
def save_ledger_item():
    ensure_phase2_ledger_tables()

    user = current_user()
    if not user:
        return redirect(url_for("account_login"))

    item_type = request.form.get("item_type", "").strip()
    item_id_raw = request.form.get("item_id", "").strip()
    label = request.form.get("label", "").strip()
    notes = request.form.get("notes", "").strip()

    if not item_type or not item_id_raw:
        return redirect(request.referrer or url_for("account_home"))

    try:
        item_id = int(item_id_raw)
    except Exception:
        return redirect(request.referrer or url_for("account_home"))

    existing = fetch_all(
        """
        SELECT id
        FROM saved_items
        WHERE user_id = :user_id
          AND item_type = :item_type
          AND item_id = :item_id
        LIMIT 1
        """,
        {
            "user_id": user["id"],
            "item_type": item_type,
            "item_id": item_id,
        },
    )

    now_value = datetime.now().isoformat(timespec="seconds")

    if not existing:
        execute_query(
            """
            INSERT INTO saved_items (
                user_id,
                item_type,
                item_id,
                label,
                notes,
                created_at
            )
            VALUES (
                :user_id,
                :item_type,
                :item_id,
                :label,
                :notes,
                :created_at
            )
            """,
            {
                "user_id": user["id"],
                "item_type": item_type,
                "item_id": item_id,
                "label": label,
                "notes": notes,
                "created_at": now_value,
            },
        )

    return redirect(request.referrer or url_for("account_home"))


@app.route("/account/saved-items/<int:saved_item_id>/delete", methods=["POST"])
def delete_saved_ledger_item(saved_item_id):
    ensure_phase2_ledger_tables()

    user = current_user()
    if not user:
        return redirect(url_for("account_login"))

    execute_query(
        """
        DELETE FROM saved_items
        WHERE id = :saved_item_id
          AND user_id = :user_id
        """,
        {
            "saved_item_id": saved_item_id,
            "user_id": user["id"],
        },
    )

    return redirect(request.referrer or url_for("account_home"))


# --- Phase 2E structured battle records ---
def phase2_insert_and_get_id(table_name, values):
    helper = globals().get("ledger_insert_and_get_id")
    if callable(helper):
        return helper(table_name, values)

    columns = list(values.keys())
    columns_sql = ", ".join(columns)
    values_sql = ", ".join(f":{column}" for column in columns)

    with engine.begin() as conn:
        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql})"),
            values,
        )
        return result.lastrowid


@app.context_processor
def inject_phase2_battle_records():
    try:
        ensure_phase2_ledger_tables()

        structured_battle_records = fetch_all(
            """
            SELECT *
            FROM battle_records
            ORDER BY
                CASE WHEN updated_at IS NULL OR updated_at = '' THEN created_at ELSE updated_at END DESC,
                id DESC
            LIMIT 200
            """,
            {},
        )

        return {"structured_battle_records": structured_battle_records}
    except Exception:
        return {"structured_battle_records": []}


@app.route("/battles/add", methods=["GET", "POST"])
def battle_submit_phase2():
    ensure_phase2_ledger_tables()

    if request.method == "GET":
        return render_template("battle_submit.html")

    battle_type = request.form.get("battle_type", "").strip()
    try:
        round_count = int(request.form.get("round_count", "1") or "1")
    except (TypeError, ValueError):
        round_count = 0
    if not 1 <= round_count <= 20:
        return render_template(
            "battle_submit.html",
            error="The number of rounds must be between 1 and 20.",
        ), 400
    competitor_one = request.form.get("competitor_one", "").strip()
    competitor_two = request.form.get("competitor_two", "").strip()
    competitor_one_team = request.form.get("competitor_one_team", "").strip()
    competitor_two_team = request.form.get("competitor_two_team", "").strip()
    winner = request.form.get("winner", "").strip()
    official_winner = request.form.get("official_winner", "").strip()
    event_name = request.form.get("event_name", "").strip()
    event_date = request.form.get("event_date", "").strip()
    judges_text = request.form.get("judges_text", "").strip()
    video_url = request.form.get("video_url", "").strip()
    community_input_status = request.form.get("community_input_status", "").strip() or "None"
    context_note = request.form.get("context_note", "").strip()
    submitter_name = request.form.get("submitter_name", "").strip()
    submitter_role = request.form.get("submitter_role", "").strip()
    contact = request.form.get("contact", "").strip()

    user = current_user()
    now_value = datetime.now().isoformat(timespec="seconds")

    if user:
        submitter_name = submitter_name or user["display_name"] or ""
        contact = contact or user["email"] or ""

    title_parts = [part for part in [competitor_one, "vs", competitor_two] if part]
    title = " ".join(title_parts).strip() or "Battle record"

    related_to = event_name or "Battle Records"

    details = [
        {"label": "Battle Type", "value": battle_type},
        {"label": "Rounds", "value": str(round_count)},
        {"label": "Competitor One", "value": competitor_one},
        {"label": "Competitor Two", "value": competitor_two},
        {"label": "Competitor One Team", "value": competitor_one_team},
        {"label": "Competitor Two Team", "value": competitor_two_team},
        {"label": "Winner", "value": winner},
        {"label": "Official Winner", "value": official_winner},
        {"label": "Event Name", "value": event_name},
        {"label": "Event Date", "value": event_date},
        {"label": "Judges", "value": judges_text},
        {"label": "Video URL", "value": video_url},
        {"label": "Community Input Status", "value": community_input_status},
        {"label": "Context Note", "value": context_note},
    ]

    details = [item for item in details if item["value"]]

    submission_id = phase2_insert_and_get_id(
        "submissions",
        {
            "submission_type": "battle_record",
            "title": title,
            "related_to": related_to,
            "source_url": video_url,
            "submitter_name": submitter_name,
            "submitter_role": submitter_role,
            "contact": contact,
            "needs_verification": 1,
            "review_status": "Pending Review",
            "details_json": json.dumps(details, ensure_ascii=False),
            "created_at": now_value,
            "contributor_user_id": user["id"] if user else None,
            "anonymous_submission": 0,
        },
    )

    battle_id = phase2_insert_and_get_id(
        "battle_records",
        {
            "submission_id": submission_id,
            "event_submission_id": None,
            "battle_type": battle_type,
            "round_count": round_count,
            "competitor_one": competitor_one,
            "competitor_two": competitor_two,
            "competitor_one_team": competitor_one_team,
            "competitor_two_team": competitor_two_team,
            "winner": winner,
            "official_winner": official_winner,
            "judges_text": judges_text,
            "video_url": video_url,
            "controversy_score": 0,
            "community_input_status": community_input_status,
            "review_status": "Needs Review",
            "created_at": now_value,
            "updated_at": now_value,
        },
    )

    return redirect(url_for("battle_record_detail_phase2", battle_id=battle_id))


@app.route("/battle-records/<int:battle_id>")
def battle_record_detail_phase2(battle_id):
    ensure_phase2_ledger_tables()

    rows = fetch_all(
        """
        SELECT *
        FROM battle_records
        WHERE id = :battle_id
        LIMIT 1
        """,
        {"battle_id": battle_id},
    )

    if not rows:
        return redirect(url_for("battles"))

    battle = rows[0]
    submission = None

    if battle["submission_id"]:
        submission_rows = fetch_all(
            """
            SELECT *
            FROM submissions
            WHERE id = :submission_id
            LIMIT 1
            """,
            {"submission_id": battle["submission_id"]},
        )
        submission = submission_rows[0] if submission_rows else None

    return render_template(
        "battle_record_detail.html",
        battle=battle,
        submission=submission,
    )


# --- Phase 2F calendar metadata helpers and routes ---
def phase2_safe_insert_and_get_id(table_name, values):
    helper = globals().get("phase2_insert_and_get_id") or globals().get("ledger_insert_and_get_id")
    if callable(helper):
        return helper(table_name, values)

    columns = list(values.keys())
    columns_sql = ", ".join(columns)
    values_sql = ", ".join(f":{column}" for column in columns)

    with engine.begin() as conn:
        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql})"),
            values,
        )
        return result.lastrowid


def fetch_calendar_metadata(submission_id):
    ensure_phase2_ledger_tables()

    rows = fetch_all(
        """
        SELECT *
        FROM calendar_item_metadata
        WHERE submission_id = :submission_id
        LIMIT 1
        """,
        {"submission_id": submission_id},
    )

    return rows[0] if rows else None


def calendar_metadata_values_from_form(submission_id, form_data):
    now_value = datetime.now().isoformat(timespec="seconds")

    return {
        "submission_id": submission_id,
        "calendar_type": (
            form_data.get("calendar_type", "").strip()
            or form_data.get("event_timing", "").strip()
        ),
        "recurrence_rule": form_data.get("recurrence_rule", "").strip(),
        "borough": form_data.get("borough", "").strip(),
        "venue_name": form_data.get("venue_name", "").strip(),
        "flyer_url": (
            form_data.get("flyer_url", "").strip()
            or form_data.get("source_url", "").strip()
        ),
        "cost_text": form_data.get("cost_text", "").strip(),
        "dj_names": form_data.get("dj_names", "").strip(),
        "host_names": form_data.get("host_names", "").strip(),
        "judges_text": (
            form_data.get("judges_text", "").strip()
            or form_data.get("event_judges", "").strip()
        ),
        "visibility_status": form_data.get("visibility_status", "public").strip() or "public",
        "created_at": now_value,
        "updated_at": now_value,
    }


def upsert_calendar_metadata(submission_id, form_data):
    ensure_phase2_ledger_tables()

    values = calendar_metadata_values_from_form(submission_id, form_data)
    existing = fetch_calendar_metadata(submission_id)

    if existing:
        update_values = dict(values)
        update_values["metadata_id"] = existing["id"]

        execute_query(
            """
            UPDATE calendar_item_metadata
            SET calendar_type = :calendar_type,
                recurrence_rule = :recurrence_rule,
                borough = :borough,
                venue_name = :venue_name,
                flyer_url = :flyer_url,
                cost_text = :cost_text,
                dj_names = :dj_names,
                host_names = :host_names,
                judges_text = :judges_text,
                visibility_status = :visibility_status,
                updated_at = :updated_at
            WHERE id = :metadata_id
            """,
            update_values,
        )

        return existing["id"]

    return phase2_safe_insert_and_get_id("calendar_item_metadata", values)


@app.context_processor
def inject_calendar_metadata_helpers():
    return {
        "calendar_metadata_for": fetch_calendar_metadata,
    }


@app.route("/calendar/items/<int:event_id>/metadata", methods=["POST"])
def update_calendar_metadata_phase2(event_id):
    ensure_phase2_ledger_tables()

    events = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE id = :event_id
        AND submission_type = 'event'
        LIMIT 1
        """,
        {"event_id": event_id},
    )

    if not events:
        return redirect(url_for("events"))

    event = events[0]
    user = current_user()

    can_edit = bool(session.get("admin_logged_in"))

    if user and event["contributor_user_id"] and event["contributor_user_id"] == user["id"]:
        can_edit = True

    if not can_edit:
        return redirect(url_for("account_login"))

    upsert_calendar_metadata(event_id, request.form)

    return redirect(url_for("event_detail", event_id=event_id))


# --- Phase 2G community perspective records ---
def phase2g_add_column_if_missing(conn, table_name, column_name, column_sql):
    if "ledger_table_columns" in globals():
        existing_columns = ledger_table_columns(conn, table_name)
    elif maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        existing_columns = {row[0] for row in rows}
    else:
        rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
        existing_columns = {row[1] for row in rows}

    if column_name in existing_columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase2g_community_perspective_columns():
    ensure_phase2_ledger_tables()

    with engine.begin() as conn:
        phase2g_add_column_if_missing(conn, "community_perspectives", "submitter_name", "TEXT")
        phase2g_add_column_if_missing(conn, "community_perspectives", "submitter_contact", "TEXT")
        phase2g_add_column_if_missing(conn, "community_perspectives", "anonymous_input", "INTEGER DEFAULT 0")


def phase2g_insert_and_get_id(table_name, values):
    helper = (
        globals().get("phase2_safe_insert_and_get_id")
        or globals().get("phase2_insert_and_get_id")
        or globals().get("ledger_insert_and_get_id")
    )

    if callable(helper):
        return helper(table_name, values)

    columns = list(values.keys())
    columns_sql = ", ".join(columns)
    values_sql = ", ".join(f":{column}" for column in columns)

    with engine.begin() as conn:
        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql})"),
            values,
        )
        return result.lastrowid


def phase2g_optional_int(value):
    value = str(value or "").strip()

    if not value:
        return None

    try:
        return int(value)
    except Exception:
        return None


def fetch_community_perspectives_for(related_type=None, related_id=None, submission_id=None, limit=25):
    ensure_phase2g_community_perspective_columns()

    clauses = ["COALESCE(perspective_status, '') != 'Rejected'"]
    params = {"limit": limit}

    if related_type:
        clauses.append("related_type = :related_type")
        params["related_type"] = related_type

    if related_id not in (None, ""):
        clauses.append("related_id = :related_id")
        params["related_id"] = int(related_id)

    if submission_id not in (None, ""):
        clauses.append("submission_id = :submission_id")
        params["submission_id"] = int(submission_id)

    where_sql = "WHERE " + " AND ".join(clauses) if clauses else ""

    return fetch_all(
        f"""
        SELECT *
        FROM community_perspectives
        {where_sql}
        ORDER BY created_at DESC, id DESC
        LIMIT :limit
        """,
        params,
    )


def fetch_community_perspective(perspective_id):
    ensure_phase2g_community_perspective_columns()

    rows = fetch_all(
        """
        SELECT *
        FROM community_perspectives
        WHERE id = :perspective_id
        LIMIT 1
        """,
        {"perspective_id": perspective_id},
    )

    return rows[0] if rows else None


def community_perspective_related_url(record):
    if not record:
        return url_for("verify_claims")

    related_type = record["related_type"] or ""
    related_id = record["related_id"]

    if related_type in {"event", "calendar", "submission"} and related_id:
        return f"/events/{related_id}"

    if related_type in {"battle", "battle_record"} and related_id:
        return f"/battle-records/{related_id}"

    if related_type in {"profile", "dancer"} and related_id:
        rows = fetch_all(
            """
            SELECT *
            FROM dancer_profiles
            WHERE id = :profile_id
            LIMIT 1
            """,
            {"profile_id": related_id},
        )
        if rows:
            return profile_url(rows[0])
        return f"/dancers/{related_id}"

    if related_type in {"music", "music_release"} and related_id:
        try:
            return url_for("music_release_detail", item_id=related_id)
        except Exception:
            return url_for("litefeet_music")

    return url_for("verify_claims")


@app.context_processor
def inject_phase2g_community_perspectives():
    try:
        ensure_phase2g_community_perspective_columns()

        recent = fetch_community_perspectives_for(limit=12)

        return {
            "recent_community_perspectives": recent,
            "community_perspectives_for": fetch_community_perspectives_for,
            "community_perspective_related_url": community_perspective_related_url,
        }
    except Exception:
        return {
            "recent_community_perspectives": [],
            "community_perspectives_for": lambda *args, **kwargs: [],
            "community_perspective_related_url": lambda record: url_for("verify_claims"),
        }


@app.route("/community-perspectives", methods=["POST"])
def submit_community_perspective_phase2g():
    ensure_phase2g_community_perspective_columns()

    related_type = request.form.get("related_type", "general").strip() or "general"
    related_id = phase2g_optional_int(request.form.get("related_id"))
    submission_id = phase2g_optional_int(request.form.get("submission_id"))
    perspective_text = request.form.get("perspective_text", "").strip()
    source_url = request.form.get("source_url", "").strip()
    review_label = request.form.get("review_label", "Community Perspective").strip() or "Community Perspective"
    submitter_name = request.form.get("submitter_name", "").strip()
    submitter_contact = request.form.get("submitter_contact", "").strip()
    anonymous_input = 1 if request.form.get("anonymous_input") == "yes" else 0
    return_to = request.form.get("return_to", "").strip()

    user = current_user()

    if user and not submitter_name:
        submitter_name = user["display_name"] or ""

    if user and not submitter_contact:
        submitter_contact = user["email"] or ""

    if len(perspective_text) < 3:
        if return_to.startswith("/"):
            return redirect(return_to)
        return redirect(url_for("verify_claims"))

    now_value = datetime.now().isoformat(timespec="seconds")

    perspective_id = phase2g_insert_and_get_id(
        "community_perspectives",
        {
            "related_type": related_type,
            "related_id": related_id,
            "submission_id": submission_id,
            "user_id": user["id"] if user else None,
            "perspective_text": perspective_text,
            "source_url": source_url,
            "perspective_status": "Pending Review",
            "review_label": review_label,
            "submitter_name": submitter_name,
            "submitter_contact": submitter_contact,
            "anonymous_input": anonymous_input,
            "created_at": now_value,
            "updated_at": now_value,
        },
    )

    if return_to.startswith("/"):
        return redirect(return_to)

    return redirect(url_for("community_perspective_detail_phase2g", perspective_id=perspective_id))


@app.route("/community-perspectives/<int:perspective_id>")
def community_perspective_detail_phase2g(perspective_id):
    perspective = fetch_community_perspective(perspective_id)

    if not perspective:
        return redirect(url_for("verify_claims"))

    return render_template(
        "community_perspective_detail.html",
        perspective=perspective,
        related_url=community_perspective_related_url(perspective),
    )


# --- Phase 2H admin moderation for Phase 2 tables ---
def phase2h_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


def phase2h_ensure_all_tables():
    ensure_phase2_ledger_tables()

    phase2g_helper = globals().get("ensure_phase2g_community_perspective_columns")
    if callable(phase2g_helper):
        phase2g_helper()


@app.route("/admin/phase2")
@app.route("/admin/phase2-moderation")
def admin_phase2_moderation():
    gate = phase2h_admin_required()
    if gate:
        return gate

    phase2h_ensure_all_tables()

    profile_claims = fetch_all(
        """
        SELECT profile_claims.*,
               dancer_profiles.dance_name,
               dancer_profiles.profile_slug,
               dancer_profiles.team_affiliation,
               archive_users.display_name AS user_display_name,
               archive_users.email AS user_email
        FROM profile_claims
        LEFT JOIN dancer_profiles
          ON profile_claims.profile_type = 'dancer'
         AND profile_claims.profile_id = dancer_profiles.id
        LEFT JOIN archive_users
          ON profile_claims.user_id = archive_users.id
        ORDER BY profile_claims.created_at DESC, profile_claims.id DESC
        LIMIT 100
        """,
        {},
    )

    community_perspectives = fetch_all(
        """
        SELECT *
        FROM community_perspectives
        ORDER BY created_at DESC, id DESC
        LIMIT 100
        """,
        {},
    )

    battle_records = fetch_all(
        """
        SELECT *
        FROM battle_records
        ORDER BY updated_at DESC, created_at DESC, id DESC
        LIMIT 100
        """,
        {},
    )

    ask_conversations = fetch_all(
        """
        SELECT ask_conversations.*,
               archive_users.display_name,
               archive_users.email
        FROM ask_conversations
        LEFT JOIN archive_users
          ON ask_conversations.user_id = archive_users.id
        ORDER BY ask_conversations.updated_at DESC, ask_conversations.created_at DESC, ask_conversations.id DESC
        LIMIT 100
        """,
        {},
    )

    calendar_metadata = fetch_all(
        """
        SELECT calendar_item_metadata.*,
               submissions.title,
               submissions.related_to,
               submissions.review_status
        FROM calendar_item_metadata
        LEFT JOIN submissions
          ON calendar_item_metadata.submission_id = submissions.id
        ORDER BY calendar_item_metadata.updated_at DESC, calendar_item_metadata.created_at DESC, calendar_item_metadata.id DESC
        LIMIT 100
        """,
        {},
    )

    return render_template(
        "admin_phase2_moderation.html",
        profile_claims=profile_claims,
        community_perspectives=community_perspectives,
        battle_records=battle_records,
        ask_conversations=ask_conversations,
        calendar_metadata=calendar_metadata,
    )


@app.route("/admin/phase2/profile-claims/<int:claim_id>/status", methods=["POST"])
def admin_phase2_profile_claim_status(claim_id):
    gate = phase2h_admin_required()
    if gate:
        return gate

    phase2h_ensure_all_tables()

    new_status = request.form.get("claim_status", "").strip()
    allowed = {"Pending Review", "Approved", "Rejected", "Needs Follow-up"}

    if new_status not in allowed:
        return redirect(url_for("admin_phase2_moderation"))

    execute_query(
        """
        UPDATE profile_claims
        SET claim_status = :claim_status,
            reviewed_by = NULL,
            reviewed_at = :reviewed_at
        WHERE id = :claim_id
        """,
        {
            "claim_status": new_status,
            "reviewed_at": datetime.now().isoformat(timespec="seconds"),
            "claim_id": claim_id,
        },
    )

    return redirect(url_for("admin_phase2_moderation"))


@app.route("/admin/phase2/community-perspectives/<int:perspective_id>/status", methods=["POST"])
def admin_phase2_community_perspective_status(perspective_id):
    gate = phase2h_admin_required()
    if gate:
        return gate

    phase2h_ensure_all_tables()

    new_status = request.form.get("perspective_status", "").strip()
    review_label = request.form.get("review_label", "").strip()

    allowed = {"Pending Review", "Approved", "Community Supported", "Rejected", "Needs Verification", "Debated"}

    if new_status not in allowed:
        return redirect(url_for("admin_phase2_moderation"))

    execute_query(
        """
        UPDATE community_perspectives
        SET perspective_status = :perspective_status,
            review_label = :review_label,
            updated_at = :updated_at
        WHERE id = :perspective_id
        """,
        {
            "perspective_status": new_status,
            "review_label": review_label or "Community Perspective",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "perspective_id": perspective_id,
        },
    )

    return redirect(url_for("admin_phase2_moderation"))


@app.route("/admin/phase2/battle-records/<int:battle_id>/status", methods=["POST"])
def admin_phase2_battle_record_status(battle_id):
    gate = phase2h_admin_required()
    if gate:
        return gate

    phase2h_ensure_all_tables()

    review_status = request.form.get("review_status", "").strip()
    community_input_status = request.form.get("community_input_status", "").strip()
    controversy_score_raw = request.form.get("controversy_score", "0").strip()

    allowed_review = {"Needs Review", "Verified", "Community Supported", "Disputed", "Rejected"}
    allowed_community = {"None", "Community Supported", "Debated", "Needs Context", "Disputed"}

    if review_status not in allowed_review:
        return redirect(url_for("admin_phase2_moderation"))

    if community_input_status not in allowed_community:
        community_input_status = "None"

    try:
        controversy_score = int(controversy_score_raw)
    except Exception:
        controversy_score = 0

    controversy_score = max(0, min(100, controversy_score))

    execute_query(
        """
        UPDATE battle_records
        SET review_status = :review_status,
            community_input_status = :community_input_status,
            controversy_score = :controversy_score,
            updated_at = :updated_at
        WHERE id = :battle_id
        """,
        {
            "review_status": review_status,
            "community_input_status": community_input_status,
            "controversy_score": controversy_score,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "battle_id": battle_id,
        },
    )

    return redirect(url_for("admin_phase2_moderation"))


@app.route("/admin/phase2/calendar-metadata/<int:metadata_id>/visibility", methods=["POST"])
def admin_phase2_calendar_metadata_visibility(metadata_id):
    gate = phase2h_admin_required()
    if gate:
        return gate

    phase2h_ensure_all_tables()

    visibility_status = request.form.get("visibility_status", "").strip()
    allowed = {"public", "hidden", "needs_review"}

    if visibility_status not in allowed:
        return redirect(url_for("admin_phase2_moderation"))

    execute_query(
        """
        UPDATE calendar_item_metadata
        SET visibility_status = :visibility_status,
            updated_at = :updated_at
        WHERE id = :metadata_id
        """,
        {
            "visibility_status": visibility_status,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "metadata_id": metadata_id,
        },
    )

    return redirect(url_for("admin_phase2_moderation"))


@app.route("/admin/phase2/ask-conversations/<int:conversation_id>/status", methods=["POST"])
def admin_phase2_ask_conversation_status(conversation_id):
    gate = phase2h_admin_required()
    if gate:
        return gate

    phase2h_ensure_all_tables()

    status = request.form.get("status", "").strip()
    allowed = {"open", "answered", "needs_review", "archived"}

    if status not in allowed:
        return redirect(url_for("admin_phase2_moderation"))

    execute_query(
        """
        UPDATE ask_conversations
        SET status = :status,
            updated_at = :updated_at
        WHERE id = :conversation_id
        """,
        {
            "status": status,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "conversation_id": conversation_id,
        },
    )

    return redirect(url_for("admin_phase2_moderation"))


# --- Phase 2I deploy status and release safety ---
def phase2i_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


def phase2i_table_exists(table_name):
    with engine.connect() as conn:
        if maintenance_uses_postgres():
            rows = conn.execute(
                text("""
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                      AND table_name = :table_name
                    LIMIT 1
                """),
                {"table_name": table_name},
            ).fetchall()
            return bool(rows)

        rows = conn.execute(
            text("""
                SELECT name
                FROM sqlite_master
                WHERE type='table'
                  AND name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)


def phase2i_count_table(table_name):
    allowed_tables = {
        "submissions",
        "archive_users",
        "dancer_profiles",
        "media_items",
        "music_feedback",
        "music_play_events",
        "verification_votes",
        "role_requests",
        "ask_conversations",
        "ask_messages",
        "profile_claims",
        "saved_items",
        "calendar_item_metadata",
        "battle_records",
        "community_perspectives",
        "team_access_grants",
    }

    if table_name not in allowed_tables:
        return None

    try:
        rows = fetch_all(f"SELECT COUNT(*) AS count FROM {table_name}", {})
        return rows[0]["count"] if rows else 0
    except Exception:
        return None


def phase2i_setting_value(key, default=""):
    try:
        rows = fetch_all(
            """
            SELECT value
            FROM site_settings
            WHERE key = :key
            LIMIT 1
            """,
            {"key": key},
        )
        return rows[0]["value"] if rows else default
    except Exception:
        return default


@app.route("/admin/deploy-status")
def admin_deploy_status_phase2i():
    gate = phase2i_admin_required()
    if gate:
        return gate

    try:
        ensure_phase2_ledger_tables()
    except Exception:
        pass

    phase2g_helper = globals().get("ensure_phase2g_community_perspective_columns")
    if callable(phase2g_helper):
        try:
            phase2g_helper()
        except Exception:
            pass

    import os
    import sys

    expected_tables = [
        "submissions",
        "archive_users",
        "dancer_profiles",
        "media_items",
        "music_feedback",
        "music_play_events",
        "verification_votes",
        "role_requests",
        "ask_conversations",
        "ask_messages",
        "profile_claims",
        "saved_items",
        "calendar_item_metadata",
        "battle_records",
        "community_perspectives",
        "team_access_grants",
    ]

    table_status = []
    for table_name in expected_tables:
        exists = phase2i_table_exists(table_name)
        table_status.append(
            {
                "name": table_name,
                "exists": exists,
                "count": phase2i_count_table(table_name) if exists else None,
            }
        )

    env_status = {
        "database_dialect": engine.dialect.name,
        "maintenance_mode": phase2i_setting_value("maintenance_mode", "unknown"),
        "database_url_present": "yes" if os.environ.get("DATABASE_URL") else "no",
        "render": "yes" if os.environ.get("RENDER") else "no",
        "render_service_name": os.environ.get("RENDER_SERVICE_NAME", ""),
        "render_external_url": os.environ.get("RENDER_EXTERNAL_URL", ""),
        "render_git_commit": os.environ.get("RENDER_GIT_COMMIT", ""),
        "render_git_branch": os.environ.get("RENDER_GIT_BRANCH", ""),
        "python_version": sys.version.split()[0],
    }

    recent_submissions = fetch_all(
        """
        SELECT id, submission_type, title, review_status, created_at
        FROM submissions
        ORDER BY created_at DESC, id DESC
        LIMIT 10
        """,
        {},
    )

    return render_template(
        "admin_deploy_status.html",
        env_status=env_status,
        table_status=table_status,
        recent_submissions=recent_submissions,
    )


# --- Render health check hotfix ---
@app.route("/healthz")
def healthz():
    return "ok", 200


# --- Phase 3A Ask Ledger search ---
def phase3a_table_columns(table_name):
    with engine.connect() as conn:
        if maintenance_uses_postgres():
            rows = conn.execute(
                text("""
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = :table_name
                """),
                {"table_name": table_name},
            ).fetchall()
            return {row[0] for row in rows}

        rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
        return {row[1] for row in rows}


def phase3a_table_exists(table_name):
    with engine.connect() as conn:
        if maintenance_uses_postgres():
            rows = conn.execute(
                text("""
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                      AND table_name = :table_name
                    LIMIT 1
                """),
                {"table_name": table_name},
            ).fetchall()
            return bool(rows)

        rows = conn.execute(
            text("""
                SELECT name
                FROM sqlite_master
                WHERE type = 'table'
                  AND name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)


def phase3a_row_to_dict(row):
    try:
        return dict(row._mapping)
    except Exception:
        return dict(row)


def phase3a_fetch_recent_rows(table_name, limit=350):
    allowed = {
        "submissions",
        "dancer_profiles",
        "battle_records",
        "calendar_item_metadata",
        "music_projects",
        "media_items",
        "community_perspectives",
    }

    if table_name not in allowed or not phase3a_table_exists(table_name):
        return []

    columns = phase3a_table_columns(table_name)

    if "updated_at" in columns:
        order_sql = "updated_at DESC"
    elif "created_at" in columns:
        order_sql = "created_at DESC"
    elif "id" in columns:
        order_sql = "id DESC"
    else:
        order_sql = "1"

    try:
        rows = fetch_all(
            f"""
            SELECT *
            FROM {table_name}
            ORDER BY {order_sql}
            LIMIT :limit
            """,
            {"limit": limit},
        )
        return [phase3a_row_to_dict(row) for row in rows]
    except Exception:
        return []


def phase3a_tokens(text_value):
    import re

    stop_words = {
        "the", "and", "for", "with", "from", "that", "this", "what", "who",
        "where", "when", "why", "how", "was", "were", "are", "is", "did",
        "does", "do", "a", "an", "to", "of", "in", "on", "at", "it", "as",
        "about", "tell", "me", "show", "list", "give", "ledger", "litefeet",
    }

    words = re.findall(r"[a-z0-9']{2,}", (text_value or "").lower())
    return [word for word in words if word not in stop_words]


def phase3a_compact_text(value, max_length=260):
    value = str(value or "").strip()

    if len(value) <= max_length:
        return value

    return value[: max_length - 3].rstrip() + "..."


def phase3a_record_title(table_name, row):
    if table_name == "dancer_profiles":
        return row.get("dance_name") or row.get("real_name") or f"Profile #{row.get('id')}"

    if table_name == "battle_records":
        one = row.get("competitor_one") or "Competitor 1"
        two = row.get("competitor_two") or "Competitor 2"
        return f"{one} vs {two}"

    if table_name == "calendar_item_metadata":
        submission_id = row.get("submission_id")
        if submission_id:
            event_rows = fetch_all(
                """
                SELECT title
                FROM submissions
                WHERE id = :submission_id
                LIMIT 1
                """,
                {"submission_id": submission_id},
            )
            if event_rows:
                return event_rows[0]["title"] or f"Calendar item #{submission_id}"
        return f"Calendar metadata #{row.get('id')}"

    if table_name == "community_perspectives":
        return row.get("review_label") or f"Community perspective #{row.get('id')}"

    return (
        row.get("title")
        or row.get("name")
        or row.get("track_title")
        or row.get("project_title")
        or f"{table_name} #{row.get('id')}"
    )


def phase3a_record_status(table_name, row):
    raw_status = (
        row.get("review_status")
        or row.get("perspective_status")
        or row.get("status")
        or row.get("community_input_status")
        or ""
    )

    status = str(raw_status or "").strip()

    lowered = status.lower()

    if "verified" in lowered:
        return "Verified"

    if "community supported" in lowered:
        return "Community Supported"

    if "debated" in lowered or "disputed" in lowered:
        return "Debated"

    if "needs" in lowered or "pending" in lowered:
        return "Needs Verification"

    if status:
        return status

    if table_name in {"submissions", "battle_records", "community_perspectives"}:
        return "Pending Review"

    return "Unknown"


def phase3a_record_type_label(table_name, row):
    labels = {
        "submissions": row.get("submission_type") or "Ledger Submission",
        "dancer_profiles": "Profile",
        "battle_records": "Battle Record",
        "calendar_item_metadata": "Calendar Metadata",
        "music_projects": "Music Project",
        "media_items": "Media Item",
        "community_perspectives": "Community Perspective",
    }

    return labels.get(table_name, "Ledger Record")


def phase3a_record_snippet(table_name, row):
    priority_fields = [
        "bio",
        "details_json",
        "perspective_text",
        "description",
        "event_details",
        "judges_text",
        "winner",
        "official_winner",
        "related_to",
        "team_affiliation",
        "borough",
        "venue_name",
        "calendar_type",
        "artist_name",
        "platform",
        "source_url",
        "url",
    ]

    parts = []

    for field in priority_fields:
        value = row.get(field)
        if value:
            parts.append(str(value))

    if not parts:
        for key, value in row.items():
            if key == "id" or value in (None, ""):
                continue
            parts.append(str(value))
            if len(parts) >= 4:
                break

    return phase3a_compact_text(" | ".join(parts), 320)


def phase3a_record_url(table_name, row):
    try:
        if table_name == "submissions":
            if row.get("submission_type") == "event":
                return url_for("event_detail", event_id=row.get("id"))
            return url_for("verify_submission", submission_id=row.get("id"))

        if table_name == "dancer_profiles":
            if row.get("profile_slug"):
                return url_for("dancer_profile_detail", profile_slug=row.get("profile_slug"))
            return f"/dancers/{row.get('id')}"

        if table_name == "battle_records":
            return url_for("battle_record_detail_phase2", battle_id=row.get("id"))

        if table_name == "calendar_item_metadata" and row.get("submission_id"):
            return url_for("event_detail", event_id=row.get("submission_id"))

        if table_name == "community_perspectives":
            return url_for("community_perspective_detail_phase2g", perspective_id=row.get("id"))

        if table_name in {"music_projects", "media_items"}:
            return url_for("litefeet_music")
    except Exception:
        pass

    return ""


def phase3a_record_source_url(row):
    return row.get("source_url") or row.get("url") or row.get("video_url") or row.get("flyer_url") or ""


def phase3a_search_ledger(question, limit=8):
    ensure_phase2_ledger_tables()

    phase2g_helper = globals().get("ensure_phase2g_community_perspective_columns")
    if callable(phase2g_helper):
        try:
            phase2g_helper()
        except Exception:
            pass

    tokens = phase3a_tokens(question)
    if not tokens:
        return []

    search_tables = [
        "submissions",
        "dancer_profiles",
        "battle_records",
        "calendar_item_metadata",
        "music_projects",
        "media_items",
        "community_perspectives",
    ]

    scored = []

    for table_name in search_tables:
        for row in phase3a_fetch_recent_rows(table_name):
            title = phase3a_record_title(table_name, row)
            snippet = phase3a_record_snippet(table_name, row)

            title_text = title.lower()
            full_text = " ".join(str(value or "") for value in row.values()).lower()

            score = 0

            for token in tokens:
                if token in title_text:
                    score += 8
                if token in full_text:
                    score += 2

            if score <= 0:
                continue

            status = phase3a_record_status(table_name, row)

            if status in {"Verified", "Community Supported"}:
                score += 2

            if status in {"Debated", "Needs Verification", "Pending Review"}:
                score += 1

            scored.append(
                {
                    "score": score,
                    "table": table_name,
                    "id": row.get("id"),
                    "title": title,
                    "type_label": phase3a_record_type_label(table_name, row),
                    "status": status,
                    "snippet": snippet,
                    "url": phase3a_record_url(table_name, row),
                    "source_url": phase3a_record_source_url(row),
                }
            )

    scored.sort(key=lambda item: item["score"], reverse=True)

    unique = []
    seen = set()

    for item in scored:
        key = (item["table"], item["id"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)

        if len(unique) >= limit:
            break

    return unique


def phase3a_build_ask_answer(question, results):
    if not results:
        return (
            "I do not have a strong Ledger match for that yet.\n\n"
            "Status: Unknown / Needs Verification\n\n"
            "What this means: the Ledger does not currently have enough structured records, source links, "
            "or community perspectives connected to answer this confidently. This should be treated as an open research item."
        )

    verified_count = sum(1 for item in results if item["status"] in {"Verified", "Community Supported"})
    debated_count = sum(1 for item in results if item["status"] in {"Debated", "Needs Verification", "Pending Review"})

    lines = [
        "Here is what I found in the Ledger:",
        "",
        f"Question: {question}",
        "",
        f"Strong / supported matches: {verified_count}",
        f"Needs context / review matches: {debated_count}",
        "",
    ]

    for index, item in enumerate(results, start=1):
        lines.append(f"{index}. {item['title']}")
        lines.append(f"   Type: {item['type_label']}")
        lines.append(f"   Ledger status: {item['status']}")

        if item["snippet"]:
            lines.append(f"   Context: {item['snippet']}")

        if item["url"]:
            lines.append(f"   Ledger link: {item['url']}")

        if item["source_url"]:
            lines.append(f"   Source/proof: {item['source_url']}")

        lines.append("")

    lines.append(
        "Read this as a Ledger search summary, not a final historical ruling. "
        "Verified and Community Supported records carry more weight. Debated, Pending Review, "
        "or Needs Verification records should be checked with sources or community confirmation."
    )

    return "\n".join(lines)


def phase3a_insert_dynamic(table_name, values):
    columns = phase3a_table_columns(table_name)
    clean_values = {key: value for key, value in values.items() if key in columns}

    if not clean_values:
        return None

    helper = (
        globals().get("phase2g_insert_and_get_id")
        or globals().get("phase2_safe_insert_and_get_id")
        or globals().get("phase2_insert_and_get_id")
        or globals().get("ledger_insert_and_get_id")
    )

    if callable(helper):
        return helper(table_name, clean_values)

    columns_sql = ", ".join(clean_values.keys())
    values_sql = ", ".join(f":{key}" for key in clean_values.keys())

    with engine.begin() as conn:
        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                clean_values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql})"),
            clean_values,
        )
        return result.lastrowid


def phase3a_insert_ask_message(conversation_id, role, message_text, source_summary=""):
    now_value = datetime.now().isoformat(timespec="seconds")

    return phase3a_insert_dynamic(
        "ask_messages",
        {
            "conversation_id": conversation_id,
            "sender": role,
            "role": role,
            "message_role": role,
            "sender_type": role,
            "message_text": message_text,
            "content": message_text,
            "body": message_text,
            "source_summary": source_summary,
            "created_at": now_value,
            "updated_at": now_value,
        },
    )


@app.route("/ask/search", methods=["POST"])
def ask_ledger_search_phase3a():
    ensure_phase2_ledger_tables()

    user = current_user()
    is_admin = bool(session.get("admin_logged_in"))

    if not user and not is_admin:
        return redirect(url_for("account_login", next=url_for("ask_archive")))

    question = request.form.get("question", "").strip()

    if len(question) < 2:
        return redirect(url_for("ask_archive"))

    results = phase3a_search_ledger(question)
    answer = phase3a_build_ask_answer(question, results)

    now_value = datetime.now().isoformat(timespec="seconds")
    visitor_key = ""

    try:
        visitor_key = ask_beta_user_key()
    except Exception:
        visitor_key = session.get("visitor_key", "")

    if isinstance(visitor_key, (tuple, list)):
        visitor_key = next((str(item) for item in visitor_key if item), "")

    visitor_key = str(visitor_key or "")

    conversation_id = phase3a_insert_dynamic(
        "ask_conversations",
        {
            "user_id": user["id"] if user else None,
            "visitor_key": visitor_key,
            "title": phase3a_compact_text(question, 120),
            "status": "answered" if results else "needs_review",
            "created_at": now_value,
            "updated_at": now_value,
        },
    )

    source_summary = json.dumps(results, ensure_ascii=False)

    phase3a_insert_ask_message(conversation_id, "user", question)
    phase3a_insert_ask_message(conversation_id, "assistant", answer, source_summary)

    return redirect(url_for("ask_conversation_detail", conversation_id=conversation_id))


# --- Compatibility alias for older account routes ---
def get_current_user():
    return current_user()


# --- Phase 3A hotfix: dancer profile schema compatibility ---
def phase3a_hotfix_table_columns(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase3a_hotfix_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase3a_hotfix_add_column(conn, table_name, column_name, column_type="TEXT"):
    existing = phase3a_hotfix_table_columns(conn, table_name)

    if column_name in existing:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_type}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"))


def ensure_phase3a_profile_columns():
    with engine.begin() as conn:
        if not phase3a_hotfix_table_exists(conn, "dancer_profiles"):
            return

        for column_name in [
            "role_tags",
            "profile_slug",
            "recent_battle",
            "aliases",
            "era",
            "style_notes",
            "signature_moves",
            "battle_history",
            "legacy_notes",
        ]:
            phase3a_hotfix_add_column(conn, "dancer_profiles", column_name, "TEXT")


try:
    ensure_phase3a_profile_columns()
except Exception as exc:
    print(f"Phase 3A profile schema hotfix skipped: {exc}")


# --- Phase 3B Ask ranking and answer quality ---
def phase3b_parse_details_json(value):
    if not value:
        return ""

    try:
        parsed = json.loads(value)
    except Exception:
        return str(value)

    parts = []

    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                label = item.get("label") or item.get("name") or ""
                item_value = item.get("value") or item.get("text") or ""
                if item_value:
                    if label:
                        parts.append(f"{label}: {item_value}")
                    else:
                        parts.append(str(item_value))
            elif item:
                parts.append(str(item))

    elif isinstance(parsed, dict):
        for key, item_value in parsed.items():
            if item_value:
                parts.append(f"{key}: {item_value}")

    else:
        parts.append(str(parsed))

    return " | ".join(parts)


def phase3b_normalized_text(value):
    import re

    value = str(value or "").lower()
    value = re.sub(r"[^a-z0-9'\s]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def phase3b_status_weight(status):
    status = str(status or "").lower()

    if "verified" in status:
        return 10

    if "community supported" in status:
        return 8

    if "debated" in status or "disputed" in status:
        return 5

    if "needs" in status:
        return 3

    if "pending" in status:
        return 2

    return 1


def phase3b_table_weight(table_name):
    weights = {
        "submissions": 6,
        "dancer_profiles": 8,
        "battle_records": 9,
        "calendar_item_metadata": 6,
        "music_projects": 6,
        "media_items": 5,
        "community_perspectives": 7,
    }

    return weights.get(table_name, 1)


def phase3b_row_search_text(table_name, row):
    values = []

    for key, value in row.items():
        if value in (None, ""):
            continue

        if key == "details_json":
            values.append(phase3b_parse_details_json(value))
        else:
            values.append(str(value))

    if table_name == "calendar_item_metadata" and row.get("submission_id"):
        try:
            event_rows = fetch_all(
                """
                SELECT *
                FROM submissions
                WHERE id = :submission_id
                LIMIT 1
                """,
                {"submission_id": row.get("submission_id")},
            )
            if event_rows:
                event_row = phase3a_row_to_dict(event_rows[0])
                values.extend(str(value or "") for value in event_row.values())
        except Exception:
            pass

    return " ".join(values)


def phase3a_record_url(table_name, row):
    try:
        if table_name == "submissions":
            if row.get("submission_type") == "event":
                return url_for("event_detail", event_id=row.get("id"))
            return url_for("verify_claim_detail", submission_id=row.get("id"))

        if table_name == "dancer_profiles":
            if row.get("profile_slug"):
                return url_for("dancer_profile_detail", profile_slug=row.get("profile_slug"))
            return url_for("dancer_profile_detail_by_id", dancer_id=row.get("id"))

        if table_name == "battle_records":
            return url_for("battle_record_detail_phase2", battle_id=row.get("id"))

        if table_name == "calendar_item_metadata" and row.get("submission_id"):
            return url_for("event_detail", event_id=row.get("submission_id"))

        if table_name == "community_perspectives":
            return url_for("community_perspective_detail_phase2g", perspective_id=row.get("id"))

        if table_name in {"music_projects", "media_items"}:
            if row.get("id") and table_name == "media_items":
                return url_for("music_release_detail", item_id=row.get("id"))
            return url_for("litefeet_music")
    except Exception:
        pass

    return ""


def phase3a_record_snippet(table_name, row):
    priority_fields = [
        "bio",
        "details_json",
        "perspective_text",
        "description",
        "event_details",
        "judges_text",
        "winner",
        "official_winner",
        "related_to",
        "team_affiliation",
        "borough",
        "venue_name",
        "calendar_type",
        "artist_name",
        "platform",
        "source_url",
        "url",
    ]

    parts = []

    for field in priority_fields:
        value = row.get(field)

        if not value:
            continue

        if field == "details_json":
            value = phase3b_parse_details_json(value)

        if value:
            parts.append(str(value))

    if not parts:
        for key, value in row.items():
            if key == "id" or value in (None, ""):
                continue
            parts.append(str(value))
            if len(parts) >= 4:
                break

    return phase3a_compact_text(" | ".join(parts), 420)


def phase3a_search_ledger(question, limit=10):
    ensure_phase2_ledger_tables()

    profile_helper = globals().get("ensure_phase3a_profile_columns")
    if callable(profile_helper):
        try:
            profile_helper()
        except Exception:
            pass

    phase2g_helper = globals().get("ensure_phase2g_community_perspective_columns")
    if callable(phase2g_helper):
        try:
            phase2g_helper()
        except Exception:
            pass

    tokens = phase3a_tokens(question)
    normalized_question = phase3b_normalized_text(question)

    if not tokens:
        return []

    search_tables = [
        "battle_records",
        "dancer_profiles",
        "submissions",
        "community_perspectives",
        "calendar_item_metadata",
        "music_projects",
        "media_items",
    ]

    scored = []

    for table_name in search_tables:
        for row in phase3a_fetch_recent_rows(table_name, limit=500):
            title = phase3a_record_title(table_name, row)
            snippet = phase3a_record_snippet(table_name, row)
            search_text = phase3b_row_search_text(table_name, row)

            normalized_title = phase3b_normalized_text(title)
            normalized_search_text = phase3b_normalized_text(search_text)

            score = 0

            if normalized_question and normalized_question in normalized_title:
                score += 40

            if normalized_question and normalized_question in normalized_search_text:
                score += 25

            matched_tokens = 0

            for token in tokens:
                if token in normalized_title:
                    score += 12
                    matched_tokens += 1
                elif token in normalized_search_text:
                    score += 4
                    matched_tokens += 1

            if matched_tokens == len(tokens):
                score += 18

            if matched_tokens >= max(1, len(tokens) - 1):
                score += 8

            if score <= 0:
                continue

            status = phase3a_record_status(table_name, row)
            score += phase3b_status_weight(status)
            score += phase3b_table_weight(table_name)

            source_url = phase3a_record_source_url(row)

            if source_url:
                score += 3

            scored.append(
                {
                    "score": score,
                    "table": table_name,
                    "id": row.get("id"),
                    "title": title,
                    "type_label": phase3a_record_type_label(table_name, row),
                    "status": status,
                    "snippet": snippet,
                    "url": phase3a_record_url(table_name, row),
                    "source_url": source_url,
                    "matched_tokens": matched_tokens,
                }
            )

    scored.sort(
        key=lambda item: (
            item["score"],
            phase3b_status_weight(item["status"]),
            item["matched_tokens"],
        ),
        reverse=True,
    )

    unique = []
    seen = set()

    for item in scored:
        key = (item["table"], item["id"])

        if key in seen:
            continue

        seen.add(key)
        unique.append(item)

        if len(unique) >= limit:
            break

    return unique


def phase3b_group_results(results):
    groups = {
        "Verified / Community Supported": [],
        "Debated / Needs Verification": [],
        "Other Matches": [],
    }

    for item in results:
        status = item.get("status", "")

        if status in {"Verified", "Community Supported"}:
            groups["Verified / Community Supported"].append(item)
        elif status in {"Debated", "Needs Verification", "Pending Review"}:
            groups["Debated / Needs Verification"].append(item)
        else:
            groups["Other Matches"].append(item)

    return groups


def phase3a_build_ask_answer(question, results):
    if not results:
        return (
            "I could not find a strong Ledger match for that yet.\n\n"
            "Ledger status: Unknown / Needs Verification\n\n"
            "What this means: the Ledger does not currently have enough structured records, source links, "
            "or community perspectives connected to answer this confidently.\n\n"
            "Best next step: submit a source, flyer, video, correction, or community perspective so this can become a reviewable Ledger record."
        )

    groups = phase3b_group_results(results)

    strong_count = len(groups["Verified / Community Supported"])
    review_count = len(groups["Debated / Needs Verification"])

    lines = [
        "Ledger Search Result",
        "",
        f"Question: {question}",
        "",
        f"Supported matches: {strong_count}",
        f"Needs review/context matches: {review_count}",
        "",
    ]

    for group_name, group_items in groups.items():
        if not group_items:
            continue

        lines.append(group_name)
        lines.append("-" * len(group_name))

        for index, item in enumerate(group_items, start=1):
            lines.append(f"{index}. {item['title']}")
            lines.append(f"   Type: {item['type_label']}")
            lines.append(f"   Status: {item['status']}")

            if item["snippet"]:
                lines.append(f"   Context: {item['snippet']}")

            if item["url"]:
                lines.append(f"   Ledger record: {item['url']}")

            if item["source_url"]:
                lines.append(f"   Source/proof: {item['source_url']}")

            lines.append("")

    lines.append("How to read this:")
    lines.append(
        "Verified and Community Supported records carry the most weight. "
        "Debated, Pending Review, and Needs Verification records are included as context, "
        "but should not be treated as final until reviewed."
    )

    return "\n".join(lines)


# --- Phase 3C Ask source cards ---
def phase3c_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase3c_add_column_if_missing(conn, table_name, column_name, column_sql):
    existing_columns = phase3c_table_columns(conn, table_name)

    if column_name in existing_columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase3c_ask_source_columns():
    ensure_phase2_ledger_tables()

    with engine.begin() as conn:
        phase3c_add_column_if_missing(conn, "ask_messages", "source_summary", "TEXT")


def phase3c_safe_json_loads(value, fallback=None):
    if fallback is None:
        fallback = []

    if not value:
        return fallback

    try:
        parsed = json.loads(value)
    except Exception:
        return fallback

    return parsed


def phase3c_status_class(status):
    status = str(status or "").lower()

    if "verified" in status:
        return "verified"

    if "community supported" in status:
        return "community-supported"

    if "debated" in status or "disputed" in status:
        return "debated"

    if "needs" in status or "pending" in status:
        return "needs-review"

    return "unknown"


def ask_source_cards_for_conversation(conversation_id):
    ensure_phase3c_ask_source_columns()

    rows = fetch_all(
        """
        SELECT *
        FROM ask_messages
        WHERE conversation_id = :conversation_id
        ORDER BY id DESC
        """,
        {"conversation_id": conversation_id},
    )

    source_cards = []

    for row in rows:
        row_dict = phase3a_row_to_dict(row) if "phase3a_row_to_dict" in globals() else dict(row._mapping)

        source_summary = row_dict.get("source_summary")
        parsed = phase3c_safe_json_loads(source_summary, [])

        if not isinstance(parsed, list):
            continue

        for item in parsed:
            if not isinstance(item, dict):
                continue

            source_cards.append(
                {
                    "title": item.get("title") or "Ledger record",
                    "type_label": item.get("type_label") or item.get("table") or "Ledger Record",
                    "status": item.get("status") or "Unknown",
                    "status_class": phase3c_status_class(item.get("status")),
                    "snippet": item.get("snippet") or "",
                    "url": item.get("url") or "",
                    "source_url": item.get("source_url") or "",
                    "score": item.get("score") or 0,
                }
            )

        if source_cards:
            break

    return source_cards


@app.context_processor
def inject_phase3c_ask_source_helpers():
    return {
        "ask_source_cards_for_conversation": ask_source_cards_for_conversation,
        "phase3c_status_class": phase3c_status_class,
    }


try:
    ensure_phase3c_ask_source_columns()
except Exception as exc:
    print(f"Phase 3C Ask source-card schema setup skipped: {exc}")


# --- Phase 3D Ask filter controls ---
def phase3d_allowed_scopes():
    return {
        "all": {
            "label": "All Ledger",
            "tables": [
                "battle_records",
                "dancer_profiles",
                "submissions",
                "community_perspectives",
                "calendar_item_metadata",
                "music_projects",
                "media_items",
            ],
        },
        "battles": {
            "label": "Battles",
            "tables": [
                "battle_records",
                "submissions",
                "community_perspectives",
                "media_items",
            ],
        },
        "profiles": {
            "label": "Profiles / People",
            "tables": [
                "dancer_profiles",
                "community_perspectives",
                "submissions",
                "media_items",
            ],
        },
        "calendar": {
            "label": "Calendar",
            "tables": [
                "calendar_item_metadata",
                "submissions",
                "community_perspectives",
            ],
        },
        "music": {
            "label": "Music",
            "tables": [
                "music_projects",
                "media_items",
                "submissions",
                "community_perspectives",
            ],
        },
        "community": {
            "label": "Community Context",
            "tables": [
                "community_perspectives",
                "submissions",
                "dancer_profiles",
                "battle_records",
            ],
        },
        "review": {
            "label": "Verification / Review",
            "tables": [
                "submissions",
                "community_perspectives",
                "battle_records",
                "calendar_item_metadata",
            ],
        },
    }


def phase3d_current_scope(default="all"):
    try:
        selected = request.form.get("ask_scope") or request.args.get("ask_scope") or default
    except Exception:
        selected = default

    selected = str(selected or default).strip().lower()

    if selected not in phase3d_allowed_scopes():
        selected = default

    return selected


def phase3d_scope_label(scope):
    scopes = phase3d_allowed_scopes()
    return scopes.get(scope, scopes["all"])["label"]


def phase3d_scope_tables(scope):
    scopes = phase3d_allowed_scopes()
    return scopes.get(scope, scopes["all"])["tables"]


@app.context_processor
def inject_phase3d_ask_filter_options():
    scopes = phase3d_allowed_scopes()

    return {
        "ask_scope_options": [
            {"value": key, "label": value["label"]}
            for key, value in scopes.items()
        ],
        "phase3d_current_scope": phase3d_current_scope,
        "phase3d_scope_label": phase3d_scope_label,
    }


def phase3a_search_ledger(question, limit=10):
    ensure_phase2_ledger_tables()

    profile_helper = globals().get("ensure_phase3a_profile_columns")
    if callable(profile_helper):
        try:
            profile_helper()
        except Exception:
            pass

    phase2g_helper = globals().get("ensure_phase2g_community_perspective_columns")
    if callable(phase2g_helper):
        try:
            phase2g_helper()
        except Exception:
            pass

    phase3c_helper = globals().get("ensure_phase3c_ask_source_columns")
    if callable(phase3c_helper):
        try:
            phase3c_helper()
        except Exception:
            pass

    tokens = phase3a_tokens(question)
    normalized_question = phase3b_normalized_text(question) if "phase3b_normalized_text" in globals() else " ".join(tokens)
    selected_scope = phase3d_current_scope()
    search_tables = phase3d_scope_tables(selected_scope)

    if not tokens:
        return []

    scored = []

    for table_name in search_tables:
        for row in phase3a_fetch_recent_rows(table_name, limit=500):
            title = phase3a_record_title(table_name, row)
            snippet = phase3a_record_snippet(table_name, row)

            if "phase3b_row_search_text" in globals():
                search_text = phase3b_row_search_text(table_name, row)
            else:
                search_text = " ".join(str(value or "") for value in row.values())

            normalized_title = phase3b_normalized_text(title) if "phase3b_normalized_text" in globals() else title.lower()
            normalized_search_text = phase3b_normalized_text(search_text) if "phase3b_normalized_text" in globals() else search_text.lower()

            score = 0

            if normalized_question and normalized_question in normalized_title:
                score += 40

            if normalized_question and normalized_question in normalized_search_text:
                score += 25

            matched_tokens = 0

            for token in tokens:
                if token in normalized_title:
                    score += 12
                    matched_tokens += 1
                elif token in normalized_search_text:
                    score += 4
                    matched_tokens += 1

            if matched_tokens == len(tokens):
                score += 18

            if matched_tokens >= max(1, len(tokens) - 1):
                score += 8

            if score <= 0:
                continue

            status = phase3a_record_status(table_name, row)

            if "phase3b_status_weight" in globals():
                score += phase3b_status_weight(status)

            if "phase3b_table_weight" in globals():
                score += phase3b_table_weight(table_name)

            source_url = phase3a_record_source_url(row)

            if source_url:
                score += 3

            scored.append(
                {
                    "score": score,
                    "scope": selected_scope,
                    "scope_label": phase3d_scope_label(selected_scope),
                    "table": table_name,
                    "id": row.get("id"),
                    "title": title,
                    "type_label": phase3a_record_type_label(table_name, row),
                    "status": status,
                    "snippet": snippet,
                    "url": phase3a_record_url(table_name, row),
                    "source_url": source_url,
                    "matched_tokens": matched_tokens,
                }
            )

    scored.sort(
        key=lambda item: (
            item["score"],
            phase3b_status_weight(item["status"]) if "phase3b_status_weight" in globals() else 0,
            item["matched_tokens"],
        ),
        reverse=True,
    )

    unique = []
    seen = set()

    for item in scored:
        key = (item["table"], item["id"])

        if key in seen:
            continue

        seen.add(key)
        unique.append(item)

        if len(unique) >= limit:
            break

    return unique


def phase3a_build_ask_answer(question, results):
    selected_scope = phase3d_current_scope()
    scope_label = phase3d_scope_label(selected_scope)

    if not results:
        return (
            "I could not find a strong Ledger match for that yet.\n\n"
            f"Search scope: {scope_label}\n"
            "Ledger status: Unknown / Needs Verification\n\n"
            "What this means: the Ledger does not currently have enough structured records, source links, "
            "or community perspectives connected to answer this confidently.\n\n"
            "Best next step: submit a source, flyer, video, correction, or community perspective so this can become a reviewable Ledger record."
        )

    if "phase3b_group_results" in globals():
        groups = phase3b_group_results(results)
    else:
        groups = {
            "Ledger Matches": results,
        }

    strong_count = len(groups.get("Verified / Community Supported", []))
    review_count = len(groups.get("Debated / Needs Verification", []))

    lines = [
        "Ledger Search Result",
        "",
        f"Question: {question}",
        f"Search scope: {scope_label}",
        "",
        f"Supported matches: {strong_count}",
        f"Needs review/context matches: {review_count}",
        "",
    ]

    for group_name, group_items in groups.items():
        if not group_items:
            continue

        lines.append(group_name)
        lines.append("-" * len(group_name))

        for index, item in enumerate(group_items, start=1):
            lines.append(f"{index}. {item['title']}")
            lines.append(f"   Type: {item['type_label']}")
            lines.append(f"   Status: {item['status']}")

            if item.get("scope_label"):
                lines.append(f"   Scope: {item['scope_label']}")

            if item["snippet"]:
                lines.append(f"   Context: {item['snippet']}")

            if item["url"]:
                lines.append(f"   Ledger record: {item['url']}")

            if item["source_url"]:
                lines.append(f"   Source/proof: {item['source_url']}")

            lines.append("")

    lines.append("How to read this:")
    lines.append(
        "Verified and Community Supported records carry the most weight. "
        "Debated, Pending Review, and Needs Verification records are included as context, "
        "but should not be treated as final until reviewed."
    )

    return "\n".join(lines)


# --- Phase 3E Ask feedback ---
def ensure_phase3e_ask_feedback_table():
    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS ask_feedback (
                    id SERIAL PRIMARY KEY,
                    conversation_id INTEGER,
                    message_id INTEGER,
                    user_id INTEGER,
                    visitor_key TEXT,
                    rating_label TEXT,
                    feedback_text TEXT,
                    created_at TEXT
                )
                """)
            )
        else:
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS ask_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id INTEGER,
                    message_id INTEGER,
                    user_id INTEGER,
                    visitor_key TEXT,
                    rating_label TEXT,
                    feedback_text TEXT,
                    created_at TEXT
                )
                """)
            )


def phase3e_insert_feedback(values):
    ensure_phase3e_ask_feedback_table()

    columns = list(values.keys())
    columns_sql = ", ".join(columns)
    values_sql = ", ".join(f":{column}" for column in columns)

    with engine.begin() as conn:
        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO ask_feedback ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO ask_feedback ({columns_sql}) VALUES ({values_sql})"),
            values,
        )
        return result.lastrowid


def phase3e_visitor_key():
    key = ""

    try:
        key = ask_beta_user_key()
    except Exception:
        key = session.get("visitor_key", "")

    if isinstance(key, (tuple, list)):
        key = next((str(item) for item in key if item), "")

    return str(key or "")


def fetch_ask_feedback_for_conversation(conversation_id):
    ensure_phase3e_ask_feedback_table()

    return fetch_all(
        """
        SELECT *
        FROM ask_feedback
        WHERE conversation_id = :conversation_id
        ORDER BY created_at DESC, id DESC
        """,
        {"conversation_id": conversation_id},
    )


def fetch_latest_assistant_message_id(conversation_id):
    ensure_phase2_ledger_tables()

    columns = set()

    try:
        with engine.connect() as conn:
            if "ledger_table_columns" in globals():
                columns = ledger_table_columns(conn, "ask_messages")
            elif maintenance_uses_postgres():
                rows = conn.execute(
                    text("""
                        SELECT column_name
                        FROM information_schema.columns
                        WHERE table_name = 'ask_messages'
                    """)
                ).fetchall()
                columns = {row[0] for row in rows}
            else:
                rows = conn.execute(text("PRAGMA table_info(ask_messages)")).fetchall()
                columns = {row[1] for row in rows}
    except Exception:
        columns = set()

    role_clauses = []

    for column_name in ["sender", "role", "message_role", "sender_type"]:
        if column_name in columns:
            role_clauses.append(f"{column_name} = 'assistant'")

    if role_clauses:
        role_sql = " OR ".join(role_clauses)
        query = f"""
            SELECT id
            FROM ask_messages
            WHERE conversation_id = :conversation_id
              AND ({role_sql})
            ORDER BY id DESC
            LIMIT 1
        """
    else:
        query = """
            SELECT id
            FROM ask_messages
            WHERE conversation_id = :conversation_id
            ORDER BY id DESC
            LIMIT 1
        """

    rows = fetch_all(query, {"conversation_id": conversation_id})
    return rows[0]["id"] if rows else None


@app.context_processor
def inject_phase3e_ask_feedback_helpers():
    return {
        "ask_feedback_for_conversation": fetch_ask_feedback_for_conversation,
        "latest_assistant_message_id": fetch_latest_assistant_message_id,
    }


@app.route("/ask/conversations/<int:conversation_id>/feedback", methods=["POST"])
def submit_ask_feedback_phase3e(conversation_id):
    ensure_phase3e_ask_feedback_table()

    conversation = None

    if "fetch_ask_conversation" in globals():
        try:
            conversation = fetch_ask_conversation(conversation_id)
        except Exception:
            conversation = None

    if not conversation:
        rows = fetch_all(
            """
            SELECT *
            FROM ask_conversations
            WHERE id = :conversation_id
            LIMIT 1
            """,
            {"conversation_id": conversation_id},
        )
        conversation = rows[0] if rows else None

    if not conversation:
        return redirect(url_for("ask_archive"))

    user = current_user()
    is_admin = bool(session.get("admin_logged_in"))

    can_view = is_admin

    if "can_view_ask_conversation" in globals():
        try:
            can_view = can_view or bool(can_view_ask_conversation(conversation))
        except Exception:
            can_view = can_view or bool(user)
    else:
        can_view = can_view or bool(user)

    if not can_view:
        return redirect(url_for("account_login", next=url_for("ask_conversation_detail", conversation_id=conversation_id)))

    rating_label = request.form.get("rating_label", "").strip()
    feedback_text = request.form.get("feedback_text", "").strip()
    message_id = request.form.get("message_id", "").strip()

    allowed = {
        "Helpful",
        "Wrong",
        "Missing Context",
        "Needs Review",
    }

    if rating_label not in allowed:
        rating_label = "Needs Review"

    try:
        message_id_value = int(message_id) if message_id else None
    except Exception:
        message_id_value = None

    if not message_id_value:
        message_id_value = fetch_latest_assistant_message_id(conversation_id)

    phase3e_insert_feedback(
        {
            "conversation_id": conversation_id,
            "message_id": message_id_value,
            "user_id": user["id"] if user else None,
            "visitor_key": phase3e_visitor_key(),
            "rating_label": rating_label,
            "feedback_text": feedback_text,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
    )

    return redirect(url_for("ask_conversation_detail", conversation_id=conversation_id))


try:
    ensure_phase3e_ask_feedback_table()
except Exception as exc:
    print(f"Phase 3E Ask feedback setup skipped: {exc}")


# --- Phase 3F admin Ask feedback review ---
def phase3f_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase3f_add_column_if_missing(conn, table_name, column_name, column_sql):
    existing_columns = phase3f_table_columns(conn, table_name)

    if column_name in existing_columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase3f_ask_feedback_admin_columns():
    ensure_phase3e_ask_feedback_table()

    with engine.begin() as conn:
        phase3f_add_column_if_missing(conn, "ask_feedback", "feedback_status", "TEXT")
        phase3f_add_column_if_missing(conn, "ask_feedback", "admin_note", "TEXT")
        phase3f_add_column_if_missing(conn, "ask_feedback", "updated_at", "TEXT")


def phase3f_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


@app.route("/admin/ask-feedback")
def admin_ask_feedback_phase3f():
    gate = phase3f_admin_required()
    if gate:
        return gate

    ensure_phase3f_ask_feedback_admin_columns()

    feedback_rows = fetch_all(
        """
        SELECT ask_feedback.*,
               ask_conversations.title AS conversation_title,
               ask_conversations.status AS conversation_status,
               ask_conversations.created_at AS conversation_created_at,
               archive_users.display_name AS user_display_name,
               archive_users.email AS user_email
        FROM ask_feedback
        LEFT JOIN ask_conversations
          ON ask_feedback.conversation_id = ask_conversations.id
        LEFT JOIN archive_users
          ON ask_feedback.user_id = archive_users.id
        ORDER BY
            COALESCE(ask_feedback.updated_at, ask_feedback.created_at, '') DESC,
            ask_feedback.id DESC
        LIMIT 200
        """,
        {},
    )

    feedback_counts = fetch_all(
        """
        SELECT
            COALESCE(feedback_status, 'New') AS feedback_status,
            COUNT(*) AS count
        FROM ask_feedback
        GROUP BY COALESCE(feedback_status, 'New')
        ORDER BY count DESC
        """,
        {},
    )

    rating_counts = fetch_all(
        """
        SELECT
            COALESCE(rating_label, 'Unknown') AS rating_label,
            COUNT(*) AS count
        FROM ask_feedback
        GROUP BY COALESCE(rating_label, 'Unknown')
        ORDER BY count DESC
        """,
        {},
    )

    return render_template(
        "admin_ask_feedback.html",
        feedback_rows=feedback_rows,
        feedback_counts=feedback_counts,
        rating_counts=rating_counts,
    )


@app.route("/admin/ask-feedback/<int:feedback_id>/status", methods=["POST"])
def admin_ask_feedback_status_phase3f(feedback_id):
    gate = phase3f_admin_required()
    if gate:
        return gate

    ensure_phase3f_ask_feedback_admin_columns()

    feedback_status = request.form.get("feedback_status", "").strip()
    admin_note = request.form.get("admin_note", "").strip()

    allowed = {
        "New",
        "Reviewed",
        "Needs Fix",
        "Needs Context",
        "Converted to Review",
        "Ledgerd",
        "Dismissed",
    }

    if feedback_status not in allowed:
        feedback_status = "New"

    execute_query(
        """
        UPDATE ask_feedback
        SET feedback_status = :feedback_status,
            admin_note = :admin_note,
            updated_at = :updated_at
        WHERE id = :feedback_id
        """,
        {
            "feedback_status": feedback_status,
            "admin_note": admin_note,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "feedback_id": feedback_id,
        },
    )

    return redirect(url_for("admin_ask_feedback_phase3f"))


try:
    ensure_phase3f_ask_feedback_admin_columns()
except Exception as exc:
    print(f"Phase 3F Ask feedback admin setup skipped: {exc}")


# --- Phase 3G + 4A + 4B batch ---
def phase3g4_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


def phase3g4_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type='table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase3g4_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase3g4_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase3g4_table_exists(conn, table_name):
        return

    columns = phase3g4_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase4a_profile_claim_link_columns():
    ensure_phase2_ledger_tables()

    with engine.begin() as conn:
        if phase3g4_table_exists(conn, "archive_users"):
            phase3g4_add_column_if_missing(conn, "archive_users", "linked_profile_type", "TEXT")
            phase3g4_add_column_if_missing(conn, "archive_users", "linked_profile_id", "INTEGER")
            phase3g4_add_column_if_missing(conn, "archive_users", "profile_claim_status", "TEXT")
            phase3g4_add_column_if_missing(conn, "archive_users", "profile_claimed_at", "TEXT")
            phase3g4_add_column_if_missing(conn, "archive_users", "profile_edit_status", "TEXT")

        if phase3g4_table_exists(conn, "dancer_profiles"):
            phase3g4_add_column_if_missing(conn, "dancer_profiles", "claimed_by_user_id", "INTEGER")
            phase3g4_add_column_if_missing(conn, "dancer_profiles", "claimed_at", "TEXT")
            phase3g4_add_column_if_missing(conn, "dancer_profiles", "edit_access_status", "TEXT")


def phase3g4_insert_dynamic(table_name, values):
    with engine.begin() as conn:
        columns = phase3g4_table_columns(conn, table_name)
        clean_values = {key: value for key, value in values.items() if key in columns}

        if not clean_values:
            return None

        columns_sql = ", ".join(clean_values.keys())
        values_sql = ", ".join(f":{key}" for key in clean_values.keys())

        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                clean_values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO {table_name} ({columns_sql}) VALUES ({values_sql})"),
            clean_values,
        )
        return result.lastrowid


def phase3g4_update_dynamic(table_name, values, where_clause, where_params):
    with engine.begin() as conn:
        columns = phase3g4_table_columns(conn, table_name)
        clean_values = {key: value for key, value in values.items() if key in columns}

        if not clean_values:
            return

        set_sql = ", ".join(f"{key} = :{key}" for key in clean_values.keys())
        params = dict(clean_values)
        params.update(where_params)

        conn.execute(
            text(f"UPDATE {table_name} SET {set_sql} WHERE {where_clause}"),
            params,
        )


@app.route("/admin/ask-feedback/<int:feedback_id>/convert-to-review", methods=["POST"])
def admin_ask_feedback_convert_phase3g(feedback_id):
    gate = phase3g4_admin_required()
    if gate:
        return gate

    ensure_phase3f_ask_feedback_admin_columns()
    ensure_phase2g_community_perspective_columns()

    rows = fetch_all(
        """
        SELECT ask_feedback.*,
               ask_conversations.title AS conversation_title,
               ask_conversations.status AS conversation_status
        FROM ask_feedback
        LEFT JOIN ask_conversations
          ON ask_feedback.conversation_id = ask_conversations.id
        WHERE ask_feedback.id = :feedback_id
        LIMIT 1
        """,
        {"feedback_id": feedback_id},
    )

    if not rows:
        return redirect(url_for("admin_ask_feedback_phase3f"))

    feedback = rows[0]
    now_value = datetime.now().isoformat(timespec="seconds")

    review_label = request.form.get("review_label", "").strip()
    if not review_label:
        review_label = f"Ask Feedback: {feedback['rating_label'] or 'Needs Review'}"

    perspective_text = "\n".join(
        part for part in [
            f"Ask feedback rating: {feedback['rating_label'] or 'Needs Review'}",
            f"Conversation: {feedback['conversation_title'] or 'Untitled Ask conversation'}",
            f"Feedback: {feedback['feedback_text'] or 'No extra note provided.'}",
            f"Admin note: {request.form.get('admin_note', '').strip()}",
        ]
        if part
    )

    perspective_id = phase3g4_insert_dynamic(
        "community_perspectives",
        {
            "related_type": "ask_feedback",
            "related_id": feedback_id,
            "submission_id": None,
            "user_id": feedback["user_id"],
            "perspective_text": perspective_text,
            "source_url": "",
            "perspective_status": "Pending Review",
            "review_label": review_label,
            "submitter_name": "Ask Feedback",
            "submitter_contact": "",
            "anonymous_input": 0,
            "created_at": now_value,
            "updated_at": now_value,
        },
    )

    phase3g4_update_dynamic(
        "ask_feedback",
        {
            "feedback_status": "Converted to Review",
            "admin_note": f"Converted to community perspective #{perspective_id}" if perspective_id else "Converted to community perspective",
            "updated_at": now_value,
        },
        "id = :feedback_id",
        {"feedback_id": feedback_id},
    )

    return redirect(url_for("admin_ask_feedback_phase3f"))


@app.route("/admin/phase4/profile-claims/<int:claim_id>/approve-link", methods=["POST"])
def admin_phase4_approve_profile_claim_link(claim_id):
    gate = phase3g4_admin_required()
    if gate:
        return gate

    ensure_phase4a_profile_claim_link_columns()

    rows = fetch_all(
        """
        SELECT *
        FROM profile_claims
        WHERE id = :claim_id
        LIMIT 1
        """,
        {"claim_id": claim_id},
    )

    if not rows:
        return redirect(url_for("admin_phase2_moderation"))

    claim = rows[0]
    now_value = datetime.now().isoformat(timespec="seconds")

    user_id = claim["user_id"]
    profile_id = claim["profile_id"]
    profile_type = claim["profile_type"] or "dancer"

    if not user_id or not profile_id:
        return redirect(url_for("admin_phase2_moderation"))

    phase3g4_update_dynamic(
        "profile_claims",
        {
            "claim_status": "Approved",
            "reviewed_at": now_value,
            "updated_at": now_value,
        },
        "id = :claim_id",
        {"claim_id": claim_id},
    )

    if profile_type == "dancer":
        phase3g4_update_dynamic(
            "dancer_profiles",
            {
                "user_id": user_id,
                "claimed_by_user_id": user_id,
                "claimed_at": now_value,
                "edit_access_status": "Approved",
            },
            "id = :profile_id",
            {"profile_id": profile_id},
        )

    phase3g4_update_dynamic(
        "archive_users",
        {
            "linked_profile_type": profile_type,
            "linked_profile_id": profile_id,
            "profile_claim_status": "Approved",
            "profile_claimed_at": now_value,
            "profile_edit_status": "Approved",
        },
        "id = :user_id",
        {"user_id": user_id},
    )

    return redirect(url_for("admin_phase2_moderation"))


@app.route("/producers")
def producers_legacy_alias_phase4b():
    return redirect(url_for("producers"))


@app.route("/teams")
def teams_legacy_alias_phase4b():
    return redirect(url_for("teams"))


try:
    ensure_phase4a_profile_claim_link_columns()
except Exception as exc:
    print(f"Phase 4A profile claim link setup skipped: {exc}")


# --- Phase 4C + 4D + 4E profile owner batch ---
def phase4c_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


def phase4c_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase4c_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase4c_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase4c_table_exists(conn, table_name):
        return

    columns = phase4c_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase4c_profile_owner_tables():
    ensure_phase4a_profile_claim_link_columns()

    phase3a_profile_helper = globals().get("ensure_phase3a_profile_columns")
    if callable(phase3a_profile_helper):
        try:
            phase3a_profile_helper()
        except Exception:
            pass

    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS profile_edit_logs (
                    id SERIAL PRIMARY KEY,
                    profile_type TEXT,
                    profile_id INTEGER,
                    user_id INTEGER,
                    edit_action TEXT,
                    old_values_json TEXT,
                    new_values_json TEXT,
                    edit_status TEXT,
                    admin_note TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )
        else:
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS profile_edit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_type TEXT,
                    profile_id INTEGER,
                    user_id INTEGER,
                    edit_action TEXT,
                    old_values_json TEXT,
                    new_values_json TEXT,
                    edit_status TEXT,
                    admin_note TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )

        phase4c_add_column_if_missing(conn, "profile_edit_logs", "profile_type", "TEXT")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "profile_id", "INTEGER")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "user_id", "INTEGER")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "edit_action", "TEXT")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "old_values_json", "TEXT")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "new_values_json", "TEXT")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "edit_status", "TEXT")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "admin_note", "TEXT")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "created_at", "TEXT")
        phase4c_add_column_if_missing(conn, "profile_edit_logs", "updated_at", "TEXT")


def phase4c_row_to_dict(row):
    try:
        return dict(row._mapping)
    except Exception:
        return dict(row)


def phase4c_allowed_profile_fields():
    return {
        "dance_name": "Dance name",
        "real_name": "Real name",
        "team_affiliation": "Team affiliation",
        "borough_scene": "Borough / scene",
        "bio": "Bio",
        "source_url": "Source / reference link",
        "role_tags": "Role tags",
        "aliases": "Aliases",
        "era": "Era",
        "style_notes": "Style notes",
        "signature_moves": "Signature moves",
        "recent_battle": "Recent battle",
        "battle_history": "Battle history",
        "legacy_notes": "Legacy notes",
    }


def phase4c_fetch_profile_by_id(profile_id):
    rows = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE id = :profile_id
        LIMIT 1
        """,
        {"profile_id": profile_id},
    )
    return rows[0] if rows else None


def phase4c_current_user_linked_profile():
    ensure_phase4c_profile_owner_tables()

    user = current_user()

    if not user:
        return None

    user_id = user["id"]

    linked_profile_id = None
    linked_profile_type = "dancer"

    try:
        linked_profile_id = user["linked_profile_id"]
    except Exception:
        linked_profile_id = None

    try:
        linked_profile_type = user["linked_profile_type"] or "dancer"
    except Exception:
        linked_profile_type = "dancer"

    if linked_profile_id and linked_profile_type == "dancer":
        profile = phase4c_fetch_profile_by_id(linked_profile_id)
        if profile:
            return profile

    rows = fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE user_id = :user_id
           OR claimed_by_user_id = :user_id
        ORDER BY id ASC
        LIMIT 1
        """,
        {"user_id": user_id},
    )

    return rows[0] if rows else None


def phase4c_user_can_edit_profile(profile_id):
    if current_user_is_admin():
        return True

    user = current_user()

    if not user:
        return False

    profile = phase4c_fetch_profile_by_id(profile_id)

    if not profile:
        return False

    user_id = user["id"]

    approved_user_link = False

    try:
        approved_user_link = (
            int(user["linked_profile_id"] or 0) == int(profile_id)
            and str(user["profile_edit_status"] or "").lower() == "approved"
        )
    except Exception:
        approved_user_link = False

    approved_profile_link = False

    try:
        approved_profile_link = (
            int(profile["claimed_by_user_id"] or profile["user_id"] or 0) == int(user_id)
            and str(profile["edit_access_status"] or "").lower() == "approved"
        )
    except Exception:
        approved_profile_link = False

    direct_owner_match = False

    try:
        direct_owner_match = int(profile["user_id"] or 0) == int(user_id)
    except Exception:
        direct_owner_match = False

    return approved_user_link or approved_profile_link or direct_owner_match


def phase4c_insert_profile_edit_log(profile_id, user_id, old_values, new_values, edit_action="owner_update"):
    ensure_phase4c_profile_owner_tables()

    now_value = datetime.now().isoformat(timespec="seconds")

    with engine.begin() as conn:
        columns = phase4c_table_columns(conn, "profile_edit_logs")
        values = {
            "profile_type": "dancer",
            "profile_id": profile_id,
            "user_id": user_id,
            "edit_action": edit_action,
            "old_values_json": json.dumps(old_values, ensure_ascii=False),
            "new_values_json": json.dumps(new_values, ensure_ascii=False),
            "edit_status": "Logged",
            "admin_note": "",
            "created_at": now_value,
            "updated_at": now_value,
        }

        clean_values = {key: value for key, value in values.items() if key in columns}

        columns_sql = ", ".join(clean_values.keys())
        values_sql = ", ".join(f":{key}" for key in clean_values.keys())

        if maintenance_uses_postgres():
            conn.execute(
                text(f"INSERT INTO profile_edit_logs ({columns_sql}) VALUES ({values_sql})"),
                clean_values,
            )
        else:
            conn.execute(
                text(f"INSERT INTO profile_edit_logs ({columns_sql}) VALUES ({values_sql})"),
                clean_values,
            )


def phase4c_update_profile(profile_id, values):
    ensure_phase4c_profile_owner_tables()

    with engine.begin() as conn:
        columns = phase4c_table_columns(conn, "dancer_profiles")
        allowed = phase4c_allowed_profile_fields()
        clean_values = {
            key: value
            for key, value in values.items()
            if key in allowed and key in columns
        }

        if not clean_values:
            return

        clean_values["profile_id"] = profile_id

        set_sql = ", ".join(f"{key} = :{key}" for key in clean_values.keys() if key != "profile_id")
        conn.execute(
            text(f"UPDATE dancer_profiles SET {set_sql} WHERE id = :profile_id"),
            clean_values,
        )


@app.context_processor
def inject_phase4c_profile_owner_helpers():
    return {
        "phase4c_current_user_linked_profile": phase4c_current_user_linked_profile,
        "phase4c_user_can_edit_profile": phase4c_user_can_edit_profile,
        "phase4c_allowed_profile_fields": phase4c_allowed_profile_fields,
    }


@app.route("/account/profile-editor", methods=["GET", "POST"])
def account_profile_editor_phase4c():
    ensure_phase4c_profile_owner_tables()

    user = current_user()

    if not user:
        return redirect(url_for("account_login", next=url_for("account_profile_editor_phase4c")))

    profile = phase4c_current_user_linked_profile()

    if not profile:
        return render_template(
            "profile_owner_editor.html",
            profile=None,
            allowed_fields=phase4c_allowed_profile_fields(),
            saved=False,
            denied=False,
        )

    if not phase4c_user_can_edit_profile(profile["id"]):
        return render_template(
            "profile_owner_editor.html",
            profile=profile,
            allowed_fields=phase4c_allowed_profile_fields(),
            saved=False,
            denied=True,
        )

    saved = False

    if request.method == "POST":
        old_values = {}
        new_values = {}

        for field_name in phase4c_allowed_profile_fields():
            old_values[field_name] = profile[field_name] if field_name in profile.keys() else ""
            new_values[field_name] = request.form.get(field_name, "").strip()

        phase4c_update_profile(profile["id"], new_values)
        phase4c_insert_profile_edit_log(profile["id"], user["id"], old_values, new_values)

        return redirect(url_for("account_profile_editor_phase4c", saved="1"))

    saved = request.args.get("saved") == "1"
    profile = phase4c_current_user_linked_profile()

    return render_template(
        "profile_owner_editor.html",
        profile=profile,
        allowed_fields=phase4c_allowed_profile_fields(),
        saved=saved,
        denied=False,
    )


@app.route("/admin/profile-corrections")
def admin_profile_corrections_phase4e():
    gate = phase4c_admin_required()
    if gate:
        return gate

    ensure_phase4c_profile_owner_tables()

    edit_logs = fetch_all(
        """
        SELECT profile_edit_logs.*,
               dancer_profiles.dance_name,
               dancer_profiles.real_name,
               archive_users.display_name,
               archive_users.email
        FROM profile_edit_logs
        LEFT JOIN dancer_profiles
          ON profile_edit_logs.profile_id = dancer_profiles.id
        LEFT JOIN archive_users
          ON profile_edit_logs.user_id = archive_users.id
        ORDER BY profile_edit_logs.id DESC
        LIMIT 150
        """,
        {},
    )

    profile_claims = []
    dancer_suggestions = []
    dancer_flowers = []

    try:
        profile_claims = fetch_all(
            """
            SELECT *
            FROM profile_claims
            ORDER BY id DESC
            LIMIT 50
            """,
            {},
        )
    except Exception:
        profile_claims = []

    try:
        dancer_suggestions = fetch_all(
            """
            SELECT dancer_suggestions.*,
                   dancer_profiles.dance_name
            FROM dancer_suggestions
            LEFT JOIN dancer_profiles
              ON dancer_suggestions.dancer_id = dancer_profiles.id
            ORDER BY dancer_suggestions.id DESC
            LIMIT 50
            """,
            {},
        )
    except Exception:
        dancer_suggestions = []

    try:
        dancer_flowers = fetch_all(
            """
            SELECT dancer_flowers.*,
                   dancer_profiles.dance_name
            FROM dancer_flowers
            LEFT JOIN dancer_profiles
              ON dancer_flowers.dancer_id = dancer_profiles.id
            ORDER BY dancer_flowers.id DESC
            LIMIT 50
            """,
            {},
        )
    except Exception:
        dancer_flowers = []

    return render_template(
        "admin_profile_corrections.html",
        edit_logs=edit_logs,
        profile_claims=profile_claims,
        dancer_suggestions=dancer_suggestions,
        dancer_flowers=dancer_flowers,
    )


@app.route("/admin/profile-edit-logs/<int:log_id>/status", methods=["POST"])
def admin_profile_edit_log_status_phase4e(log_id):
    gate = phase4c_admin_required()
    if gate:
        return gate

    ensure_phase4c_profile_owner_tables()

    edit_status = request.form.get("edit_status", "").strip()
    admin_note = request.form.get("admin_note", "").strip()

    allowed = {
        "Logged",
        "Reviewed",
        "Needs Follow-up",
        "Approved",
        "Ledgerd",
        "Dismissed",
    }

    if edit_status not in allowed:
        edit_status = "Logged"

    execute_query(
        """
        UPDATE profile_edit_logs
        SET edit_status = :edit_status,
            admin_note = :admin_note,
            updated_at = :updated_at
        WHERE id = :log_id
        """,
        {
            "edit_status": edit_status,
            "admin_note": admin_note,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "log_id": log_id,
        },
    )

    return redirect(url_for("admin_profile_corrections_phase4e"))


try:
    ensure_phase4c_profile_owner_tables()
except Exception as exc:
    print(f"Phase 4C profile owner setup skipped: {exc}")


# --- Phase 5A + 5B + 5C calendar batch ---
def phase5_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


def phase5_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase5_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase5_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase5_table_exists(conn, table_name):
        return

    columns = phase5_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase5_calendar_tables():
    ensure_phase2_ledger_tables()

    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS calendar_item_metadata (
                    id SERIAL PRIMARY KEY,
                    submission_id INTEGER,
                    calendar_type TEXT,
                    item_type TEXT,
                    visibility_status TEXT,
                    review_status TEXT,
                    start_datetime TEXT,
                    end_datetime TEXT,
                    venue_name TEXT,
                    borough TEXT,
                    ticket_url TEXT,
                    rsvp_url TEXT,
                    flyer_url TEXT,
                    recurrence_rule TEXT,
                    recurrence_label TEXT,
                    admin_note TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )
        else:
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS calendar_item_metadata (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    submission_id INTEGER,
                    calendar_type TEXT,
                    item_type TEXT,
                    visibility_status TEXT,
                    review_status TEXT,
                    start_datetime TEXT,
                    end_datetime TEXT,
                    venue_name TEXT,
                    borough TEXT,
                    ticket_url TEXT,
                    rsvp_url TEXT,
                    flyer_url TEXT,
                    recurrence_rule TEXT,
                    recurrence_label TEXT,
                    admin_note TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )

        for column_name, column_sql in [
            ("submission_id", "INTEGER"),
            ("calendar_type", "TEXT"),
            ("item_type", "TEXT"),
            ("visibility_status", "TEXT"),
            ("review_status", "TEXT"),
            ("start_datetime", "TEXT"),
            ("end_datetime", "TEXT"),
            ("venue_name", "TEXT"),
            ("borough", "TEXT"),
            ("ticket_url", "TEXT"),
            ("rsvp_url", "TEXT"),
            ("flyer_url", "TEXT"),
            ("recurrence_rule", "TEXT"),
            ("recurrence_label", "TEXT"),
            ("admin_note", "TEXT"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ]:
            phase5_add_column_if_missing(conn, "calendar_item_metadata", column_name, column_sql)


def phase5_row_to_dict(row):
    try:
        return dict(row._mapping)
    except Exception:
        return dict(row)


def phase5_get_event_detail(event, label):
    helper = globals().get("get_detail_value")

    if callable(helper):
        try:
            return helper(event, label)
        except Exception:
            try:
                return helper(event.get("details_json"), label)
            except Exception:
                pass

    return ""


def phase5_calendar_metadata_for_event(event_id):
    ensure_phase5_calendar_tables()

    rows = fetch_all(
        """
        SELECT *
        FROM calendar_item_metadata
        WHERE submission_id = :event_id
        ORDER BY id DESC
        LIMIT 1
        """,
        {"event_id": event_id},
    )

    return rows[0] if rows else None


def phase5_calendar_type_for_event(event):
    event_id = event["id"] if "id" in event.keys() else None
    metadata = phase5_calendar_metadata_for_event(event_id) if event_id else None

    for key in ["calendar_type", "item_type"]:
        if metadata and key in metadata.keys() and metadata[key]:
            return str(metadata[key]).strip()

    title = str(event["title"] if "title" in event.keys() and event["title"] else "").lower()
    related = str(event["related_to"] if "related_to" in event.keys() and event["related_to"] else "").lower()
    details = str(event["details_json"] if "details_json" in event.keys() and event["details_json"] else "").lower()
    merged = f"{title} {related} {details}"

    if "battle" in merged or "body bag" in merged:
        return "battle"
    if "class" in merged or "workshop" in merged:
        return "class"
    if "cypher" in merged:
        return "cypher"
    if "release" in merged or "music" in merged:
        return "music release"
    if "team" in merged:
        return "team event"
    if "practice" in merged:
        return "practice"
    if "performance" in merged or "showcase" in merged:
        return "performance"

    return "event"


def phase5_calendar_badges_for_event(event):
    event_id = event["id"] if "id" in event.keys() else None
    metadata = phase5_calendar_metadata_for_event(event_id) if event_id else None

    badges = []

    calendar_type = phase5_calendar_type_for_event(event)
    if calendar_type:
        badges.append(calendar_type.title())

    if metadata:
        for key, label in [
            ("borough", None),
            ("venue_name", None),
            ("visibility_status", None),
            ("review_status", None),
            ("recurrence_label", None),
        ]:
            if key in metadata.keys() and metadata[key]:
                badges.append(label or str(metadata[key]).strip())

        if "recurrence_rule" in metadata.keys() and metadata["recurrence_rule"]:
            badges.append("Recurring")

    if "review_status" in event.keys() and event["review_status"]:
        badges.append(str(event["review_status"]).strip())

    clean_badges = []
    seen = set()

    for badge in badges:
        badge = str(badge or "").strip()
        if not badge:
            continue

        key = badge.lower()
        if key in seen:
            continue

        seen.add(key)
        clean_badges.append(badge)

    return clean_badges[:6]


def phase5_calendar_filter_options():
    return [
        {"value": "all", "label": "All"},
        {"value": "battle", "label": "Battles"},
        {"value": "class", "label": "Classes"},
        {"value": "cypher", "label": "Cyphers"},
        {"value": "workshop", "label": "Workshops"},
        {"value": "practice", "label": "Practice"},
        {"value": "performance", "label": "Performances"},
        {"value": "music release", "label": "Music Releases"},
        {"value": "team event", "label": "Team Events"},
        {"value": "community event", "label": "Community Events"},
        {"value": "other", "label": "Other"},
    ]


def phase5_calendar_view_options():
    return [
        {"value": "cards", "label": "Cards"},
        {"value": "list", "label": "List"},
        {"value": "compact", "label": "Compact"},
    ]


def phase5_calendar_selected_type():
    selected = request.args.get("type", "all").strip().lower()
    allowed = {item["value"] for item in phase5_calendar_filter_options()}

    if selected not in allowed:
        selected = "all"

    return selected


def phase5_calendar_selected_view():
    selected = request.args.get("view", "cards").strip().lower()
    allowed = {item["value"] for item in phase5_calendar_view_options()}

    if selected not in allowed:
        selected = "cards"

    return selected


def phase5_calendar_item_matches_filter(event, selected_type=None):
    selected_type = selected_type or phase5_calendar_selected_type()

    if selected_type == "all":
        return True

    event_type = phase5_calendar_type_for_event(event).strip().lower()

    if selected_type == event_type:
        return True

    if selected_type == "workshop" and "workshop" in event_type:
        return True

    if selected_type == "community event" and event_type in {"event", "community event"}:
        return True

    if selected_type == "other" and event_type in {"event", "other"}:
        return True

    return False


@app.context_processor
def inject_phase5_calendar_helpers():
    return {
        "phase5_calendar_metadata_for_event": phase5_calendar_metadata_for_event,
        "phase5_calendar_type_for_event": phase5_calendar_type_for_event,
        "phase5_calendar_badges_for_event": phase5_calendar_badges_for_event,
        "phase5_calendar_filter_options": phase5_calendar_filter_options,
        "phase5_calendar_view_options": phase5_calendar_view_options,
        "phase5_calendar_selected_type": phase5_calendar_selected_type,
        "phase5_calendar_selected_view": phase5_calendar_selected_view,
        "phase5_calendar_item_matches_filter": phase5_calendar_item_matches_filter,
        "phase5_get_event_detail": phase5_get_event_detail,
    }


@app.route("/admin/calendar-review")
def admin_calendar_review_phase5c():
    gate = phase5_admin_required()
    if gate:
        return gate

    ensure_phase5_calendar_tables()

    metadata_rows = fetch_all(
        """
        SELECT calendar_item_metadata.*,
               submissions.title AS event_title,
               submissions.review_status AS event_review_status,
               submissions.created_at AS event_created_at
        FROM calendar_item_metadata
        LEFT JOIN submissions
          ON calendar_item_metadata.submission_id = submissions.id
        ORDER BY
            COALESCE(calendar_item_metadata.updated_at, calendar_item_metadata.created_at, '') DESC,
            calendar_item_metadata.id DESC
        LIMIT 200
        """,
        {},
    )

    event_rows = fetch_all(
        """
        SELECT *
        FROM submissions
        WHERE submission_type = 'event'
        ORDER BY id DESC
        LIMIT 100
        """,
        {},
    )

    status_counts = fetch_all(
        """
        SELECT
            COALESCE(visibility_status, 'Unset') AS visibility_status,
            COUNT(*) AS count
        FROM calendar_item_metadata
        GROUP BY COALESCE(visibility_status, 'Unset')
        ORDER BY count DESC
        """,
        {},
    )

    type_counts = fetch_all(
        """
        SELECT
            COALESCE(calendar_type, item_type, 'event') AS calendar_type,
            COUNT(*) AS count
        FROM calendar_item_metadata
        GROUP BY COALESCE(calendar_type, item_type, 'event')
        ORDER BY count DESC
        """,
        {},
    )

    return render_template(
        "admin_calendar_review.html",
        metadata_rows=metadata_rows,
        event_rows=event_rows,
        status_counts=status_counts,
        type_counts=type_counts,
    )


@app.route("/admin/calendar-review/<int:metadata_id>/status", methods=["POST"])
def admin_calendar_review_status_phase5c(metadata_id):
    gate = phase5_admin_required()
    if gate:
        return gate

    ensure_phase5_calendar_tables()

    allowed_visibility = {
        "Visible",
        "Hidden",
        "Needs Review",
        "Draft",
        "Ledgerd",
    }

    allowed_review = {
        "Pending Review",
        "Verified",
        "Community Supported",
        "Needs Verification",
        "Disputed",
        "Ledgerd",
    }

    visibility_status = request.form.get("visibility_status", "").strip()
    review_status = request.form.get("review_status", "").strip()
    calendar_type = request.form.get("calendar_type", "").strip()
    admin_note = request.form.get("admin_note", "").strip()

    if visibility_status not in allowed_visibility:
        visibility_status = "Needs Review"

    if review_status not in allowed_review:
        review_status = "Pending Review"

    execute_query(
        """
        UPDATE calendar_item_metadata
        SET visibility_status = :visibility_status,
            review_status = :review_status,
            calendar_type = :calendar_type,
            admin_note = :admin_note,
            updated_at = :updated_at
        WHERE id = :metadata_id
        """,
        {
            "visibility_status": visibility_status,
            "review_status": review_status,
            "calendar_type": calendar_type,
            "admin_note": admin_note,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "metadata_id": metadata_id,
        },
    )

    return redirect(url_for("admin_calendar_review_phase5c"))


try:
    ensure_phase5_calendar_tables()
except Exception as exc:
    print(f"Phase 5 calendar setup skipped: {exc}")


# --- Phase 5D + 5E + 5F calendar finish batch ---
def phase5d_recurrence_options():
    return [
        {"value": "", "label": "One-time event"},
        {"value": "weekly", "label": "Weekly"},
        {"value": "biweekly", "label": "Every 2 weeks"},
        {"value": "monthly", "label": "Monthly"},
        {"value": "custom", "label": "Custom / needs review"},
    ]


def phase5d_recurrence_label(value):
    labels = {
        "": "One-time event",
        "weekly": "Weekly",
        "biweekly": "Every 2 weeks",
        "monthly": "Monthly",
        "custom": "Custom / needs review",
    }

    return labels.get(str(value or "").strip().lower(), str(value or "").strip())


def phase5d_calendar_metadata_summary(event):
    metadata = phase5_calendar_metadata_for_event(event["id"])

    if not metadata:
        return {
            "calendar_type": phase5_calendar_type_for_event(event),
            "visibility_status": "",
            "review_status": event["review_status"] if "review_status" in event.keys() else "",
            "start_datetime": phase5_get_event_detail(event, "Event Date"),
            "end_datetime": phase5_get_event_detail(event, "Event Time"),
            "venue_name": phase5_get_event_detail(event, "Event Location"),
            "borough": "",
            "ticket_url": "",
            "rsvp_url": "",
            "flyer_url": "",
            "recurrence_rule": "",
            "recurrence_label": "",
            "admin_note": "",
        }

    return {
        "calendar_type": metadata["calendar_type"] if "calendar_type" in metadata.keys() else "",
        "visibility_status": metadata["visibility_status"] if "visibility_status" in metadata.keys() else "",
        "review_status": metadata["review_status"] if "review_status" in metadata.keys() else "",
        "start_datetime": metadata["start_datetime"] if "start_datetime" in metadata.keys() else "",
        "end_datetime": metadata["end_datetime"] if "end_datetime" in metadata.keys() else "",
        "venue_name": metadata["venue_name"] if "venue_name" in metadata.keys() else "",
        "borough": metadata["borough"] if "borough" in metadata.keys() else "",
        "ticket_url": metadata["ticket_url"] if "ticket_url" in metadata.keys() else "",
        "rsvp_url": metadata["rsvp_url"] if "rsvp_url" in metadata.keys() else "",
        "flyer_url": metadata["flyer_url"] if "flyer_url" in metadata.keys() else "",
        "recurrence_rule": metadata["recurrence_rule"] if "recurrence_rule" in metadata.keys() else "",
        "recurrence_label": metadata["recurrence_label"] if "recurrence_label" in metadata.keys() else "",
        "admin_note": metadata["admin_note"] if "admin_note" in metadata.keys() else "",
    }


@app.context_processor
def inject_phase5d_calendar_finish_helpers():
    return {
        "phase5d_recurrence_options": phase5d_recurrence_options,
        "phase5d_recurrence_label": phase5d_recurrence_label,
        "phase5d_calendar_metadata_summary": phase5d_calendar_metadata_summary,
    }


def phase5d_upsert_calendar_metadata_for_submission(submission_id, form):
    ensure_phase5_calendar_tables()

    now_value = datetime.now().isoformat(timespec="seconds")

    calendar_type = form.get("calendar_type", "").strip()
    recurrence_rule = form.get("recurrence_rule", "").strip()
    recurrence_label = form.get("recurrence_label", "").strip()

    if not recurrence_label:
        recurrence_label = phase5d_recurrence_label(recurrence_rule)

    values = {
        "submission_id": submission_id,
        "calendar_type": calendar_type,
        "item_type": calendar_type,
        "visibility_status": form.get("visibility_status", "Needs Review").strip() or "Needs Review",
        "review_status": form.get("review_status", "Pending Review").strip() or "Pending Review",
        "start_datetime": form.get("start_datetime", "").strip(),
        "end_datetime": form.get("end_datetime", "").strip(),
        "venue_name": form.get("venue_name", "").strip(),
        "borough": form.get("borough", "").strip(),
        "ticket_url": form.get("ticket_url", "").strip(),
        "rsvp_url": form.get("rsvp_url", "").strip(),
        "flyer_url": form.get("flyer_url", "").strip(),
        "recurrence_rule": recurrence_rule,
        "recurrence_label": recurrence_label,
        "admin_note": form.get("admin_note", "").strip(),
        "updated_at": now_value,
    }

    existing = fetch_all(
        """
        SELECT id
        FROM calendar_item_metadata
        WHERE submission_id = :submission_id
        ORDER BY id DESC
        LIMIT 1
        """,
        {"submission_id": submission_id},
    )

    if existing:
        metadata_id = existing[0]["id"]

        allowed_keys = list(values.keys())
        set_sql = ", ".join(f"{key} = :{key}" for key in allowed_keys if key != "submission_id")

        execute_query(
            f"""
            UPDATE calendar_item_metadata
            SET {set_sql}
            WHERE id = :metadata_id
            """,
            {
                **values,
                "metadata_id": metadata_id,
            },
        )

        return metadata_id

    values["created_at"] = now_value

    with engine.begin() as conn:
        columns = phase5_table_columns(conn, "calendar_item_metadata")
        clean_values = {key: value for key, value in values.items() if key in columns}

        columns_sql = ", ".join(clean_values.keys())
        values_sql = ", ".join(f":{key}" for key in clean_values.keys())

        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO calendar_item_metadata ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                clean_values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO calendar_item_metadata ({columns_sql}) VALUES ({values_sql})"),
            clean_values,
        )
        return result.lastrowid


@app.route("/admin/calendar-review/<int:metadata_id>/recurrence", methods=["POST"])
def admin_calendar_recurrence_phase5d(metadata_id):
    gate = phase5_admin_required()
    if gate:
        return gate

    ensure_phase5_calendar_tables()

    recurrence_rule = request.form.get("recurrence_rule", "").strip()
    recurrence_label = request.form.get("recurrence_label", "").strip()

    if not recurrence_label:
        recurrence_label = phase5d_recurrence_label(recurrence_rule)

    execute_query(
        """
        UPDATE calendar_item_metadata
        SET recurrence_rule = :recurrence_rule,
            recurrence_label = :recurrence_label,
            updated_at = :updated_at
        WHERE id = :metadata_id
        """,
        {
            "recurrence_rule": recurrence_rule,
            "recurrence_label": recurrence_label,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "metadata_id": metadata_id,
        },
    )

    return redirect(url_for("admin_calendar_review_phase5c"))


# --- Phase 6A + 6B + 6C music batch ---
def phase6_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


def phase6_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase6_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase6_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase6_table_exists(conn, table_name):
        return

    columns = phase6_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase6_music_feedback_tables():
    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS music_feedback (
                    id SERIAL PRIMARY KEY,
                    item_id INTEGER,
                    media_item_id INTEGER,
                    release_id INTEGER,
                    project_id INTEGER,
                    user_id INTEGER,
                    rating_category TEXT,
                    rating_value INTEGER,
                    reaction_label TEXT,
                    feedback_text TEXT,
                    feedback_status TEXT,
                    admin_note TEXT,
                    visitor_key TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )
        else:
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS music_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER,
                    media_item_id INTEGER,
                    release_id INTEGER,
                    project_id INTEGER,
                    user_id INTEGER,
                    rating_category TEXT,
                    rating_value INTEGER,
                    reaction_label TEXT,
                    feedback_text TEXT,
                    feedback_status TEXT,
                    admin_note TEXT,
                    visitor_key TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )

        for column_name, column_sql in [
            ("item_id", "INTEGER"),
            ("media_item_id", "INTEGER"),
            ("release_id", "INTEGER"),
            ("project_id", "INTEGER"),
            ("user_id", "INTEGER"),
            ("rating_category", "TEXT"),
            ("rating_value", "INTEGER"),
            ("reaction_label", "TEXT"),
            ("feedback_text", "TEXT"),
            ("feedback_status", "TEXT"),
            ("admin_note", "TEXT"),
            ("visitor_key", "TEXT"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ]:
            phase6_add_column_if_missing(conn, "music_feedback", column_name, column_sql)


def phase6_row_to_dict(row):
    try:
        return dict(row._mapping)
    except Exception:
        return dict(row)


def phase6_value(row, *keys, default=""):
    if not row:
        return default

    for key in keys:
        try:
            if key in row.keys() and row[key] not in (None, ""):
                return row[key]
        except Exception:
            pass

        try:
            value = row.get(key)
            if value not in (None, ""):
                return value
        except Exception:
            pass

    return default


def phase6_music_title(item):
    return phase6_value(item, "title", "track_title", "project_title", "name", default="Untitled Release")


def phase6_music_artist(item):
    return phase6_value(item, "artist_or_creator", "artist_name", "artist", "creator", "producer", "producer_name", default="Unknown Artist")


def phase6_music_platform(item):
    platform = phase6_value(item, "platform", "source_platform", "media_platform", default="")
    url = str(phase6_music_url(item) or "").lower()

    if platform:
        return platform

    if "soundcloud" in url:
        return "SoundCloud"
    if "youtube" in url or "youtu.be" in url:
        return "YouTube"
    if "spotify" in url:
        return "Spotify"
    if "apple" in url:
        return "Apple Music"

    return "Ledger"


def phase6_music_url(item):
    return phase6_value(item, "url", "source_url", "video_url", "audio_url", "link", default="")


def phase6_music_date(item):
    return phase6_value(item, "release_date", "date", "created_at", "updated_at", default="")


def phase6_music_description(item):
    return phase6_value(item, "description", "notes", "details", "caption", default="")


def phase6_music_type(item):
    raw = str(phase6_value(item, "media_type", "release_type", "type", "category", default="")).lower()
    title = str(phase6_music_title(item) or "").lower()
    merged = f"{raw} {title}"

    if "project" in merged or "album" in merged or "ep" in merged or "tape" in merged:
        return "project"
    if "battle" in merged:
        return "battle track"
    if "video" in merged or "youtube" in str(phase6_music_url(item)).lower():
        return "video"
    if "playlist" in merged:
        return "playlist"
    if "producer" in merged or "beat" in merged:
        return "producer"
    if "track" in merged or "song" in merged or raw:
        return raw or "track"

    return "track"


def phase6_music_filter_options():
    return [
        {"value": "all", "label": "All Music"},
        {"value": "track", "label": "Tracks"},
        {"value": "project", "label": "Projects"},
        {"value": "battle track", "label": "Battle Tracks"},
        {"value": "producer", "label": "Producer / Beat"},
        {"value": "video", "label": "Videos"},
        {"value": "playlist", "label": "Playlists"},
    ]


def phase6_music_platform_options():
    return [
        {"value": "all", "label": "All Platforms"},
        {"value": "SoundCloud", "label": "SoundCloud"},
        {"value": "YouTube", "label": "YouTube"},
        {"value": "Spotify", "label": "Spotify"},
        {"value": "Apple Music", "label": "Apple Music"},
        {"value": "Ledger", "label": "Ledger"},
    ]


def phase6_selected_music_type():
    selected = request.args.get("type", "all").strip().lower()
    allowed = {item["value"] for item in phase6_music_filter_options()}

    if selected not in allowed:
        selected = "all"

    return selected


def phase6_selected_platform():
    selected = request.args.get("platform", "all").strip()
    allowed = {item["value"] for item in phase6_music_platform_options()}

    if selected not in allowed:
        selected = "all"

    return selected


def phase6_music_search_query():
    return request.args.get("q", "").strip()


def phase6_fetch_music_releases(limit=250):
    with engine.connect() as conn:
        if not phase6_table_exists(conn, "media_items"):
            return []

    try:
        rows = fetch_all(
            """
            SELECT *
            FROM media_items
            ORDER BY
                COALESCE(created_at, updated_at, '') DESC,
                id DESC
            LIMIT :limit
            """,
            {"limit": limit},
        )
        return rows
    except Exception:
        return []


def phase6_fetch_music_projects(limit=100):
    with engine.connect() as conn:
        if not phase6_table_exists(conn, "music_projects"):
            return []

    try:
        rows = fetch_all(
            """
            SELECT *
            FROM music_projects
            ORDER BY
                COALESCE(created_at, updated_at, '') DESC,
                id DESC
            LIMIT :limit
            """,
            {"limit": limit},
        )
        return rows
    except Exception:
        return []


def phase6_music_item_matches(item, selected_type=None, selected_platform=None, query=None):
    selected_type = selected_type or phase6_selected_music_type()
    selected_platform = selected_platform or phase6_selected_platform()
    query = query if query is not None else phase6_music_search_query()

    item_type = str(phase6_music_type(item) or "").lower()
    platform = str(phase6_music_platform(item) or "")

    if selected_type != "all" and selected_type != item_type:
        if selected_type == "track" and item_type in {"song", "single", "audio"}:
            pass
        else:
            return False

    if selected_platform != "all" and selected_platform.lower() != platform.lower():
        return False

    if query:
        merged = " ".join(
            str(value or "")
            for value in [
                phase6_music_title(item),
                phase6_music_artist(item),
                phase6_music_platform(item),
                phase6_music_description(item),
                phase6_music_url(item),
            ]
        ).lower()

        if query.lower() not in merged:
            return False

    return True


def phase6_music_feedback_counts(item_id):
    ensure_phase6_music_feedback_tables()

    try:
        rows = fetch_all(
            """
            SELECT
                COALESCE(reaction_label, rating_category, 'Feedback') AS label,
                COUNT(*) AS count
            FROM music_feedback
            WHERE item_id = :item_id
               OR media_item_id = :item_id
               OR release_id = :item_id
            GROUP BY COALESCE(reaction_label, rating_category, 'Feedback')
            ORDER BY count DESC
            """,
            {"item_id": item_id},
        )
        return rows
    except Exception:
        return []


def phase6_insert_music_feedback(values):
    ensure_phase6_music_feedback_tables()

    now_value = datetime.now().isoformat(timespec="seconds")
    values.setdefault("created_at", now_value)
    values.setdefault("updated_at", now_value)
    values.setdefault("feedback_status", "New")

    with engine.begin() as conn:
        columns = phase6_table_columns(conn, "music_feedback")
        clean_values = {key: value for key, value in values.items() if key in columns}

        if not clean_values:
            return None

        columns_sql = ", ".join(clean_values.keys())
        values_sql = ", ".join(f":{key}" for key in clean_values.keys())

        if maintenance_uses_postgres():
            result = conn.execute(
                text(f"INSERT INTO music_feedback ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                clean_values,
            )
            return result.scalar()

        result = conn.execute(
            text(f"INSERT INTO music_feedback ({columns_sql}) VALUES ({values_sql})"),
            clean_values,
        )
        return result.lastrowid


def phase6_fetch_admin_music_feedback(limit=200):
    ensure_phase6_music_feedback_tables()

    try:
        rows = fetch_all(
            """
            SELECT music_feedback.*,
                   media_items.title AS release_title,
                   media_items.artist_or_creator AS release_artist,
                   media_items.url AS release_url,
                   archive_users.display_name AS user_display_name,
                   archive_users.email AS user_email
            FROM music_feedback
            LEFT JOIN media_items
              ON music_feedback.item_id = media_items.id
              OR music_feedback.media_item_id = media_items.id
              OR music_feedback.release_id = media_items.id
            LEFT JOIN archive_users
              ON music_feedback.user_id = archive_users.id
            ORDER BY
                COALESCE(music_feedback.updated_at, music_feedback.created_at, '') DESC,
                music_feedback.id DESC
            LIMIT :limit
            """,
            {"limit": limit},
        )
        return rows
    except Exception:
        return fetch_all(
            """
            SELECT *
            FROM music_feedback
            ORDER BY id DESC
            LIMIT :limit
            """,
            {"limit": limit},
        )


@app.context_processor
def inject_phase6_music_helpers():
    return {
        "phase6_value": phase6_value,
        "phase6_music_title": phase6_music_title,
        "phase6_music_artist": phase6_music_artist,
        "phase6_music_platform": phase6_music_platform,
        "phase6_music_url": phase6_music_url,
        "phase6_music_date": phase6_music_date,
        "phase6_music_description": phase6_music_description,
        "phase6_music_type": phase6_music_type,
        "phase6_music_filter_options": phase6_music_filter_options,
        "phase6_music_platform_options": phase6_music_platform_options,
        "phase6_selected_music_type": phase6_selected_music_type,
        "phase6_selected_platform": phase6_selected_platform,
        "phase6_music_search_query": phase6_music_search_query,
        "phase6_fetch_music_releases": phase6_fetch_music_releases,
        "phase6_fetch_music_projects": phase6_fetch_music_projects,
        "phase6_music_item_matches": phase6_music_item_matches,
        "phase6_music_feedback_counts": phase6_music_feedback_counts,
    }


@app.route("/music/releases/<int:item_id>/feedback", methods=["POST"])
def submit_music_feedback_phase6(item_id):
    ensure_phase6_music_feedback_tables()

    user = current_user()

    reaction_label = request.form.get("reaction_label", "").strip()
    rating_category = request.form.get("rating_category", "").strip()
    feedback_text = request.form.get("feedback_text", "").strip()
    rating_value_raw = request.form.get("rating_value", "").strip()

    try:
        rating_value = int(rating_value_raw) if rating_value_raw else None
    except Exception:
        rating_value = None

    if rating_value is not None:
        rating_value = max(1, min(10, rating_value))

    phase6_insert_music_feedback(
        {
            "item_id": item_id,
            "media_item_id": item_id,
            "release_id": item_id,
            "project_id": None,
            "user_id": user["id"] if user else None,
            "rating_category": rating_category or "General",
            "rating_value": rating_value,
            "reaction_label": reaction_label or "Feedback",
            "feedback_text": feedback_text,
            "visitor_key": session.get("visitor_key", ""),
            "feedback_status": "New",
        }
    )

    return redirect(url_for("music_release_detail", item_id=item_id))


@app.route("/admin/music-feedback")
def admin_music_feedback_phase6c():
    gate = phase6_admin_required()
    if gate:
        return gate

    ensure_phase6_music_feedback_tables()

    feedback_rows = phase6_fetch_admin_music_feedback()

    status_counts = fetch_all(
        """
        SELECT COALESCE(feedback_status, 'New') AS feedback_status,
               COUNT(*) AS count
        FROM music_feedback
        GROUP BY COALESCE(feedback_status, 'New')
        ORDER BY count DESC
        """,
        {},
    )

    reaction_counts = fetch_all(
        """
        SELECT COALESCE(reaction_label, rating_category, 'Feedback') AS reaction_label,
               COUNT(*) AS count
        FROM music_feedback
        GROUP BY COALESCE(reaction_label, rating_category, 'Feedback')
        ORDER BY count DESC
        """,
        {},
    )

    return render_template(
        "admin_music_feedback.html",
        feedback_rows=feedback_rows,
        status_counts=status_counts,
        reaction_counts=reaction_counts,
    )


@app.route("/admin/music-feedback/<int:feedback_id>/status", methods=["POST"])
def admin_music_feedback_status_phase6c(feedback_id):
    gate = phase6_admin_required()
    if gate:
        return gate

    ensure_phase6_music_feedback_tables()

    feedback_status = request.form.get("feedback_status", "").strip()
    admin_note = request.form.get("admin_note", "").strip()

    allowed = {
        "New",
        "Reviewed",
        "Needs Follow-up",
        "Needs Source",
        "Added to Review",
        "Ledgerd",
        "Dismissed",
    }

    if feedback_status not in allowed:
        feedback_status = "New"

    execute_query(
        """
        UPDATE music_feedback
        SET feedback_status = :feedback_status,
            admin_note = :admin_note,
            updated_at = :updated_at
        WHERE id = :feedback_id
        """,
        {
            "feedback_status": feedback_status,
            "admin_note": admin_note,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "feedback_id": feedback_id,
        },
    )

    return redirect(url_for("admin_music_feedback_phase6c"))


try:
    ensure_phase6_music_feedback_tables()
except Exception as exc:
    print(f"Phase 6 music feedback setup skipped: {exc}")


# --- Phase 6D + 6E + 6F music finish batch ---
def phase6d_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase6d_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase6d_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase6d_table_exists(conn, table_name):
        return

    columns = phase6d_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase6d_music_project_columns():
    with engine.begin() as conn:
        if phase6d_table_exists(conn, "music_projects"):
            for column_name, column_sql in [
                ("project_type", "TEXT"),
                ("artist_name", "TEXT"),
                ("producer_name", "TEXT"),
                ("release_date", "TEXT"),
                ("platform", "TEXT"),
                ("source_url", "TEXT"),
                ("cover_url", "TEXT"),
                ("description", "TEXT"),
                ("review_status", "TEXT"),
                ("created_at", "TEXT"),
                ("updated_at", "TEXT"),
            ]:
                phase6d_add_column_if_missing(conn, "music_projects", column_name, column_sql)

        if phase6d_table_exists(conn, "media_items"):
            for column_name, column_sql in [
                ("project_id", "INTEGER"),
                ("release_type", "TEXT"),
                ("artist_name", "TEXT"),
                ("producer_name", "TEXT"),
                ("release_date", "TEXT"),
                ("platform", "TEXT"),
                ("review_status", "TEXT"),
            ]:
                phase6d_add_column_if_missing(conn, "media_items", column_name, column_sql)


def phase6d_row_to_dict(row):
    try:
        return dict(row._mapping)
    except Exception:
        return dict(row)


def phase6d_fetch_project(project_id):
    ensure_phase6d_music_project_columns()

    rows = fetch_all(
        """
        SELECT *
        FROM music_projects
        WHERE id = :project_id
        LIMIT 1
        """,
        {"project_id": project_id},
    )

    return rows[0] if rows else None


def phase6d_project_title(project):
    return phase6_value(project, "title", "project_title", "name", default="Untitled Project")


def phase6d_project_artist(project):
    return phase6_value(project, "artist_name", "artist", "producer_name", "creator", default="Unknown Artist")


def phase6d_project_url(project):
    return phase6_value(project, "source_url", "url", "link", default="")


def phase6d_project_description(project):
    return phase6_value(project, "description", "notes", "details", default="")


def phase6d_project_tracks(project_id):
    ensure_phase6d_music_project_columns()

    with engine.connect() as conn:
        if not phase6d_table_exists(conn, "media_items"):
            return []

        columns = phase6d_table_columns(conn, "media_items")

    if "project_id" in columns:
        try:
            return fetch_all(
                """
                SELECT *
                FROM media_items
                WHERE project_id = :project_id
                ORDER BY id ASC
                LIMIT 100
                """,
                {"project_id": project_id},
            )
        except Exception:
            return []

    return []


def phase6d_music_matches_name(item, name):
    if not name:
        return False

    needle = str(name or "").strip().lower()

    if not needle:
        return False

    merged = " ".join(
        str(value or "")
        for value in [
            phase6_music_title(item),
            phase6_music_artist(item),
            phase6_value(item, "producer_name", "producer", "creator", "artist_name"),
            phase6_music_description(item),
        ]
    ).lower()

    return needle in merged


def phase6d_music_for_profile(profile, limit=8):
    if not profile:
        return []

    names = []

    for key in ["dance_name", "real_name", "producer_name", "artist_name"]:
        try:
            value = profile[key]
        except Exception:
            value = ""

        if value:
            names.append(str(value).strip())

    names = [name for name in names if name]

    if not names:
        return []

    matches = []

    for item in phase6_fetch_music_releases(limit=300):
        for name in names:
            if phase6d_music_matches_name(item, name):
                matches.append(item)
                break

        if len(matches) >= limit:
            break

    return matches


def phase6d_projects_for_profile(profile, limit=6):
    if not profile:
        return []

    names = []

    for key in ["dance_name", "real_name", "producer_name", "artist_name"]:
        try:
            value = profile[key]
        except Exception:
            value = ""

        if value:
            names.append(str(value).strip())

    if not names:
        return []

    matches = []

    for project in phase6_fetch_music_projects(limit=200):
        merged = " ".join(
            str(value or "")
            for value in [
                phase6d_project_title(project),
                phase6d_project_artist(project),
                phase6d_project_description(project),
            ]
        ).lower()

        for name in names:
            if name.lower() in merged:
                matches.append(project)
                break

        if len(matches) >= limit:
            break

    return matches


def phase6d_fetch_producers(limit=250):
    with engine.connect() as conn:
        if not phase6d_table_exists(conn, "dancer_profiles"):
            return []

        columns = phase6d_table_columns(conn, "dancer_profiles")

    role_sql = ""

    if "role_tags" in columns:
        role_sql = "OR LOWER(COALESCE(role_tags, '')) LIKE '%producer%'"

    try:
        return fetch_all(
            f"""
            SELECT *
            FROM dancer_profiles
            WHERE LOWER(COALESCE(dance_name, '')) LIKE '%producer%'
               OR LOWER(COALESCE(team_affiliation, '')) LIKE '%producer%'
               OR LOWER(COALESCE(bio, '')) LIKE '%producer%'
               {role_sql}
            ORDER BY LOWER(COALESCE(dance_name, real_name, '')) ASC
            LIMIT :limit
            """,
            {"limit": limit},
        )
    except Exception:
        return []


def phase6d_producer_music_count(profile):
    return len(phase6d_music_for_profile(profile, limit=50)) + len(phase6d_projects_for_profile(profile, limit=50))


@app.context_processor
def inject_phase6d_music_finish_helpers():
    return {
        "phase6d_fetch_project": phase6d_fetch_project,
        "phase6d_project_title": phase6d_project_title,
        "phase6d_project_artist": phase6d_project_artist,
        "phase6d_project_url": phase6d_project_url,
        "phase6d_project_description": phase6d_project_description,
        "phase6d_project_tracks": phase6d_project_tracks,
        "phase6d_music_for_profile": phase6d_music_for_profile,
        "phase6d_projects_for_profile": phase6d_projects_for_profile,
        "phase6d_fetch_producers": phase6d_fetch_producers,
        "phase6d_producer_music_count": phase6d_producer_music_count,
    }


@app.route("/litefeet-music/projects/<int:project_id>")
def music_project_detail_phase6e(project_id):
    ensure_phase6d_music_project_columns()

    project = phase6d_fetch_project(project_id)

    if not project:
        return redirect(url_for("litefeet_music"))

    tracks = phase6d_project_tracks(project_id)

    return render_template(
        "music_project_detail.html",
        project=project,
        tracks=tracks,
    )


try:
    ensure_phase6d_music_project_columns()
except Exception as exc:
    print(f"Phase 6D music project setup skipped: {exc}")


# --- Phase 7A + 7B + 7C battles batch ---
def phase7_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase7_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase7_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase7_table_exists(conn, table_name):
        return

    columns = phase7_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase7_battle_tables():
    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS battle_records (
                    id SERIAL PRIMARY KEY,
                    event_name TEXT,
                    event_date TEXT,
                    battle_type TEXT,
                    competitor_one TEXT,
                    competitor_two TEXT,
                    official_winner TEXT,
                    winner TEXT,
                    result_text TEXT,
                    judges_text TEXT,
                    video_url TEXT,
                    source_url TEXT,
                    notes TEXT,
                    review_status TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )
        else:
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS battle_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_name TEXT,
                    event_date TEXT,
                    battle_type TEXT,
                    competitor_one TEXT,
                    competitor_two TEXT,
                    official_winner TEXT,
                    winner TEXT,
                    result_text TEXT,
                    judges_text TEXT,
                    video_url TEXT,
                    source_url TEXT,
                    notes TEXT,
                    review_status TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )

        for column_name, column_sql in [
            ("event_name", "TEXT"),
            ("event_date", "TEXT"),
            ("battle_type", "TEXT"),
            ("round_count", "INTEGER DEFAULT 1"),
            ("competitor_one", "TEXT"),
            ("competitor_two", "TEXT"),
            ("official_winner", "TEXT"),
            ("winner", "TEXT"),
            ("result_text", "TEXT"),
            ("judges_text", "TEXT"),
            ("video_url", "TEXT"),
            ("source_url", "TEXT"),
            ("notes", "TEXT"),
            ("review_status", "TEXT"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ]:
            phase7_add_column_if_missing(conn, "battle_records", column_name, column_sql)


def phase7_row_to_dict(row):
    try:
        return dict(row._mapping)
    except Exception:
        return dict(row)


def phase7_value(row, *keys, default=""):
    if not row:
        return default

    for key in keys:
        try:
            if key in row.keys() and row[key] not in (None, ""):
                return row[key]
        except Exception:
            pass

        try:
            value = row.get(key)
            if value not in (None, ""):
                return value
        except Exception:
            pass

    return default


def phase7_fetch_battle_records(limit=300):
    ensure_phase7_battle_tables()

    try:
        return fetch_all(
            """
            SELECT *
            FROM battle_records
            ORDER BY
                COALESCE(event_date, created_at, updated_at, '') DESC,
                id DESC
            LIMIT :limit
            """,
            {"limit": limit},
        )
    except Exception:
        return []


def phase7_fetch_battle_record(battle_id):
    ensure_phase7_battle_tables()

    rows = fetch_all(
        """
        SELECT *
        FROM battle_records
        WHERE id = :battle_id
        LIMIT 1
        """,
        {"battle_id": battle_id},
    )

    return rows[0] if rows else None


def phase7_battle_title(battle):
    title = phase7_value(battle, "title", "battle_title", default="")

    if title:
        return title

    one = phase7_value(battle, "competitor_one", "dancer_one", "person_one", default="Competitor 1")
    two = phase7_value(battle, "competitor_two", "dancer_two", "person_two", default="Competitor 2")

    return f"{one} vs {two}"


def phase7_battle_type(battle):
    raw = str(phase7_value(battle, "battle_type", "type", "category", default="")).strip()

    if raw:
        return raw

    title = phase7_battle_title(battle).lower()
    notes = str(phase7_value(battle, "notes", "result_text", "event_name", default="")).lower()
    merged = f"{title} {notes}"

    if "2v2" in merged or "2 vs 2" in merged:
        return "2v2"
    if "crew" in merged or "team" in merged:
        return "Crew Battle"
    if "bonus" in merged:
        return "Bonus Battle"
    if "main event" in merged:
        return "Main Event"
    if "elimination" in merged:
        return "Elimination"
    if "cypher" in merged:
        return "Cypher"
    if "producer" in merged:
        return "Producer Battle"

    return "1v1"


def phase7_battle_winner(battle):
    return phase7_value(battle, "official_winner", "winner", "result", default="")


def phase7_battle_status(battle):
    status = phase7_value(battle, "review_status", "status", default="")

    if status:
        return status

    if phase7_battle_winner(battle):
        return "Community Supported"

    return "Needs Verification"


def phase7_battle_event_name(battle):
    return phase7_value(battle, "event_name", "event_title", "related_event", default="")


def phase7_battle_date(battle):
    return phase7_value(battle, "event_date", "date", "battle_date", "created_at", default="")


def phase7_battle_video_url(battle):
    return phase7_value(battle, "video_url", "source_url", "url", default="")


def phase7_battle_source_url(battle):
    return phase7_value(battle, "source_url", "video_url", "url", default="")


def phase7_battle_notes(battle):
    return phase7_value(battle, "notes", "result_text", "description", "details", default="")


def phase7_battle_filter_options():
    return [
        {"value": "all", "label": "All Battles"},
        {"value": "1v1", "label": "1v1"},
        {"value": "2v2", "label": "2v2"},
        {"value": "crew", "label": "Crew / Team"},
        {"value": "main event", "label": "Main Events"},
        {"value": "bonus", "label": "Bonus Battles"},
        {"value": "elimination", "label": "Elimination"},
        {"value": "cypher", "label": "Cypher"},
        {"value": "producer", "label": "Producer Battles"},
        {"value": "needs verification", "label": "Needs Verification"},
        {"value": "verified", "label": "Verified / Supported"},
    ]


def phase7_battle_view_options():
    return [
        {"value": "cards", "label": "Cards"},
        {"value": "list", "label": "List"},
        {"value": "compact", "label": "Compact"},
    ]


def phase7_selected_battle_filter():
    selected = request.args.get("type", "all").strip().lower()
    allowed = {item["value"] for item in phase7_battle_filter_options()}

    if selected not in allowed:
        selected = "all"

    return selected


def phase7_selected_battle_view():
    selected = request.args.get("view", "cards").strip().lower()
    allowed = {item["value"] for item in phase7_battle_view_options()}

    if selected not in allowed:
        selected = "cards"

    return selected


def phase7_battle_search_query():
    return request.args.get("q", "").strip()


def phase7_battle_matches_filter(battle, selected_type=None, query=None):
    selected_type = selected_type or phase7_selected_battle_filter()
    query = query if query is not None else phase7_battle_search_query()

    battle_type = phase7_battle_type(battle).lower()
    status = phase7_battle_status(battle).lower()

    if selected_type != "all":
        if selected_type == "crew":
            if "crew" not in battle_type and "team" not in battle_type:
                return False
        elif selected_type == "needs verification":
            if "needs" not in status and "pending" not in status:
                return False
        elif selected_type == "verified":
            if "verified" not in status and "community supported" not in status:
                return False
        elif selected_type not in battle_type:
            return False

    if query:
        merged = " ".join(
            str(value or "")
            for value in [
                phase7_battle_title(battle),
                phase7_battle_event_name(battle),
                phase7_battle_winner(battle),
                phase7_battle_type(battle),
                phase7_battle_status(battle),
                phase7_battle_notes(battle),
                phase7_battle_source_url(battle),
            ]
        ).lower()

        if query.lower() not in merged:
            return False

    return True


def phase7_battle_badges(battle):
    badges = [
        phase7_battle_type(battle),
        phase7_battle_status(battle),
    ]

    event_name = phase7_battle_event_name(battle)
    if event_name:
        badges.append(event_name)

    clean = []
    seen = set()

    for badge in badges:
        badge = str(badge or "").strip()
        if not badge:
            continue

        key = badge.lower()
        if key in seen:
            continue

        seen.add(key)
        clean.append(badge)

    return clean[:5]


@app.context_processor
def inject_phase7_battle_helpers():
    return {
        "phase7_fetch_battle_records": phase7_fetch_battle_records,
        "phase7_fetch_battle_record": phase7_fetch_battle_record,
        "phase7_battle_title": phase7_battle_title,
        "phase7_battle_type": phase7_battle_type,
        "phase7_battle_winner": phase7_battle_winner,
        "phase7_battle_status": phase7_battle_status,
        "phase7_battle_event_name": phase7_battle_event_name,
        "phase7_battle_date": phase7_battle_date,
        "phase7_battle_video_url": phase7_battle_video_url,
        "phase7_battle_source_url": phase7_battle_source_url,
        "phase7_battle_notes": phase7_battle_notes,
        "phase7_battle_filter_options": phase7_battle_filter_options,
        "phase7_battle_view_options": phase7_battle_view_options,
        "phase7_selected_battle_filter": phase7_selected_battle_filter,
        "phase7_selected_battle_view": phase7_selected_battle_view,
        "phase7_battle_search_query": phase7_battle_search_query,
        "phase7_battle_matches_filter": phase7_battle_matches_filter,
        "phase7_battle_badges": phase7_battle_badges,
    }


try:
    ensure_phase7_battle_tables()
except Exception as exc:
    print(f"Phase 7 battle setup skipped: {exc}")


# --- Phase 8A + 8B + 8C awards batch ---
def phase8_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase8_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase8_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase8_table_exists(conn, table_name):
        return

    columns = phase8_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase8_awards_tables():
    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS award_records (
                    id SERIAL PRIMARY KEY,
                    award_year TEXT,
                    organizer TEXT,
                    award_show TEXT,
                    category TEXT,
                    nominee_name TEXT,
                    winner_name TEXT,
                    result_status TEXT,
                    source_url TEXT,
                    notes TEXT,
                    review_status TEXT,
                    submitter_name TEXT,
                    submitter_contact TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )
        else:
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS award_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    award_year TEXT,
                    organizer TEXT,
                    award_show TEXT,
                    category TEXT,
                    nominee_name TEXT,
                    winner_name TEXT,
                    result_status TEXT,
                    source_url TEXT,
                    notes TEXT,
                    review_status TEXT,
                    submitter_name TEXT,
                    submitter_contact TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )

        for column_name, column_sql in [
            ("award_year", "TEXT"),
            ("organizer", "TEXT"),
            ("award_show", "TEXT"),
            ("category", "TEXT"),
            ("nominee_name", "TEXT"),
            ("winner_name", "TEXT"),
            ("result_status", "TEXT"),
            ("source_url", "TEXT"),
            ("notes", "TEXT"),
            ("review_status", "TEXT"),
            ("submitter_name", "TEXT"),
            ("submitter_contact", "TEXT"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ]:
            phase8_add_column_if_missing(conn, "award_records", column_name, column_sql)


def phase8_value(row, *keys, default=""):
    if not row:
        return default

    for key in keys:
        try:
            if key in row.keys() and row[key] not in (None, ""):
                return row[key]
        except Exception:
            pass

        try:
            value = row.get(key)
            if value not in (None, ""):
                return value
        except Exception:
            pass

    return default


def phase8_fetch_award_records(limit=300):
    ensure_phase8_awards_tables()

    try:
        return fetch_all(
            """
            SELECT *
            FROM award_records
            ORDER BY
                COALESCE(award_year, created_at, updated_at, '') DESC,
                organizer ASC,
                category ASC,
                id DESC
            LIMIT :limit
            """,
            {"limit": limit},
        )
    except Exception:
        return []


def phase8_fetch_award_record(award_id):
    ensure_phase8_awards_tables()

    rows = fetch_all(
        """
        SELECT *
        FROM award_records
        WHERE id = :award_id
        LIMIT 1
        """,
        {"award_id": award_id},
    )

    return rows[0] if rows else None


def phase8_award_title(record):
    category = phase8_value(record, "category", default="Award Category")
    year = phase8_value(record, "award_year", default="")
    organizer = phase8_value(record, "organizer", "award_show", default="")

    parts = [part for part in [year, organizer, category] if part]
    return " · ".join(parts) if parts else "Award Record"


def phase8_award_person(record):
    winner = phase8_value(record, "winner_name", default="")
    nominee = phase8_value(record, "nominee_name", default="")

    if winner:
        return winner

    if nominee:
        return nominee

    return "Needs confirmation"


def phase8_award_status(record):
    status = phase8_value(record, "review_status", "result_status", default="")

    if status:
        return status

    if phase8_value(record, "winner_name", default=""):
        return "Community Supported"

    return "Needs Verification"


def phase8_award_filter_options():
    return [
        {"value": "all", "label": "All Awards"},
        {"value": "winner", "label": "Winners"},
        {"value": "nominee", "label": "Nominees"},
        {"value": "litefeet awards", "label": "LiteFeet Awards"},
        {"value": "dancers choice", "label": "Dancer's Choice"},
        {"value": "ledger calculated", "label": "Ledger Calculated"},
        {"value": "needs verification", "label": "Needs Verification"},
        {"value": "verified", "label": "Verified / Supported"},
    ]


def phase8_award_view_options():
    return [
        {"value": "cards", "label": "Cards"},
        {"value": "list", "label": "List"},
        {"value": "compact", "label": "Compact"},
    ]


def phase8_selected_award_filter():
    selected = request.args.get("type", "all").strip().lower()
    allowed = {item["value"] for item in phase8_award_filter_options()}

    if selected not in allowed:
        selected = "all"

    return selected


def phase8_selected_award_view():
    selected = request.args.get("view", "cards").strip().lower()
    allowed = {item["value"] for item in phase8_award_view_options()}

    if selected not in allowed:
        selected = "cards"

    return selected


def phase8_award_search_query():
    return request.args.get("q", "").strip()


def phase8_award_matches_filter(record, selected_type=None, query=None):
    selected_type = selected_type or phase8_selected_award_filter()
    query = query if query is not None else phase8_award_search_query()

    organizer = phase8_value(record, "organizer", "award_show", default="").lower()
    status = phase8_award_status(record).lower()
    winner = phase8_value(record, "winner_name", default="")
    nominee = phase8_value(record, "nominee_name", default="")

    if selected_type != "all":
        if selected_type == "winner":
            if not winner:
                return False
        elif selected_type == "nominee":
            if not nominee:
                return False
        elif selected_type == "needs verification":
            if "needs" not in status and "pending" not in status:
                return False
        elif selected_type == "verified":
            if "verified" not in status and "community supported" not in status:
                return False
        elif selected_type not in organizer:
            return False

    if query:
        merged = " ".join(
            str(value or "")
            for value in [
                phase8_award_title(record),
                phase8_award_person(record),
                phase8_value(record, "organizer", "award_show"),
                phase8_value(record, "category"),
                phase8_value(record, "award_year"),
                phase8_value(record, "notes"),
                phase8_value(record, "source_url"),
            ]
        ).lower()

        if query.lower() not in merged:
            return False

    return True


def phase8_award_badges(record):
    badges = [
        phase8_value(record, "award_year", default=""),
        phase8_value(record, "organizer", "award_show", default=""),
        phase8_award_status(record),
    ]

    clean = []
    seen = set()

    for badge in badges:
        badge = str(badge or "").strip()
        if not badge:
            continue

        key = badge.lower()
        if key in seen:
            continue

        seen.add(key)
        clean.append(badge)

    return clean[:5]


@app.context_processor
def inject_phase8_award_helpers():
    return {
        "phase8_fetch_award_records": phase8_fetch_award_records,
        "phase8_fetch_award_record": phase8_fetch_award_record,
        "phase8_award_title": phase8_award_title,
        "phase8_award_person": phase8_award_person,
        "phase8_award_status": phase8_award_status,
        "phase8_award_filter_options": phase8_award_filter_options,
        "phase8_award_view_options": phase8_award_view_options,
        "phase8_selected_award_filter": phase8_selected_award_filter,
        "phase8_selected_award_view": phase8_selected_award_view,
        "phase8_award_search_query": phase8_award_search_query,
        "phase8_award_matches_filter": phase8_award_matches_filter,
        "phase8_award_badges": phase8_award_badges,
        "phase8_value": phase8_value,
    }


@app.route("/awards/records/<int:award_id>")
def award_record_detail_phase8b(award_id):
    ensure_phase8_awards_tables()

    award = phase8_fetch_award_record(award_id)

    if not award:
        return redirect(url_for("awards"))

    return render_template("award_record_detail.html", award=award)


@app.route("/awards/submit", methods=["GET", "POST"])
def award_submit_phase8c():
    ensure_phase8_awards_tables()

    error = ""

    if request.method == "POST":
        category = request.form.get("category", "").strip()
        award_year = request.form.get("award_year", "").strip()
        organizer = request.form.get("organizer", "").strip()

        if not category:
            error = "Add an award category."
        else:
            now_value = datetime.now().isoformat(timespec="seconds")

            values = {
                "award_year": award_year,
                "organizer": organizer,
                "award_show": request.form.get("award_show", "").strip() or organizer,
                "category": category,
                "nominee_name": request.form.get("nominee_name", "").strip(),
                "winner_name": request.form.get("winner_name", "").strip(),
                "result_status": request.form.get("result_status", "").strip() or "Submitted",
                "source_url": request.form.get("source_url", "").strip(),
                "notes": request.form.get("notes", "").strip(),
                "review_status": request.form.get("review_status", "").strip() or "Pending Review",
                "submitter_name": request.form.get("submitter_name", "").strip(),
                "submitter_contact": request.form.get("submitter_contact", "").strip(),
                "created_at": now_value,
                "updated_at": now_value,
            }

            with engine.begin() as conn:
                columns = phase8_table_columns(conn, "award_records")
                clean_values = {key: value for key, value in values.items() if key in columns}

                columns_sql = ", ".join(clean_values.keys())
                values_sql = ", ".join(f":{key}" for key in clean_values.keys())

                if maintenance_uses_postgres():
                    result = conn.execute(
                        text(f"INSERT INTO award_records ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                        clean_values,
                    )
                    award_id = result.scalar()
                else:
                    result = conn.execute(
                        text(f"INSERT INTO award_records ({columns_sql}) VALUES ({values_sql})"),
                        clean_values,
                    )
                    award_id = result.lastrowid

            return redirect(url_for("award_record_detail_phase8b", award_id=award_id))

    return render_template("award_submit.html", error=error)


try:
    ensure_phase8_awards_tables()
except Exception as exc:
    print(f"Phase 8 award setup skipped: {exc}")


# --- Phase 9A + 9B + 9C teams batch ---
def phase9_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase9_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase9_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase9_table_exists(conn, table_name):
        return

    columns = phase9_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase9_team_tables():
    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS team_records (
                    id SERIAL PRIMARY KEY,
                    team_name TEXT,
                    aka_names TEXT,
                    founder_names TEXT,
                    current_leads TEXT,
                    borough_scene TEXT,
                    era TEXT,
                    status TEXT,
                    known_for TEXT,
                    bio TEXT,
                    source_url TEXT,
                    review_status TEXT,
                    submitter_name TEXT,
                    submitter_contact TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )
        else:
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS team_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    team_name TEXT,
                    aka_names TEXT,
                    founder_names TEXT,
                    current_leads TEXT,
                    borough_scene TEXT,
                    era TEXT,
                    status TEXT,
                    known_for TEXT,
                    bio TEXT,
                    source_url TEXT,
                    review_status TEXT,
                    submitter_name TEXT,
                    submitter_contact TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )

        for column_name, column_sql in [
            ("team_name", "TEXT"),
            ("aka_names", "TEXT"),
            ("founder_names", "TEXT"),
            ("current_leads", "TEXT"),
            ("borough_scene", "TEXT"),
            ("era", "TEXT"),
            ("status", "TEXT"),
            ("known_for", "TEXT"),
            ("bio", "TEXT"),
            ("source_url", "TEXT"),
            ("review_status", "TEXT"),
            ("submitter_name", "TEXT"),
            ("submitter_contact", "TEXT"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ]:
            phase9_add_column_if_missing(conn, "team_records", column_name, column_sql)


def phase9_value(row, *keys, default=""):
    if not row:
        return default

    for key in keys:
        try:
            if key in row.keys() and row[key] not in (None, ""):
                return row[key]
        except Exception:
            pass

        try:
            value = row.get(key)
            if value not in (None, ""):
                return value
        except Exception:
            pass

    return default


def phase9_fetch_team_records(limit=300):
    ensure_phase9_team_tables()

    try:
        rows = fetch_all(
            """
            SELECT *
            FROM team_records
            ORDER BY
                LOWER(COALESCE(team_name, '')) ASC,
                id DESC
            LIMIT :limit
            """,
            {"limit": limit},
        )
    except Exception:
        rows = []

    if rows:
        return rows

    # Fallback: build team-like cards from dancer profile affiliations if no team_records exist yet.
    try:
        with engine.connect() as conn:
            if not phase9_table_exists(conn, "dancer_profiles"):
                return []

        profile_rows = fetch_all(
            """
            SELECT team_affiliation,
                   COUNT(*) AS member_count,
                   MIN(created_at) AS created_at
            FROM dancer_profiles
            WHERE team_affiliation IS NOT NULL
              AND TRIM(team_affiliation) != ''
            GROUP BY team_affiliation
            ORDER BY LOWER(team_affiliation) ASC
            LIMIT :limit
            """,
            {"limit": limit},
        )

        fallback = []

        for index, item in enumerate(profile_rows, start=1):
            fallback.append(
                {
                    "id": 0 - index,
                    "team_name": item["team_affiliation"],
                    "aka_names": "",
                    "founder_names": "",
                    "current_leads": "",
                    "borough_scene": "",
                    "era": "",
                    "status": "Community Mentioned",
                    "known_for": f"{item['member_count']} linked profile(s)",
                    "bio": "This team is currently showing from profile affiliations. Submit team info to build a full team record.",
                    "source_url": "",
                    "review_status": "Needs Verification",
                    "submitter_name": "",
                    "submitter_contact": "",
                    "created_at": item["created_at"],
                    "updated_at": "",
                }
            )

        return fallback
    except Exception:
        return []


def phase9_fetch_team_record(team_id):
    ensure_phase9_team_tables()

    rows = fetch_all(
        """
        SELECT *
        FROM team_records
        WHERE id = :team_id
        LIMIT 1
        """,
        {"team_id": team_id},
    )

    return rows[0] if rows else None


def phase9_team_name(team):
    return phase9_value(team, "team_name", "name", "title", default="Unnamed Team")


def phase9_team_status(team):
    status = phase9_value(team, "status", "review_status", default="")

    if status:
        return status

    return "Needs Verification"


def phase9_team_review_status(team):
    return phase9_value(team, "review_status", "status", default="Needs Verification")


def phase9_team_location(team):
    return phase9_value(team, "borough_scene", "borough", "scene", default="")


def phase9_team_summary(team):
    return phase9_value(team, "bio", "known_for", "notes", default="")


def phase9_team_filter_options():
    return [
        {"value": "all", "label": "All Teams"},
        {"value": "active", "label": "Active"},
        {"value": "inactive", "label": "Inactive"},
        {"value": "historical", "label": "Historical"},
        {"value": "community mentioned", "label": "Community Mentioned"},
        {"value": "needs verification", "label": "Needs Verification"},
        {"value": "verified", "label": "Verified / Supported"},
    ]


def phase9_team_view_options():
    return [
        {"value": "cards", "label": "Cards"},
        {"value": "list", "label": "List"},
        {"value": "compact", "label": "Compact"},
    ]


def phase9_selected_team_filter():
    selected = request.args.get("type", "all").strip().lower()
    allowed = {item["value"] for item in phase9_team_filter_options()}

    if selected not in allowed:
        selected = "all"

    return selected


def phase9_selected_team_view():
    selected = request.args.get("view", "cards").strip().lower()
    allowed = {item["value"] for item in phase9_team_view_options()}

    if selected not in allowed:
        selected = "cards"

    return selected


def phase9_team_search_query():
    return request.args.get("q", "").strip()


def phase9_team_matches_filter(team, selected_type=None, query=None):
    selected_type = selected_type or phase9_selected_team_filter()
    query = query if query is not None else phase9_team_search_query()

    status = phase9_team_status(team).lower()
    review_status = phase9_team_review_status(team).lower()

    if selected_type != "all":
        if selected_type == "needs verification":
            if "needs" not in review_status and "pending" not in review_status:
                return False
        elif selected_type == "verified":
            if "verified" not in review_status and "community supported" not in review_status:
                return False
        elif selected_type not in status and selected_type not in review_status:
            return False

    if query:
        merged = " ".join(
            str(value or "")
            for value in [
                phase9_team_name(team),
                phase9_value(team, "aka_names"),
                phase9_value(team, "founder_names"),
                phase9_value(team, "current_leads"),
                phase9_value(team, "borough_scene"),
                phase9_value(team, "era"),
                phase9_value(team, "known_for"),
                phase9_value(team, "bio"),
                phase9_value(team, "source_url"),
            ]
        ).lower()

        if query.lower() not in merged:
            return False

    return True


def phase9_team_badges(team):
    badges = [
        phase9_team_status(team),
        phase9_team_review_status(team),
        phase9_value(team, "era"),
        phase9_team_location(team),
    ]

    clean = []
    seen = set()

    for badge in badges:
        badge = str(badge or "").strip()
        if not badge:
            continue

        key = badge.lower()
        if key in seen:
            continue

        seen.add(key)
        clean.append(badge)

    return clean[:5]


def phase9_team_members(team):
    team_name = phase9_team_name(team)

    if not team_name or team["id"] < 0:
        return []

    try:
        return fetch_all(
            """
            SELECT *
            FROM dancer_profiles
            WHERE LOWER(COALESCE(team_affiliation, '')) LIKE :team_like
            ORDER BY LOWER(COALESCE(dance_name, real_name, '')) ASC
            LIMIT 80
            """,
            {"team_like": f"%{team_name.lower()}%"},
        )
    except Exception:
        return []


@app.context_processor
def inject_phase9_team_helpers():
    return {
        "phase9_fetch_team_records": phase9_fetch_team_records,
        "phase9_fetch_team_record": phase9_fetch_team_record,
        "phase9_team_name": phase9_team_name,
        "phase9_team_status": phase9_team_status,
        "phase9_team_review_status": phase9_team_review_status,
        "phase9_team_location": phase9_team_location,
        "phase9_team_summary": phase9_team_summary,
        "phase9_team_filter_options": phase9_team_filter_options,
        "phase9_team_view_options": phase9_team_view_options,
        "phase9_selected_team_filter": phase9_selected_team_filter,
        "phase9_selected_team_view": phase9_selected_team_view,
        "phase9_team_search_query": phase9_team_search_query,
        "phase9_team_matches_filter": phase9_team_matches_filter,
        "phase9_team_badges": phase9_team_badges,
        "phase9_team_members": phase9_team_members,
        "phase9_value": phase9_value,
    }


@app.route("/teams/<int:team_id>")
def team_record_detail_phase9b(team_id):
    ensure_phase9_team_tables()

    team = phase9_fetch_team_record(team_id)

    if not team:
        return redirect(url_for("teams"))

    members = phase9_team_members(team)

    return render_template(
        "team_record_detail.html",
        team=team,
        members=members,
    )


@app.route("/teams/submit", methods=["GET", "POST"])
def team_submit_phase9c():
    ensure_phase9_team_tables()

    error = ""

    if request.method == "POST":
        team_name = request.form.get("team_name", "").strip()

        if not team_name:
            error = "Add a team name."
        else:
            now_value = datetime.now().isoformat(timespec="seconds")

            values = {
                "team_name": team_name,
                "aka_names": request.form.get("aka_names", "").strip(),
                "founder_names": request.form.get("founder_names", "").strip(),
                "current_leads": request.form.get("current_leads", "").strip(),
                "borough_scene": request.form.get("borough_scene", "").strip(),
                "era": request.form.get("era", "").strip(),
                "status": request.form.get("status", "").strip() or "Needs Verification",
                "known_for": request.form.get("known_for", "").strip(),
                "bio": request.form.get("bio", "").strip(),
                "source_url": request.form.get("source_url", "").strip(),
                "review_status": request.form.get("review_status", "").strip() or "Pending Review",
                "submitter_name": request.form.get("submitter_name", "").strip(),
                "submitter_contact": request.form.get("submitter_contact", "").strip(),
                "created_at": now_value,
                "updated_at": now_value,
            }

            with engine.begin() as conn:
                columns = phase9_table_columns(conn, "team_records")
                clean_values = {key: value for key, value in values.items() if key in columns}

                columns_sql = ", ".join(clean_values.keys())
                values_sql = ", ".join(f":{key}" for key in clean_values.keys())

                if maintenance_uses_postgres():
                    result = conn.execute(
                        text(f"INSERT INTO team_records ({columns_sql}) VALUES ({values_sql}) RETURNING id"),
                        clean_values,
                    )
                    team_id = result.scalar()
                else:
                    result = conn.execute(
                        text(f"INSERT INTO team_records ({columns_sql}) VALUES ({values_sql})"),
                        clean_values,
                    )
                    team_id = result.lastrowid

            return redirect(url_for("team_record_detail_phase9b", team_id=team_id))

    return render_template("team_submit.html", error=error)


try:
    ensure_phase9_team_tables()
except Exception as exc:
    print(f"Phase 9 team setup skipped: {exc}")


# --- Phase 10A + 10B + 10C submission batch ---
def phase10_endpoint_exists(endpoint_name):
    try:
        return endpoint_name in app.view_functions
    except Exception:
        return False


def phase10_submission_categories():
    return [
        {
            "value": "profile",
            "label": "Dancer / Profile Info",
            "description": "Add or correct a dancer, producer, or community profile.",
            "preferred_endpoint": "submit_info",
            "fallback_path": "/submit",
        },
        {
            "value": "team",
            "label": "Team Info",
            "description": "Add a team, crew, founders, members, lineage, or team history.",
            "preferred_endpoint": "team_submit_phase9c",
            "fallback_path": "/teams/submit",
        },
        {
            "value": "battle",
            "label": "Battle Record",
            "description": "Add a matchup, winner, video, judges, event link, or disputed result.",
            "preferred_endpoint": "battle_submit_phase2",
            "fallback_path": "/battles/add",
        },
        {
            "value": "award",
            "label": "Award Info",
            "description": "Add winners, nominees, categories, years, source links, or award corrections.",
            "preferred_endpoint": "award_submit_phase8c",
            "fallback_path": "/awards/submit",
        },
        {
            "value": "calendar",
            "label": "Calendar Item",
            "description": "Add battles, classes, cyphers, practices, performances, releases, or community dates.",
            "preferred_endpoint": "submit_event",
            "fallback_path": "/events/submit",
        },
        {
            "value": "music",
            "label": "Music / Release Info",
            "description": "Add tracks, projects, producer credits, platforms, source links, or music context.",
            "preferred_endpoint": "submit_music_release",
            "fallback_path": "/litefeet-music",
        },
        {
            "value": "project",
            "label": "Music Project",
            "description": "Add EPs, tapes, playlists, beat packs, compilations, or producer projects.",
            "preferred_endpoint": "submit_music_project",
            "fallback_path": "/litefeet-music/projects/submit",
        },
        {
            "value": "correction",
            "label": "Correction / Context",
            "description": "Correct something already on the Ledger or add missing community context.",
            "preferred_endpoint": "submit_info",
            "fallback_path": "/submit",
        },
        {
            "value": "general",
            "label": "General Ledger Info",
            "description": "Use this when the info does not fit one section yet.",
            "preferred_endpoint": "submit_info",
            "fallback_path": "/submit",
        },
    ]


def phase10_category_by_value(value):
    normalized = str(value or "").strip().lower()

    for item in phase10_submission_categories():
        if item["value"] == normalized:
            return item

    return phase10_submission_categories()[-1]


def phase10_category_url(category_value):
    item = phase10_category_by_value(category_value)
    endpoint = item.get("preferred_endpoint")

    if endpoint and phase10_endpoint_exists(endpoint):
        try:
            return url_for(endpoint)
        except Exception:
            pass

    return item.get("fallback_path", "/submit")


def phase10_suggested_submission_type(category_value):
    mapping = {
        "profile": "profile",
        "team": "team",
        "battle": "battle",
        "award": "award",
        "calendar": "event",
        "music": "music",
        "project": "music_project",
        "correction": "correction",
        "general": "general",
    }

    return mapping.get(str(category_value or "").strip().lower(), "general")


def phase10_build_success_url(title="", category="general", next_url=""):
    try:
        return url_for(
            "submission_success_phase10c",
            title=title or "",
            category=category or "general",
            next=next_url or phase10_category_url(category),
        )
    except Exception:
        return "/submit/success"


@app.context_processor
def inject_phase10_submission_helpers():
    return {
        "phase10_submission_categories": phase10_submission_categories,
        "phase10_category_by_value": phase10_category_by_value,
        "phase10_category_url": phase10_category_url,
        "phase10_suggested_submission_type": phase10_suggested_submission_type,
        "phase10_build_success_url": phase10_build_success_url,
        "phase10_endpoint_exists": phase10_endpoint_exists,
    }


@app.route("/submit/start", methods=["GET", "POST"])
def submit_start_phase10a():
    if request.method == "POST":
        category = request.form.get("category", "general").strip().lower()
        redirect_url = phase10_category_url(category)

        if "?" in redirect_url:
            redirect_url = f"{redirect_url}&from_submit_hub=1"
        else:
            redirect_url = f"{redirect_url}?from_submit_hub=1"

        return redirect(redirect_url)

    return render_template("submit_start.html")


@app.route("/submit/success")
def submission_success_phase10c():
    title = request.args.get("title", "").strip()
    category = request.args.get("category", "general").strip().lower()
    next_url = request.args.get("next", "").strip() or phase10_category_url(category)

    return render_template(
        "submission_success.html",
        title=title,
        category=category,
        next_url=next_url,
    )


@app.route("/submit/category/<category>")
def submit_category_redirect_phase10b(category):
    return redirect(phase10_category_url(category))


# --- Phase 11A + 11B + 11C account dashboard batch ---
def phase11_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase11_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase11_add_column_if_missing(conn, table_name, column_name, column_sql):
    if not phase11_table_exists(conn, table_name):
        return

    columns = phase11_table_columns(conn, table_name)

    if column_name in columns:
        return

    if maintenance_uses_postgres():
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
    else:
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))


def ensure_phase11_account_tables():
    with engine.begin() as conn:
        if maintenance_uses_postgres():
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS saved_items (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER,
                    item_type TEXT,
                    item_id INTEGER,
                    item_title TEXT,
                    item_url TEXT,
                    notes TEXT,
                    saved_status TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )
        else:
            conn.execute(
                text("""
                CREATE TABLE IF NOT EXISTS saved_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    item_type TEXT,
                    item_id INTEGER,
                    item_title TEXT,
                    item_url TEXT,
                    notes TEXT,
                    saved_status TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """)
            )

        for column_name, column_sql in [
            ("user_id", "INTEGER"),
            ("item_type", "TEXT"),
            ("item_id", "INTEGER"),
            ("item_title", "TEXT"),
            ("item_url", "TEXT"),
            ("notes", "TEXT"),
            ("saved_status", "TEXT"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ]:
            phase11_add_column_if_missing(conn, "saved_items", column_name, column_sql)

        if phase11_table_exists(conn, "profile_claims"):
            for column_name, column_sql in [
                ("claim_status", "TEXT"),
                ("admin_note", "TEXT"),
                ("updated_at", "TEXT"),
            ]:
                phase11_add_column_if_missing(conn, "profile_claims", column_name, column_sql)

        if phase11_table_exists(conn, "archive_users"):
            for column_name, column_sql in [
                ("contributor_status", "TEXT"),
                ("contributor_level", "TEXT"),
                ("last_account_activity_at", "TEXT"),
            ]:
                phase11_add_column_if_missing(conn, "archive_users", column_name, column_sql)


def phase11_user():
    try:
        return current_user()
    except Exception:
        return None


def phase11_value(row, *keys, default=""):
    if not row:
        return default

    for key in keys:
        try:
            if key in row.keys() and row[key] not in (None, ""):
                return row[key]
        except Exception:
            pass

        try:
            value = row.get(key)
            if value not in (None, ""):
                return value
        except Exception:
            pass

    return default


def phase11_linked_profile():
    user = phase11_user()

    if not user:
        return None

    helper = globals().get("phase4c_current_user_linked_profile")
    if callable(helper):
        try:
            profile = helper()
            if profile:
                return profile
        except Exception:
            pass

    try:
        linked_profile_id = user["linked_profile_id"]
    except Exception:
        linked_profile_id = None

    if not linked_profile_id:
        return None

    try:
        rows = fetch_all(
            """
            SELECT *
            FROM dancer_profiles
            WHERE id = :profile_id
            LIMIT 1
            """,
            {"profile_id": linked_profile_id},
        )
        return rows[0] if rows else None
    except Exception:
        return None


def phase11_recent_submissions(limit=8):
    user = phase11_user()

    if not user:
        return []

    user_id = user["id"]
    email = phase11_value(user, "email", default="")
    display_name = phase11_value(user, "display_name", "name", "username", default="")

    with engine.connect() as conn:
        if not phase11_table_exists(conn, "submissions"):
            return []

        columns = phase11_table_columns(conn, "submissions")

    clauses = []
    params = {"limit": limit}

    if "user_id" in columns:
        clauses.append("user_id = :user_id")
        params["user_id"] = user_id

    if email and "contact" in columns:
        clauses.append("LOWER(COALESCE(contact, '')) = :email")
        params["email"] = email.lower()

    if display_name and "submitter_name" in columns:
        clauses.append("LOWER(COALESCE(submitter_name, '')) = :display_name")
        params["display_name"] = display_name.lower()

    if not clauses:
        return []

    where_sql = " OR ".join(clauses)

    try:
        return fetch_all(
            f"""
            SELECT *
            FROM submissions
            WHERE {where_sql}
            ORDER BY id DESC
            LIMIT :limit
            """,
            params,
        )
    except Exception:
        return []


def phase11_saved_items(limit=12):
    user = phase11_user()

    if not user:
        return []

    ensure_phase11_account_tables()

    try:
        return fetch_all(
            """
            SELECT *
            FROM saved_items
            WHERE user_id = :user_id
              AND COALESCE(saved_status, 'Saved') != 'Removed'
            ORDER BY id DESC
            LIMIT :limit
            """,
            {"user_id": user["id"], "limit": limit},
        )
    except Exception:
        return []


def phase11_profile_claims(limit=8):
    user = phase11_user()

    if not user:
        return []

    with engine.connect() as conn:
        if not phase11_table_exists(conn, "profile_claims"):
            return []

    try:
        return fetch_all(
            """
            SELECT profile_claims.*,
                   dancer_profiles.dance_name,
                   dancer_profiles.real_name
            FROM profile_claims
            LEFT JOIN dancer_profiles
              ON profile_claims.profile_id = dancer_profiles.id
            WHERE profile_claims.user_id = :user_id
            ORDER BY profile_claims.id DESC
            LIMIT :limit
            """,
            {"user_id": user["id"], "limit": limit},
        )
    except Exception:
        try:
            return fetch_all(
                """
                SELECT *
                FROM profile_claims
                WHERE user_id = :user_id
                ORDER BY id DESC
                LIMIT :limit
                """,
                {"user_id": user["id"], "limit": limit},
            )
        except Exception:
            return []


def phase11_ask_conversations(limit=8):
    user = phase11_user()

    if not user:
        return []

    with engine.connect() as conn:
        if not phase11_table_exists(conn, "ask_conversations"):
            return []

        columns = phase11_table_columns(conn, "ask_conversations")

    clauses = []
    params = {"limit": limit}

    if "user_id" in columns:
        clauses.append("user_id = :user_id")
        params["user_id"] = user["id"]

    if not clauses:
        return []

    try:
        return fetch_all(
            f"""
            SELECT *
            FROM ask_conversations
            WHERE {' OR '.join(clauses)}
            ORDER BY id DESC
            LIMIT :limit
            """,
            params,
        )
    except Exception:
        return []


def phase11_account_stats():
    submissions = phase11_recent_submissions(limit=100)
    saved = phase11_saved_items(limit=100)
    claims = phase11_profile_claims(limit=100)
    ask_rows = phase11_ask_conversations(limit=100)

    return {
        "submissions_count": len(submissions),
        "saved_count": len(saved),
        "claims_count": len(claims),
        "ask_count": len(ask_rows),
        "linked_profile": phase11_linked_profile(),
    }


def phase11_item_title(item):
    return phase11_value(item, "item_title", "title", "name", default="Saved Item")


def phase11_item_url(item):
    return phase11_value(item, "item_url", "url", "source_url", default="")


def phase11_submission_status(item):
    return phase11_value(item, "review_status", "status", default="Pending Review")


@app.context_processor
def inject_phase11_account_helpers():
    return {
        "phase11_user": phase11_user,
        "phase11_linked_profile": phase11_linked_profile,
        "phase11_recent_submissions": phase11_recent_submissions,
        "phase11_saved_items": phase11_saved_items,
        "phase11_profile_claims": phase11_profile_claims,
        "phase11_ask_conversations": phase11_ask_conversations,
        "phase11_account_stats": phase11_account_stats,
        "phase11_item_title": phase11_item_title,
        "phase11_item_url": phase11_item_url,
        "phase11_submission_status": phase11_submission_status,
        "phase11_value": phase11_value,
    }


@app.route("/account/dashboard")
def account_dashboard_phase11():
    user = phase11_user()

    if not user:
        return redirect(url_for("account_login", next=url_for("account_dashboard_phase11")))

    return render_template("account_home.html")


@app.route("/account/saved-items/<int:saved_item_id>/remove", methods=["POST"])
def account_remove_saved_item_phase11(saved_item_id):
    user = phase11_user()

    if not user:
        return redirect(url_for("account_login"))

    ensure_phase11_account_tables()

    execute_query(
        """
        UPDATE saved_items
        SET saved_status = 'Removed',
            updated_at = :updated_at
        WHERE id = :saved_item_id
          AND user_id = :user_id
        """,
        {
            "saved_item_id": saved_item_id,
            "user_id": user["id"],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        },
    )

    return redirect(url_for("account_dashboard_phase11"))


@app.route("/account/profile-claims/<int:claim_id>/withdraw", methods=["POST"])
def account_withdraw_profile_claim_phase11(claim_id):
    user = phase11_user()

    if not user:
        return redirect(url_for("account_login"))

    ensure_phase11_account_tables()

    with engine.connect() as conn:
        if not phase11_table_exists(conn, "profile_claims"):
            return redirect(url_for("account_dashboard_phase11"))

    execute_query(
        """
        UPDATE profile_claims
        SET claim_status = 'Withdrawn',
            updated_at = :updated_at
        WHERE id = :claim_id
          AND user_id = :user_id
          AND COALESCE(claim_status, 'Pending Review') != 'Approved'
        """,
        {
            "claim_id": claim_id,
            "user_id": user["id"],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        },
    )

    return redirect(url_for("account_dashboard_phase11"))


try:
    ensure_phase11_account_tables()
except Exception as exc:
    print(f"Phase 11 account setup skipped: {exc}")


# --- Phase 12A + 12B + 12C admin command center batch ---
def phase12_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


def phase12_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase12_count_table(table_name):
    try:
        with engine.connect() as conn:
            if not phase12_table_exists(conn, table_name):
                return 0

            result = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}"))
            return int(result.scalar() or 0)
    except Exception:
        return 0


def phase12_count_where(table_name, where_sql="", params=None):
    params = params or {}

    try:
        with engine.connect() as conn:
            if not phase12_table_exists(conn, table_name):
                return 0

            query = f"SELECT COUNT(*) FROM {table_name}"
            if where_sql:
                query += f" WHERE {where_sql}"

            result = conn.execute(text(query), params)
            return int(result.scalar() or 0)
    except Exception:
        return 0


def phase12_recent_rows(table_name, limit=8):
    try:
        with engine.connect() as conn:
            if not phase12_table_exists(conn, table_name):
                return []

        return fetch_all(
            f"""
            SELECT *
            FROM {table_name}
            ORDER BY id DESC
            LIMIT :limit
            """,
            {"limit": limit},
        )
    except Exception:
        return []


def phase12_endpoint_exists(endpoint_name):
    try:
        return endpoint_name in app.view_functions
    except Exception:
        return False


def phase12_url_for(endpoint_name, fallback="#"):
    if phase12_endpoint_exists(endpoint_name):
        try:
            return url_for(endpoint_name)
        except Exception:
            return fallback

    return fallback


def phase12_site_status():
    maintenance_value = "unknown"

    try:
        maintenance_value = get_site_setting("maintenance_mode", "off")
    except Exception:
        try:
            maintenance_value = get_site_setting("maintenance_mode")
        except Exception:
            maintenance_value = "unknown"

    db_label = "Postgres" if maintenance_uses_postgres() else "SQLite/local"

    return {
        "maintenance_mode": maintenance_value,
        "database": db_label,
        "submissions": phase12_count_table("submissions"),
        "profiles": phase12_count_table("dancer_profiles"),
        "users": phase12_count_table("archive_users"),
        "ask_conversations": phase12_count_table("ask_conversations"),
        "music_items": phase12_count_table("media_items"),
        "battle_records": phase12_count_table("battle_records"),
        "award_records": phase12_count_table("award_records"),
        "team_records": phase12_count_table("team_records"),
    }


def phase12_review_queue_cards():
    cards = [
        {
            "label": "General Submissions",
            "count": phase12_count_where(
                "submissions",
                "COALESCE(review_status, 'Pending Review') IN ('Pending Review', 'Needs Verification', 'Needs Review')",
            ),
            "total": phase12_count_table("submissions"),
            "endpoint": "admin_submissions",
            "fallback": "/admin/submissions",
            "description": "New records, corrections, and general info.",
        },
        {
            "label": "Ledger Review / Context",
            "count": phase12_count_where(
                "community_perspectives",
                "COALESCE(perspective_status, 'Pending Review') IN ('Pending Review', 'Needs Review')",
            ),
            "total": phase12_count_table("community_perspectives"),
            "endpoint": "admin_phase2_moderation",
            "fallback": "/admin/phase2",
            "description": "Community context, disputes, corrections, and memory.",
        },
        {
            "label": "Profile Claims",
            "count": phase12_count_where(
                "profile_claims",
                "COALESCE(claim_status, 'Pending Review') IN ('Pending Review', 'Needs Review')",
            ),
            "total": phase12_count_table("profile_claims"),
            "endpoint": "admin_phase2_moderation",
            "fallback": "/admin/phase2",
            "description": "People claiming or linking Ledger profiles.",
        },
        {
            "label": "Profile Edits",
            "count": phase12_count_where(
                "profile_edit_logs",
                "COALESCE(edit_status, 'Logged') IN ('Logged', 'Needs Follow-up')",
            ),
            "total": phase12_count_table("profile_edit_logs"),
            "endpoint": "admin_profile_corrections_phase4e",
            "fallback": "/admin/profile-corrections",
            "description": "Updates made by approved profile owners.",
        },
        {
            "label": "Ask Feedback",
            "count": phase12_count_where(
                "ask_feedback",
                "COALESCE(feedback_status, 'New') IN ('New', 'Needs Fix', 'Needs Context')",
            ),
            "total": phase12_count_table("ask_feedback"),
            "endpoint": "admin_ask_feedback_phase3f",
            "fallback": "/admin/ask-feedback",
            "description": "Feedback on Ask the Ledger answers.",
        },
        {
            "label": "Calendar Review",
            "count": phase12_count_where(
                "calendar_item_metadata",
                "COALESCE(visibility_status, 'Needs Review') IN ('Needs Review', 'Draft') OR COALESCE(review_status, 'Pending Review') IN ('Pending Review', 'Needs Verification')",
            ),
            "total": phase12_count_table("calendar_item_metadata"),
            "endpoint": "admin_calendar_review_phase5c",
            "fallback": "/admin/calendar-review",
            "description": "Event metadata, visibility, and calendar details.",
        },
        {
            "label": "Music Feedback",
            "count": phase12_count_where(
                "music_feedback",
                "COALESCE(feedback_status, 'New') IN ('New', 'Needs Follow-up', 'Needs Source')",
            ),
            "total": phase12_count_table("music_feedback"),
            "endpoint": "admin_music_feedback_phase6c",
            "fallback": "/admin/music-feedback",
            "description": "Reactions, corrections, ratings, and music context.",
        },
        {
            "label": "Battle Records",
            "count": phase12_count_where(
                "battle_records",
                "COALESCE(review_status, 'Pending Review') IN ('Pending Review', 'Needs Verification', 'Disputed')",
            ),
            "total": phase12_count_table("battle_records"),
            "endpoint": "battles",
            "fallback": "/battles",
            "description": "Matchups, winners, source links, and disputed results.",
        },
        {
            "label": "Awards",
            "count": phase12_count_where(
                "award_records",
                "COALESCE(review_status, 'Pending Review') IN ('Pending Review', 'Needs Verification', 'Disputed')",
            ),
            "total": phase12_count_table("award_records"),
            "endpoint": "awards",
            "fallback": "/awards",
            "description": "Award winners, nominees, categories, and sources.",
        },
        {
            "label": "Teams",
            "count": phase12_count_where(
                "team_records",
                "COALESCE(review_status, 'Pending Review') IN ('Pending Review', 'Needs Verification', 'Disputed')",
            ),
            "total": phase12_count_table("team_records"),
            "endpoint": "teams",
            "fallback": "/people/teams",
            "description": "Team history, founders, members, and source links.",
        },
    ]

    return cards


def phase12_public_quick_links():
    return [
        {"label": "Home", "endpoint": "index", "fallback": "/"},
        {"label": "Ask", "endpoint": "ask_archive", "fallback": "/ask"},
        {"label": "Submission Hub", "endpoint": "submit_start_phase10a", "fallback": "/submit/start"},
        {"label": "People & Teams", "endpoint": "dancers", "fallback": "/people/dancers"},
        {"label": "Calendar", "endpoint": "events", "fallback": "/events"},
        {"label": "LiteFeet Music", "endpoint": "litefeet_music", "fallback": "/litefeet-music"},
        {"label": "Battles", "endpoint": "battles", "fallback": "/battles"},
        {"label": "Awards", "endpoint": "awards", "fallback": "/awards"},
        {"label": "Teams", "endpoint": "teams", "fallback": "/people/teams"},
        {"label": "Ledger Review", "endpoint": "ledger_review", "fallback": "/ledger-review"},
    ]


def phase12_admin_quick_links():
    return [
        {"label": "Deploy Status", "endpoint": "admin_deploy_status_phase2i", "fallback": "/admin/deploy-status"},
        {"label": "Maintenance", "endpoint": "admin_maintenance", "fallback": "/admin/maintenance"},
        {"label": "Phase 2 Review", "endpoint": "admin_phase2_moderation", "fallback": "/admin/phase2"},
        {"label": "Ask Feedback", "endpoint": "admin_ask_feedback_phase3f", "fallback": "/admin/ask-feedback"},
        {"label": "Profile Corrections", "endpoint": "admin_profile_corrections_phase4e", "fallback": "/admin/profile-corrections"},
        {"label": "Calendar Review", "endpoint": "admin_calendar_review_phase5c", "fallback": "/admin/calendar-review"},
        {"label": "Music Feedback", "endpoint": "admin_music_feedback_phase6c", "fallback": "/admin/music-feedback"},
    ]


def phase12_recent_activity():
    activity = []

    for table_name, label, title_keys, endpoint, fallback in [
        ("submissions", "Submission", ["title", "submission_type"], "admin_submissions", "/admin/submissions"),
        ("community_perspectives", "Context", ["review_label", "related_type"], "admin_phase2_moderation", "/admin/phase2"),
        ("ask_feedback", "Ask Feedback", ["rating_label", "feedback_text"], "admin_ask_feedback_phase3f", "/admin/ask-feedback"),
        ("music_feedback", "Music Feedback", ["reaction_label", "feedback_text"], "admin_music_feedback_phase6c", "/admin/music-feedback"),
        ("profile_edit_logs", "Profile Edit", ["edit_action", "edit_status"], "admin_profile_corrections_phase4e", "/admin/profile-corrections"),
    ]:
        rows = phase12_recent_rows(table_name, limit=5)

        for row in rows:
            title = ""

            for key in title_keys:
                try:
                    if key in row.keys() and row[key]:
                        title = str(row[key])
                        break
                except Exception:
                    pass

            if not title:
                title = f"{label} #{row['id'] if 'id' in row.keys() else ''}"

            created = ""

            for key in ["created_at", "updated_at"]:
                try:
                    if key in row.keys() and row[key]:
                        created = row[key]
                        break
                except Exception:
                    pass

            activity.append(
                {
                    "label": label,
                    "title": title,
                    "created_at": created,
                    "url": phase12_url_for(endpoint, fallback),
                }
            )

    activity.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return activity[:12]


@app.context_processor
def inject_phase12_admin_helpers():
    return {
        "phase12_site_status": phase12_site_status,
        "phase12_review_queue_cards": phase12_review_queue_cards,
        "phase12_public_quick_links": phase12_public_quick_links,
        "phase12_admin_quick_links": phase12_admin_quick_links,
        "phase12_recent_activity": phase12_recent_activity,
        "phase12_endpoint_exists": phase12_endpoint_exists,
        "phase12_url_for": phase12_url_for,
        "phase12_count_table": phase12_count_table,
        "phase12_count_where": phase12_count_where,
    }


@app.route("/admin/command-center")
def admin_command_center_phase12():
    gate = phase12_admin_required()
    if gate:
        return gate

    return render_template("admin_home.html")


# --- Phase 13A + 13B + 13C public polish batch ---
def phase13_endpoint_exists(endpoint_name):
    try:
        return endpoint_name in app.view_functions
    except Exception:
        return False


def phase13_url_for(endpoint_name, fallback="#", **kwargs):
    if phase13_endpoint_exists(endpoint_name):
        try:
            return url_for(endpoint_name, **kwargs)
        except Exception:
            return fallback

    return fallback


def phase13_public_nav_links():
    return [
        {"label": "Home", "endpoint": "index", "fallback": "/"},
        {"label": "Ask", "endpoint": "ask_archive", "fallback": "/ask"},
        {"label": "Calendar", "endpoint": "events", "fallback": "/events"},
        {"label": "People & Teams", "endpoint": "dancers", "fallback": "/people/dancers"},
        {"label": "Music", "endpoint": "litefeet_music", "fallback": "/litefeet-music"},
        {"label": "Battles", "endpoint": "battles", "fallback": "/battles"},
        {"label": "Awards", "endpoint": "awards", "fallback": "/awards"},
        {"label": "Submit", "endpoint": "submit_start_phase10a", "fallback": "/submit/start"},
    ]


def phase13_account_nav_label():
    user = None

    try:
        user = current_user()
    except Exception:
        user = None

    return "Account" if user else "Log In"


def phase13_account_nav_url():
    user = None

    try:
        user = current_user()
    except Exception:
        user = None

    if user:
        return phase13_url_for("account_dashboard_phase11", "/account/dashboard")

    return phase13_url_for("account_login", "/account/login")


def phase13_page_meta_defaults():
    return {
        "site_name": "The LiteFeet Ledger",
        "default_title": "The LiteFeet Ledger | LiteFeet Culture Ledger",
        "default_description": "The LiteFeet Ledger is a community-powered archive for LiteFeet history, dancers, teams, battles, music, events, awards, and verified records.",
        "default_image": "",
    }


def phase13_public_page_descriptions():
    return {
        "/": "Search and explore LiteFeet culture through people, teams, battles, music, events, awards, and community-submitted records.",
        "/ask": "Ask the Ledger questions about LiteFeet people, teams, events, battles, music, and community records.",
        "/events": "Browse battles, classes, cyphers, workshops, performances, music releases, practices, and community dates.",
        "/calendar": "Browse battles, classes, cyphers, workshops, performances, music releases, practices, and community dates.",
        "/people/dancers": "Browse LiteFeet dancers, producers, community figures, profiles, teams, and profile records.",
        "/people/producers": "Browse LiteFeet producers, beatmakers, DJs, and music contributors connected to the culture.",
        "/people/teams": "Browse LiteFeet teams, crews, founders, members, lineages, borough scenes, and team history.",
        "/litefeet-music": "Browse LiteFeet tracks, projects, battle music, producer records, videos, and release links.",
        "/battles": "Browse LiteFeet battle records, matchups, winners, videos, event links, and records needing confirmation.",
        "/awards": "Browse LiteFeet award records, nominees, winners, categories, years, and source links.",
        "/submit/start": "Submit LiteFeet records, corrections, source links, events, music, battles, awards, teams, and community context.",
        "/about": "Learn how The LiteFeet Ledger preserves LiteFeet history through community records, sources, corrections, and verification.",
    }


def phase13_current_page_description():
    descriptions = phase13_public_page_descriptions()
    path = request.path.rstrip("/") or "/"

    return descriptions.get(path, phase13_page_meta_defaults()["default_description"])


def phase13_public_status_line():
    return "A living LiteFeet record built from sources, community memory, corrections, and verification."


@app.context_processor
def inject_phase13_public_polish_helpers():
    return {
        "phase13_endpoint_exists": phase13_endpoint_exists,
        "phase13_url_for": phase13_url_for,
        "phase13_public_nav_links": phase13_public_nav_links,
        "phase13_account_nav_label": phase13_account_nav_label,
        "phase13_account_nav_url": phase13_account_nav_url,
        "phase13_page_meta_defaults": phase13_page_meta_defaults,
        "phase13_current_page_description": phase13_current_page_description,
        "phase13_public_status_line": phase13_public_status_line,
    }


# --- Phase 13 hotfix: music feedback compatibility + request-safe meta helper ---
def ensure_phase13_music_feedback_compat_columns():
    with engine.begin() as conn:
        table_exists = False

        if maintenance_uses_postgres():
            rows = conn.execute(
                text("""
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                      AND table_name = 'music_feedback'
                    LIMIT 1
                """)
            ).fetchall()
            table_exists = bool(rows)
        else:
            rows = conn.execute(
                text("""
                    SELECT name
                    FROM sqlite_master
                    WHERE type = 'table'
                      AND name = 'music_feedback'
                    LIMIT 1
                """)
            ).fetchall()
            table_exists = bool(rows)

        if not table_exists:
            return

        if maintenance_uses_postgres():
            existing_columns = {
                row[0]
                for row in conn.execute(
                    text("""
                        SELECT column_name
                        FROM information_schema.columns
                        WHERE table_name = 'music_feedback'
                    """)
                ).fetchall()
            }

            for column_name, column_sql in [
                ("rating", "INTEGER"),
                ("would_lab", "INTEGER DEFAULT 0"),
                ("would_shoot_video", "INTEGER DEFAULT 0"),
                ("would_battle", "INTEGER DEFAULT 0"),
            ]:
                if column_name not in existing_columns:
                    conn.execute(text(f"ALTER TABLE music_feedback ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
        else:
            existing_columns = {
                row[1]
                for row in conn.execute(text("PRAGMA table_info(music_feedback)")).fetchall()
            }

            for column_name, column_sql in [
                ("rating", "INTEGER"),
                ("would_lab", "INTEGER DEFAULT 0"),
                ("would_shoot_video", "INTEGER DEFAULT 0"),
                ("would_battle", "INTEGER DEFAULT 0"),
            ]:
                if column_name not in existing_columns:
                    conn.execute(text(f"ALTER TABLE music_feedback ADD COLUMN {column_name} {column_sql}"))

        # Backfill old-column compatibility from the newer feedback fields.
        try:
            conn.execute(
                text("""
                    UPDATE music_feedback
                    SET rating = COALESCE(rating, rating_value)
                    WHERE rating IS NULL
                      AND rating_value IS NOT NULL
                """)
            )
        except Exception:
            pass

        try:
            conn.execute(
                text("""
                    UPDATE music_feedback
                    SET would_lab = CASE
                            WHEN LOWER(COALESCE(reaction_label, '')) LIKE '%lab%' THEN 1
                            ELSE COALESCE(would_lab, 0)
                        END,
                        would_shoot_video = CASE
                            WHEN LOWER(COALESCE(reaction_label, '')) LIKE '%video%' THEN 1
                            ELSE COALESCE(would_shoot_video, 0)
                        END,
                        would_battle = CASE
                            WHEN LOWER(COALESCE(reaction_label, '')) LIKE '%battle%' THEN 1
                            ELSE COALESCE(would_battle, 0)
                        END
                """)
            )
        except Exception:
            pass


# Override the Phase 13 helper so smoke checks can call it outside a request safely.
def phase13_current_page_description():
    try:
        path = request.path.rstrip("/") or "/"
    except RuntimeError:
        return phase13_page_meta_defaults()["default_description"]
    except Exception:
        return phase13_page_meta_defaults()["default_description"]

    descriptions = phase13_public_page_descriptions()
    return descriptions.get(path, phase13_page_meta_defaults()["default_description"])


try:
    ensure_phase13_music_feedback_compat_columns()
except Exception as exc:
    print(f"Phase 13 music feedback compatibility skipped: {exc}")


# --- Phase 14A + 14B + 14C speed cleanup batch ---
def phase14_admin_required():
    if not current_user_is_admin():
        return redirect(url_for("admin_login"))
    return None


def phase14_perf_counter():
    return __import__("time").perf_counter()


@app.before_request
def phase14_request_timer_start():
    try:
        request.environ["phase14_request_start"] = phase14_perf_counter()
    except Exception:
        pass


@app.after_request
def phase14_add_timing_header(response):
    try:
        started = request.environ.get("phase14_request_start")
        if started:
            elapsed_ms = round((phase14_perf_counter() - started) * 1000, 2)
            response.headers["X-Ledger-Response-Time-ms"] = str(elapsed_ms)
    except Exception:
        pass

    return response


def phase14_table_exists(conn, table_name):
    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
            """),
            {"table_name": table_name},
        ).fetchall()
        return bool(rows)

    rows = conn.execute(
        text("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
        """),
        {"table_name": table_name},
    ).fetchall()
    return bool(rows)


def phase14_table_columns(conn, table_name):
    if "ledger_table_columns" in globals():
        return ledger_table_columns(conn, table_name)

    if maintenance_uses_postgres():
        rows = conn.execute(
            text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
            """),
            {"table_name": table_name},
        ).fetchall()
        return {row[0] for row in rows}

    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row[1] for row in rows}


def phase14_index_name(table_name, columns):
    raw = "idx_phase14_" + table_name + "_" + "_".join(columns)
    clean = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in raw)
    return clean[:58]


def phase14_add_index(conn, table_name, columns):
    if not phase14_table_exists(conn, table_name):
        return False

    existing_columns = phase14_table_columns(conn, table_name)

    for column in columns:
        if column not in existing_columns:
            return False

    index_name = phase14_index_name(table_name, columns)
    column_sql = ", ".join(columns)

    conn.execute(text(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name} ({column_sql})"))
    return True


def ensure_phase14_performance_indexes():
    index_plan = [
        ("submissions", ["submission_type"]),
        ("submissions", ["review_status"]),
        ("submissions", ["created_at"]),
        ("submissions", ["submission_type", "review_status"]),

        ("dancer_profiles", ["status"]),
        ("dancer_profiles", ["dance_name"]),
        ("dancer_profiles", ["profile_slug"]),
        ("dancer_profiles", ["team_affiliation"]),

        ("media_items", ["media_type"]),
        ("media_items", ["status"]),
        ("media_items", ["release_date"]),
        ("media_items", ["created_at"]),
        ("media_items", ["media_type", "status"]),

        ("music_feedback", ["media_item_id"]),
        ("music_feedback", ["item_id"]),
        ("music_feedback", ["release_id"]),
        ("music_feedback", ["created_at"]),

        ("calendar_item_metadata", ["submission_id"]),
        ("calendar_item_metadata", ["calendar_type"]),
        ("calendar_item_metadata", ["visibility_status"]),
        ("calendar_item_metadata", ["review_status"]),

        ("battle_records", ["review_status"]),
        ("battle_records", ["battle_type"]),
        ("battle_records", ["event_date"]),

        ("award_records", ["review_status"]),
        ("award_records", ["award_year"]),
        ("award_records", ["organizer"]),
        ("award_records", ["category"]),

        ("team_records", ["review_status"]),
        ("team_records", ["team_name"]),
        ("team_records", ["status"]),

        ("community_perspectives", ["related_type"]),
        ("community_perspectives", ["related_id"]),
        ("community_perspectives", ["perspective_status"]),

        ("ask_conversations", ["user_id"]),
        ("ask_conversations", ["status"]),
        ("ask_conversations", ["created_at"]),

        ("ask_messages", ["conversation_id"]),

        ("ask_feedback", ["conversation_id"]),
        ("ask_feedback", ["feedback_status"]),

        ("profile_claims", ["user_id"]),
        ("profile_claims", ["profile_id"]),
        ("profile_claims", ["claim_status"]),

        ("saved_items", ["user_id"]),
        ("saved_items", ["saved_status"]),
    ]

    created_or_confirmed = []

    with engine.begin() as conn:
        for table_name, columns in index_plan:
            try:
                if phase14_add_index(conn, table_name, columns):
                    created_or_confirmed.append(f"{table_name}({', '.join(columns)})")
            except Exception as exc:
                print(f"Phase 14 index skipped for {table_name}({columns}): {exc}")

    return created_or_confirmed


def phase14_table_count(table_name):
    try:
        with engine.connect() as conn:
            if not phase14_table_exists(conn, table_name):
                return 0

            return int(conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar() or 0)
    except Exception:
        return 0


def phase14_database_snapshot():
    tables = [
        "submissions",
        "archive_users",
        "dancer_profiles",
        "media_items",
        "music_feedback",
        "ask_conversations",
        "ask_messages",
        "ask_feedback",
        "profile_claims",
        "saved_items",
        "calendar_item_metadata",
        "battle_records",
        "award_records",
        "team_records",
        "community_perspectives",
    ]

    return [
        {
            "table": table_name,
            "count": phase14_table_count(table_name),
        }
        for table_name in tables
    ]


def phase14_performance_notes():
    return [
        "If local routes are fast but Render is slow, hosting cold starts or plan limits are likely.",
        "If one route is slow locally, optimize that route/template before upgrading Render.",
        "If all public pages are slow locally, reduce repeated database calls and heavy template loops.",
        "If pages are fast after warmup but slow on first hit, caching or Render plan changes may help.",
    ]


@app.context_processor
def inject_phase14_performance_helpers():
    return {
        "phase14_database_snapshot": phase14_database_snapshot,
        "phase14_performance_notes": phase14_performance_notes,
    }


@app.route("/admin/performance")
def admin_performance_phase14():
    gate = phase14_admin_required()
    if gate:
        return gate

    indexes = ensure_phase14_performance_indexes()

    return render_template(
        "admin_performance.html",
        database_snapshot=phase14_database_snapshot(),
        indexes=indexes,
        notes=phase14_performance_notes(),
    )


try:
    ensure_phase14_performance_indexes()
except Exception as exc:
    print(f"Phase 14 performance indexes skipped: {exc}")


# --- Phase 14 admin quick link override ---
def phase12_admin_quick_links():
    return [
        {"label": "Deploy Status", "endpoint": "admin_deploy_status_phase2i", "fallback": "/admin/deploy-status"},
        {"label": "Performance", "endpoint": "admin_performance_phase14", "fallback": "/admin/performance"},
        {"label": "Maintenance", "endpoint": "admin_maintenance", "fallback": "/admin/maintenance"},
        {"label": "Phase 2 Review", "endpoint": "admin_phase2_moderation", "fallback": "/admin/phase2"},
        {"label": "Ask Feedback", "endpoint": "admin_ask_feedback_phase3f", "fallback": "/admin/ask-feedback"},
        {"label": "Profile Corrections", "endpoint": "admin_profile_corrections_phase4e", "fallback": "/admin/profile-corrections"},
        {"label": "Calendar Review", "endpoint": "admin_calendar_review_phase5c", "fallback": "/admin/calendar-review"},
        {"label": "Music Feedback", "endpoint": "admin_music_feedback_phase6c", "fallback": "/admin/music-feedback"},
    ]


# --- Phase 14D live speed hotfix: cached site settings ---
_PHASE14D_SITE_SETTING_CACHE = {}
_PHASE14D_SITE_SETTING_TTL_SECONDS = 30

try:
    _phase14d_original_get_site_setting = get_site_setting
except Exception:
    _phase14d_original_get_site_setting = None

try:
    _phase14d_original_set_site_setting = set_site_setting
except Exception:
    _phase14d_original_set_site_setting = None


def get_site_setting(key, default=None):
    import time

    cache_key = str(key)
    now = time.time()
    cached = _PHASE14D_SITE_SETTING_CACHE.get(cache_key)

    if cached:
        cached_at, cached_value = cached
        if now - cached_at <= _PHASE14D_SITE_SETTING_TTL_SECONDS:
            return cached_value

    if callable(_phase14d_original_get_site_setting):
        value = _phase14d_original_get_site_setting(key, default)
    else:
        value = default

    _PHASE14D_SITE_SETTING_CACHE[cache_key] = (now, value)
    return value


def set_site_setting(key, value):
    if callable(_phase14d_original_set_site_setting):
        result = _phase14d_original_set_site_setting(key, value)
    else:
        result = None

    try:
        _PHASE14D_SITE_SETTING_CACHE.pop(str(key), None)
    except Exception:
        pass

    return result


@app.route("/healthz/db")
def healthz_db_phase14d():
    import time

    started = time.perf_counter()

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_ms = round((time.perf_counter() - started) * 1000, 2)
        return f"ok db_ms={db_ms}", 200
    except Exception as exc:
        db_ms = round((time.perf_counter() - started) * 1000, 2)
        return f"db_error db_ms={db_ms} {exc}", 500


# --- Calendar public route hotfix ---
def phase_calendar_public_path():
    return "/calendar"


# Make /calendar the public-facing calendar URL if it is not already registered.
try:
    _calendar_route_exists = any(str(rule.rule) == "/calendar" for rule in app.url_map.iter_rules())
except Exception:
    _calendar_route_exists = False

if not _calendar_route_exists:
    @app.route("/calendar")
    def calendar_public_hotfix():
        return events()


# --- Site settings network-safe hotfix ---
# Prevent temporary Render/Postgres network errors in site_settings from crashing public pages.
_SITE_SETTINGS_CACHE = {}
_SITE_SETTINGS_CACHE_TTL_SECONDS = 30
_SITE_SETTINGS_TABLE_READY = False


def _site_setting_default_value(key, default=None):
    defaults = {
        "maintenance_mode": "off",
        "maintenance_message": "",
        "allow_public_submissions": "on",
    }
    return defaults.get(key, default)


def ensure_site_settings_table_network_safe():
    global _SITE_SETTINGS_TABLE_READY

    if _SITE_SETTINGS_TABLE_READY:
        return True

    try:
        with engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS site_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
        _SITE_SETTINGS_TABLE_READY = True
        return True
    except Exception as exc:
        print(f"site_settings table check skipped because database was unavailable: {exc}")
        return False


def get_site_setting_network_safe(key, default=None):
    import time

    now = time.time()
    cached = _SITE_SETTINGS_CACHE.get(key)

    if cached:
        value, expires_at = cached
        if now < expires_at:
            return value

    fallback = _site_setting_default_value(key, default)

    # Do not let a Postgres/network issue break public pages.
    try:
        table_ready = ensure_site_settings_table_network_safe()
        if not table_ready:
            _SITE_SETTINGS_CACHE[key] = (fallback, now + _SITE_SETTINGS_CACHE_TTL_SECONDS)
            return fallback

        row = fetch_one(
            "SELECT value FROM site_settings WHERE key = :key",
            {"key": key},
        )

        if row and row.get("value") is not None:
            value = row.get("value")
        else:
            value = fallback

        _SITE_SETTINGS_CACHE[key] = (value, now + _SITE_SETTINGS_CACHE_TTL_SECONDS)
        return value
    except Exception as exc:
        print(f"site_settings get failed for {key}; using fallback: {exc}")
        _SITE_SETTINGS_CACHE[key] = (fallback, now + _SITE_SETTINGS_CACHE_TTL_SECONDS)
        return fallback


def set_site_setting_network_safe(key, value):
    global _SITE_SETTINGS_TABLE_READY

    _SITE_SETTINGS_CACHE.pop(key, None)

    try:
        table_ready = ensure_site_settings_table_network_safe()
        if not table_ready:
            raise RuntimeError("site_settings table unavailable")

        if engine.dialect.name == "postgresql":
            execute_query(
                """
                INSERT INTO site_settings (key, value, updated_at)
                VALUES (:key, :value, CURRENT_TIMESTAMP)
                ON CONFLICT (key)
                DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
                """,
                {"key": key, "value": value},
            )
        else:
            execute_query(
                """
                INSERT OR REPLACE INTO site_settings (key, value, updated_at)
                VALUES (:key, :value, CURRENT_TIMESTAMP)
                """,
                {"key": key, "value": value},
            )

        _SITE_SETTINGS_CACHE[key] = (value, 0)
        return True
    except Exception as exc:
        print(f"site_settings set failed for {key}: {exc}")
        raise


# Override older site setting helpers globally.
ensure_site_settings_table = ensure_site_settings_table_network_safe
get_site_setting = get_site_setting_network_safe
set_site_setting = set_site_setting_network_safe


# --- Error pages, logging, and admin dashboard card ---
def ensure_error_events_table():
    try:
        if engine.dialect.name == "postgresql":
            execute_query("""
                CREATE TABLE IF NOT EXISTS error_events (
                    id SERIAL PRIMARY KEY,
                    status_code INTEGER,
                    path TEXT,
                    method TEXT,
                    referrer TEXT,
                    user_agent TEXT,
                    remote_addr TEXT,
                    user_id TEXT,
                    error_type TEXT,
                    error_message TEXT,
                    traceback_text TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        else:
            execute_query("""
                CREATE TABLE IF NOT EXISTS error_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status_code INTEGER,
                    path TEXT,
                    method TEXT,
                    referrer TEXT,
                    user_agent TEXT,
                    remote_addr TEXT,
                    user_id TEXT,
                    error_type TEXT,
                    error_message TEXT,
                    traceback_text TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        return True
    except Exception as exc:
        print(f"error_events table check skipped: {exc}")
        return False


def log_error_event(status_code, error=None):
    # Never let error logging cause a second error.
    try:
        import traceback as traceback_module

        if not ensure_error_events_table():
            return False

        active_user = None
        try:
            active_user = current_user()
        except Exception:
            active_user = None

        original_error = getattr(error, "original_exception", None) or error

        error_type = type(original_error).__name__ if original_error else ""
        error_message = str(original_error)[:2000] if original_error else ""

        traceback_text = ""
        if original_error:
            try:
                traceback_text = "".join(
                    traceback_module.format_exception(
                        type(original_error),
                        original_error,
                        original_error.__traceback__,
                    )
                )[-12000:]
            except Exception:
                traceback_text = ""

        execute_query(
            """
            INSERT INTO error_events (
                status_code, path, method, referrer, user_agent, remote_addr,
                user_id, error_type, error_message, traceback_text
            )
            VALUES (
                :status_code, :path, :method, :referrer, :user_agent, :remote_addr,
                :user_id, :error_type, :error_message, :traceback_text
            )
            """,
            {
                "status_code": status_code,
                "path": request.path,
                "method": request.method,
                "referrer": request.referrer or "",
                "user_agent": request.headers.get("User-Agent", ""),
                "remote_addr": request.headers.get("X-Forwarded-For", request.remote_addr or ""),
                "user_id": str(active_user.get("id", "")) if active_user else "",
                "error_type": error_type,
                "error_message": error_message,
                "traceback_text": traceback_text,
            },
        )
        return True
    except Exception as exc:
        print(f"error logging skipped: {exc}")
        return False


def get_admin_error_log_summary():
    summary = {
        "recent_count": 0,
        "recent_500_count": 0,
        "recent_404_count": 0,
        "latest_path": "",
        "latest_created_at": "",
    }

    try:
        if not ensure_error_events_table():
            return summary

        row = fetch_one("""
            SELECT
                COUNT(*) AS recent_count,
                SUM(CASE WHEN status_code = 500 THEN 1 ELSE 0 END) AS recent_500_count,
                SUM(CASE WHEN status_code = 404 THEN 1 ELSE 0 END) AS recent_404_count
            FROM error_events
            WHERE created_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'
        """) if engine.dialect.name == "postgresql" else fetch_one("""
            SELECT
                COUNT(*) AS recent_count,
                SUM(CASE WHEN status_code = 500 THEN 1 ELSE 0 END) AS recent_500_count,
                SUM(CASE WHEN status_code = 404 THEN 1 ELSE 0 END) AS recent_404_count
            FROM error_events
            WHERE created_at >= datetime('now', '-1 day')
        """)

        latest = fetch_one("""
            SELECT path, created_at
            FROM error_events
            ORDER BY created_at DESC
            LIMIT 1
        """)

        if row:
            summary["recent_count"] = row.get("recent_count") or 0
            summary["recent_500_count"] = row.get("recent_500_count") or 0
            summary["recent_404_count"] = row.get("recent_404_count") or 0

        if latest:
            summary["latest_path"] = latest.get("path") or ""
            summary["latest_created_at"] = latest.get("created_at") or ""

        return summary
    except Exception as exc:
        print(f"Could not build error log summary: {exc}")
        return summary


@app.context_processor
def inject_admin_error_log_summary():
    try:
        if request.path.startswith("/admin"):
            return {"admin_error_log_summary": get_admin_error_log_summary()}
    except Exception:
        pass
    return {"admin_error_log_summary": {
        "recent_count": 0,
        "recent_500_count": 0,
        "recent_404_count": 0,
        "latest_path": "",
        "latest_created_at": "",
    }}


@app.errorhandler(404)
def custom_404_page(error):
    try:
        log_error_event(404, error)
        return render_template("error_404.html"), 404
    except Exception:
        return "Page not found.", 404


@app.errorhandler(500)
def custom_500_page(error):
    try:
        log_error_event(500, error)
        return render_template("error_500.html"), 500
    except Exception:
        return "The Ledger hit an internal error. Please try again shortly.", 500


@app.route("/admin/error-logs")
def admin_error_logs():
    try:
        if not current_user_is_admin():
            return redirect(url_for("admin_login", next=request.path))
    except Exception:
        return redirect(url_for("admin_login", next=request.path))

    ensure_error_events_table()

    try:
        errors = fetch_all("""
            SELECT
                id,
                status_code,
                path,
                method,
                referrer,
                user_agent,
                remote_addr,
                user_id,
                error_type,
                error_message,
                traceback_text,
                created_at
            FROM error_events
            ORDER BY created_at DESC
            LIMIT 100
        """)
    except Exception as exc:
        errors = []
        print(f"Could not fetch error logs: {exc}")

    return render_template("admin_error_logs.html", errors=errors)


# --- Remove accidental fetch_one context processor registration ---
# Safety cleanup in case fetch_one was accidentally registered as a context processor.
try:
    for _processor_key, _processors in app.template_context_processors.items():
        app.template_context_processors[_processor_key] = [
            _processor for _processor in _processors
            if getattr(_processor, "__name__", "") != "fetch_one"
        ]
except Exception as exc:
    print(f"fetch_one context processor cleanup skipped: {exc}")


# --- Live stabilization batch: safe helpers, nav context, public routes ---

# Keep fetch_one globally available. Also make it harmless if it was accidentally
# registered as a Flask context processor and called with no arguments.
def fetch_one(query=None, params=None):
    if not query:
        return {}
    try:
        rows = fetch_all(query, params or {})
        return rows[0] if rows else None
    except Exception as exc:
        print(f"fetch_one fallback failed: {exc}")
        return None


# Remove unsafe/bad context processors that were causing every template render to crash or hit DB.
try:
    _bad_context_processor_names = {"fetch_one", "inject_nav_account_context"}
    for _processor_key, _processors in app.template_context_processors.items():
        app.template_context_processors[_processor_key] = [
            _processor for _processor in _processors
            if getattr(_processor, "__name__", "") not in _bad_context_processor_names
        ]
    print("Cleaned unsafe nav/fetch_one context processors.")
except Exception as exc:
    print(f"Context processor cleanup skipped: {exc}")


@app.context_processor
def ledger_live_safe_nav_context():
    # No database call here. This runs on every page.
    try:
        logged_in = bool(session.get("user_id") or session.get("account_user_id"))
    except Exception:
        logged_in = False

    def phase13_account_nav_url():
        return "/account" if logged_in else "/account/login"

    def phase13_account_nav_label():
        return "Account" if logged_in else "Log In"

    return {
        "phase13_account_nav_url": phase13_account_nav_url,
        "phase13_account_nav_label": phase13_account_nav_label,
        "claimed_profile": None,
        "nav_claimed_profile": None,
    }


def ledger_log_route_error(status_code, error):
    try:
        logger = globals().get("log_error_event")
        if callable(logger):
            logger(status_code, error)
    except Exception:
        pass


def ledger_simple_public_page(title, message, status_code=200):
    import html as html_module

    title_safe = html_module.escape(title or "The LiteFeet Ledger")
    message_safe = html_module.escape(message or "")

    return f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title_safe} | The LiteFeet Ledger</title>
    <style>
        body {{
            margin: 0;
            background: #030303;
            color: #f4f1e8;
            font-family: Arial, sans-serif;
        }}
        .wrap {{
            max-width: 980px;
            margin: 0 auto;
            padding: 36px 22px;
        }}
        .brand {{
            color: #d8b84c;
            letter-spacing: .18em;
            text-transform: uppercase;
            font-weight: 700;
            font-size: 12px;
        }}
        h1 {{
            font-size: clamp(36px, 7vw, 72px);
            line-height: .95;
            margin: 18px 0;
        }}
        p {{
            color: #d7d1c4;
            font-size: 18px;
            line-height: 1.5;
        }}
        a {{
            color: #f0d56b;
            text-decoration: none;
            font-weight: 700;
        }}
        .actions {{
            display: flex;
            gap: 12px;
            flex-wrap: wrap;
            margin-top: 24px;
        }}
        .button {{
            border: 1px solid rgba(240, 213, 107, .45);
            border-radius: 999px;
            padding: 12px 16px;
        }}
    </style>
</head>
<body>
    <main class="wrap">
        <div class="brand">The LiteFeet Ledger</div>
        <h1>{title_safe}</h1>
        <p>{message_safe}</p>
        <div class="actions">
            <a class="button" href="/">Home</a>
            <a class="button" href="/submit/start">Submit Info</a>
            <a class="button" href="/account/login">Log In</a>
        </div>
    </main>
</body>
</html>""", status_code


def ledger_try_render(template_name, status_code=200, **context):
    try:
        return render_template(template_name, **context), status_code
    except Exception as exc:
        print(f"{template_name} render failed: {exc}")
        ledger_log_route_error(500, exc)
        title = context.get("page_title") or "Page temporarily unavailable"
        return ledger_simple_public_page(
            title,
            "This section is being stabilized. Try again shortly.",
            200,
        )


def ledger_fetch_records_with_helper(helper_name):
    try:
        helper = globals().get(helper_name)
        if callable(helper):
            records = helper()
            return records or []
    except Exception as exc:
        print(f"{helper_name} failed: {exc}")
        ledger_log_route_error(500, exc)
    return []


def ask_archive_live_safe():
    return ledger_try_render(
        "ask_archive.html",
        page_title="Ask the Ledger",
        conversations=[],
        ask_conversations=[],
        sources=[],
        source_cards=[],
        selected_filter=request.args.get("filter", "all"),
        query=request.args.get("q", ""),
        answer=None,
        error=None,
    )


def battles_live_safe():
    records = ledger_fetch_records_with_helper("phase7_fetch_battle_records")
    return ledger_try_render(
        "battles.html",
        page_title="Battles",
        battle_records=records,
        battles=records,
        records=records,
        selected_status=request.args.get("status", ""),
        selected_query=request.args.get("q", ""),
        error=None,
    )


def awards_live_safe():
    records = ledger_fetch_records_with_helper("phase8_fetch_award_records")
    return ledger_try_render(
        "awards.html",
        page_title="Awards",
        award_records=records,
        awards=records,
        records=records,
        selected_status=request.args.get("status", ""),
        selected_query=request.args.get("q", ""),
        error=None,
    )


def calendar_live_safe():
    # First priority: do not 500. We can restore the richer calendar data after the site is stable.
    records = []
    for helper_name in [
        "phase6_fetch_calendar_items",
        "phase6_fetch_event_records",
        "fetch_calendar_items",
        "fetch_event_records",
    ]:
        records = ledger_fetch_records_with_helper(helper_name)
        if records:
            break

    return ledger_try_render(
        "events.html",
        page_title="Calendar",
        events=records,
        event_records=records,
        calendar_items=records,
        homepage_calendar_items=records,
        selected_status=request.args.get("status", ""),
        selected_type=request.args.get("type", ""),
        selected_query=request.args.get("q", ""),
        error=None,
    )


def ledger_override_public_rules(paths, view_function):
    try:
        for rule in list(app.url_map.iter_rules()):
            if str(rule.rule) in paths:
                app.view_functions[rule.endpoint] = view_function
                print(f"Overrode {rule.rule} endpoint {rule.endpoint} with {view_function.__name__}")
    except Exception as exc:
        print(f"Route override failed for {paths}: {exc}")


ledger_override_public_rules({"/ask"}, ask_archive_live_safe)
ledger_override_public_rules({"/battles"}, battles_live_safe)
ledger_override_public_rules({"/awards"}, awards_live_safe)
ledger_override_public_rules({"/calendar", "/events"}, calendar_live_safe)


# --- EMERGENCY FAST MODE HOTFIX ---
# Temporary production stabilization:
# - no DB-dependent nav context
# - no DB-dependent site_settings checks
# - standalone fast pages for unstable public routes
# - standalone 500/404 behavior

_LEDGER_FAST_SETTINGS = {
    "maintenance_mode": "off",
    "maintenance_message": "",
    "allow_public_submissions": "on",
}


def get_site_setting(key, default=None):
    return _LEDGER_FAST_SETTINGS.get(key, default)


def set_site_setting(key, value):
    _LEDGER_FAST_SETTINGS[key] = value
    return True


def fetch_one(query=None, params=None):
    if not query:
        return {}
    try:
        rows = fetch_all(query, params or {})
        return rows[0] if rows else None
    except Exception as exc:
        print(f"fetch_one emergency fallback failed: {exc}")
        return None


try:
    _remove_context_processors = {
        "fetch_one",
        "inject_nav_account_context",
        "inject_admin_error_log_summary",
    }

    for _processor_key, _processors in app.template_context_processors.items():
        app.template_context_processors[_processor_key] = [
            _processor for _processor in _processors
            if getattr(_processor, "__name__", "") not in _remove_context_processors
        ]

    print("Emergency fast mode removed unsafe context processors.")
except Exception as exc:
    print(f"Emergency context processor cleanup skipped: {exc}")


@app.context_processor
def emergency_fast_nav_context():
    try:
        logged_in = bool(session.get("user_id") or session.get("account_user_id"))
    except Exception:
        logged_in = False

    def phase13_account_nav_url():
        return "/account" if logged_in else "/account/login"

    def phase13_account_nav_label():
        return "Account" if logged_in else "Log In"

    return {
        "phase13_account_nav_url": phase13_account_nav_url,
        "phase13_account_nav_label": phase13_account_nav_label,
        "claimed_profile": None,
        "nav_claimed_profile": None,
        "admin_error_log_summary": {
            "recent_count": 0,
            "recent_500_count": 0,
            "recent_404_count": 0,
            "latest_path": "",
            "latest_created_at": "",
        },
    }


def emergency_fast_html(title, message, status_code=200):
    import html as html_module

    title_safe = html_module.escape(title or "The LiteFeet Ledger")
    message_safe = html_module.escape(message or "")

    html = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%%TITLE%% | The LiteFeet Ledger</title>
<style>
body{margin:0;background:#030303;color:#f4f1e8;font-family:Arial,sans-serif;}
.wrap{max-width:1100px;margin:0 auto;padding:28px 22px 70px;}
.nav{display:flex;gap:18px;flex-wrap:wrap;align-items:center;border-bottom:1px solid rgba(216,184,76,.25);padding-bottom:18px;margin-bottom:42px;}
.brand{color:#d8b84c;font-weight:800;letter-spacing:.08em;margin-right:12px;}
.nav a{color:#e7e0d0;text-decoration:none;font-weight:700;}
.nav a:hover{color:#f0d56b;}
.eyebrow{color:#d8b84c;text-transform:uppercase;letter-spacing:.18em;font-size:12px;font-weight:800;}
h1{font-size:clamp(42px,8vw,82px);line-height:.94;margin:16px 0 18px;}
p{color:#d7d1c4;font-size:18px;line-height:1.55;max-width:760px;}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px;margin-top:28px;}
.card{border:1px solid rgba(216,184,76,.18);border-radius:18px;padding:18px;background:rgba(255,255,255,.025);}
.card h2{margin:0 0 8px;font-size:20px;}
.card a{color:#f0d56b;text-decoration:none;font-weight:800;}
.actions{display:flex;gap:12px;flex-wrap:wrap;margin-top:26px;}
.button{border:1px solid rgba(240,213,107,.45);border-radius:999px;padding:12px 16px;color:#f0d56b;text-decoration:none;font-weight:800;}
small{color:#9f978a;}
</style>
</head>
<body>
<main class="wrap">
<nav class="nav">
<span class="brand">LiteFeet Ledger</span>
<a href="/">Home</a>
<a href="/ask">Ask</a>
<a href="/calendar">Calendar</a>
<a href="/people/dancers">People & Teams</a>
<a href="/litefeet-music">LiteFeet Music</a>
<a href="/battles">Battles</a>
<a href="/awards">Awards</a>
<a href="/about">About</a>
<a href="/account/login">Log In</a>
</nav>

<p class="eyebrow">The LiteFeet Ledger</p>
<h1>%%TITLE%%</h1>
<p>%%MESSAGE%%</p>

<div class="grid">
<div class="card"><h2>People & Teams</h2><a href="/people/dancers">Open section</a></div>
<div class="card"><h2>LiteFeet Music</h2><a href="/litefeet-music">Open section</a></div>
<div class="card"><h2>Calendar</h2><a href="/calendar">Open section</a></div>
<div class="card"><h2>Submit Info</h2><a href="/submit/start">Add to the Ledger</a></div>
</div>

<div class="actions">
<a class="button" href="/">Back Home</a>
<a class="button" href="/submit/start">Submit Info</a>
</div>

<p><small>Fast mode is active while this section is being stabilized.</small></p>
</main>
</body>
</html>"""

    html = html.replace("%%TITLE%%", title_safe).replace("%%MESSAGE%%", message_safe)
    return html, status_code


def emergency_home():
    return emergency_fast_html(
        "The Ledger is being stabilized.",
        "The main sections are being brought back online one at a time so the site stays fast and usable."
    )


def emergency_ask():
    return emergency_fast_html(
        "Ask the Ledger is temporarily paused.",
        "Ask is being stabilized so it does not hang during searches. Use Submit Info if you need to add or correct something right now."
    )


def emergency_calendar():
    return emergency_fast_html(
        "Calendar is being stabilized.",
        "The event archive is still here, but this page is in fast mode while the live calendar route is fixed."
    )


def emergency_battles():
    return emergency_fast_html(
        "Battles are being stabilized.",
        "This section is being brought back online without redirecting visitors away from the page."
    )


def emergency_awards():
    return emergency_fast_html(
        "Awards are being stabilized.",
        "This section is being brought back online without redirecting visitors away from the page."
    )


def emergency_override_routes(paths, view_function):
    try:
        for rule in list(app.url_map.iter_rules()):
            if str(rule.rule) in paths:
                app.view_functions[rule.endpoint] = view_function
                print(f"Emergency fast mode overrode {rule.rule} -> {view_function.__name__}")
    except Exception as exc:
        print(f"Emergency route override failed for {paths}: {exc}")


emergency_override_routes({"/"}, emergency_home)
emergency_override_routes({"/ask"}, emergency_ask)
emergency_override_routes({"/calendar", "/events"}, emergency_calendar)
emergency_override_routes({"/battles"}, emergency_battles)
emergency_override_routes({"/awards"}, emergency_awards)


@app.errorhandler(500)
def emergency_500(error):
    try:
        print(f"500 error: {error}")
    except Exception:
        pass
    return emergency_fast_html(
        "The Ledger hit a problem.",
        "Something broke while loading this page. The issue is visible in Render logs and will be reviewed.",
        500,
    )


@app.errorhandler(404)
def emergency_404(error):
    return emergency_fast_html(
        "This page is not in the Ledger yet.",
        "The link may have moved, the page may still be under rebuild, or the record may not exist yet.",
        404,
    )


# --- Restore People and Music fast table pages ---
# Restores useful records while keeping pages fast and template-light.

def ledger_row_value(row, *keys, default=""):
    for key in keys:
        try:
            value = row.get(key)
        except Exception:
            try:
                value = row[key]
            except Exception:
                value = None
        if value not in (None, ""):
            return value
    return default


def ledger_escape(value):
    import html
    return html.escape(str(value or ""))


def ledger_table_exists_fast(table_name):
    try:
        if engine.dialect.name == "postgresql":
            row = fetch_one(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                LIMIT 1
                """,
                {"table_name": table_name},
            )
            return bool(row)
        row = fetch_one(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name = :table_name
            LIMIT 1
            """,
            {"table_name": table_name},
        )
        return bool(row)
    except Exception as exc:
        print(f"table exists check failed for {table_name}: {exc}")
        return False


def ledger_table_columns_fast(table_name):
    try:
        if engine.dialect.name == "postgresql":
            rows = fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                ORDER BY ordinal_position
                """,
                {"table_name": table_name},
            )
            return [ledger_row_value(row, "column_name") for row in rows]
        rows = fetch_all(f"PRAGMA table_info({table_name})", {})
        return [ledger_row_value(row, "name") for row in rows]
    except Exception as exc:
        print(f"column check failed for {table_name}: {exc}")
        return []


def ledger_fetch_table_fast(table_name, limit=500):
    try:
        if not ledger_table_exists_fast(table_name):
            return []

        columns = ledger_table_columns_fast(table_name)
        order_candidates = [
            "updated_at",
            "created_at",
            "release_date",
            "event_date",
            "date",
            "id",
        ]
        order_col = next((column for column in order_candidates if column in columns), None)

        order_sql = f" ORDER BY {order_col} DESC" if order_col else ""
        query = f"SELECT * FROM {table_name}{order_sql} LIMIT :limit"
        return fetch_all(query, {"limit": limit}) or []
    except Exception as exc:
        print(f"fetch table failed for {table_name}: {exc}")
        return []


def ledger_fast_shell(title, subtitle, body_html):
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{ledger_escape(title)} | The LiteFeet Ledger</title>
<style>
body{{margin:0;background:#030303;color:#f4f1e8;font-family:Arial,sans-serif;}}
.wrap{{max-width:1180px;margin:0 auto;padding:28px 22px 70px;}}
.nav{{display:flex;gap:18px;flex-wrap:wrap;align-items:center;border-bottom:1px solid rgba(216,184,76,.25);padding-bottom:18px;margin-bottom:34px;}}
.brand{{color:#d8b84c;font-weight:800;letter-spacing:.08em;margin-right:12px;}}
.nav a{{color:#e7e0d0;text-decoration:none;font-weight:700;}}
.nav a:hover{{color:#f0d56b;}}
.eyebrow{{color:#d8b84c;text-transform:uppercase;letter-spacing:.18em;font-size:12px;font-weight:800;}}
h1{{font-size:clamp(38px,7vw,76px);line-height:.94;margin:14px 0 12px;}}
p{{color:#d7d1c4;font-size:17px;line-height:1.5;}}
.table-wrap{{overflow-x:auto;border:1px solid rgba(216,184,76,.18);border-radius:18px;margin-top:26px;}}
table{{width:100%;border-collapse:collapse;min-width:820px;}}
th,td{{padding:13px 14px;border-bottom:1px solid rgba(255,255,255,.08);text-align:left;vertical-align:top;}}
th{{color:#d8b84c;text-transform:uppercase;letter-spacing:.08em;font-size:12px;background:rgba(216,184,76,.06);}}
td{{color:#eee7d9;font-size:15px;}}
small{{color:#a9a194;}}
.badge{{display:inline-block;border:1px solid rgba(216,184,76,.35);border-radius:999px;padding:4px 8px;color:#f0d56b;font-size:12px;}}
.empty{{border:1px solid rgba(216,184,76,.18);border-radius:18px;padding:20px;margin-top:24px;background:rgba(255,255,255,.025);}}
.actions{{display:flex;gap:12px;flex-wrap:wrap;margin-top:22px;}}
.button{{border:1px solid rgba(240,213,107,.45);border-radius:999px;padding:10px 14px;color:#f0d56b;text-decoration:none;font-weight:800;}}
</style>
</head>
<body>
<main class="wrap">
<nav class="nav">
<span class="brand">LiteFeet Ledger</span>
<a href="/">Home</a>
<a href="/ask">Ask</a>
<a href="/calendar">Calendar</a>
<a href="/people/dancers">People & Teams</a>
<a href="/litefeet-music">LiteFeet Music</a>
<a href="/battles">Battles</a>
<a href="/awards">Awards</a>
<a href="/about">About</a>
<a href="/account/login">Log In</a>
</nav>

<p class="eyebrow">The LiteFeet Ledger</p>
<h1>{ledger_escape(title)}</h1>
<p>{ledger_escape(subtitle)}</p>

{body_html}

<div class="actions">
<a class="button" href="/submit/start">Add to the Ledger</a>
<a class="button" href="/">Back Home</a>
</div>
</main>
</body>
</html>"""


def people_dancers_fast_table():
    records = ledger_fetch_table_fast("dancer_profiles", 800)

    rows_html = ""
    for record in records:
        name = ledger_row_value(record, "dance_name", "name", "display_name", "real_name", default="Unnamed")
        team = ledger_row_value(record, "team_affiliation", "team", "crew", "affiliation", default="")
        borough = ledger_row_value(record, "borough_scene", "borough", "scene", "location", default="")
        role = ledger_row_value(record, "role", "primary_role", "profile_type", default="Dancer")
        status = ledger_row_value(record, "status", "account_status", "profile_status", default="")
        slug = ledger_row_value(record, "slug", "profile_slug", default="")
        record_id = ledger_row_value(record, "id", default="")

        if slug:
            link = f"/people/dancers/{ledger_escape(slug)}"
        elif record_id:
            link = f"/dancers/{ledger_escape(record_id)}"
        else:
            link = ""

        name_html = f'<a href="{link}" style="color:#f0d56b;text-decoration:none;font-weight:800;">{ledger_escape(name)}</a>' if link else ledger_escape(name)

        rows_html += f"""
<tr>
<td>{name_html}</td>
<td>{ledger_escape(team)}</td>
<td>{ledger_escape(borough)}</td>
<td>{ledger_escape(role)}</td>
<td><span class="badge">{ledger_escape(status or "Listed")}</span></td>
</tr>
"""

    if rows_html:
        body = f"""
<div class="table-wrap">
<table>
<thead>
<tr>
<th>Name</th>
<th>Team / Affiliation</th>
<th>Borough / Scene</th>
<th>Role</th>
<th>Status</th>
</tr>
</thead>
<tbody>
{rows_html}
</tbody>
</table>
</div>
<p><small>{len(records)} people records loaded.</small></p>
"""
    else:
        body = """
<div class="empty">
<h2>No people records loaded yet.</h2>
<p>The table is working, but no dancer profile records were returned from the live database.</p>
</div>
"""

    return ledger_fast_shell(
        "People & Teams",
        "List view is active. Grid view is paused while the public pages are stabilized.",
        body,
    )


def litefeet_music_fast_table():
    records = ledger_fetch_table_fast("music_projects", 800)

    # If the newer table is empty, try older/general media storage as fallback.
    fallback_note = ""
    if not records and ledger_table_exists_fast("media_items"):
        media = ledger_fetch_table_fast("media_items", 800)
        records = [
            row for row in media
            if str(ledger_row_value(row, "category", "type", "media_type", default="")).lower() in {
                "music", "song", "track", "release", "litefeet music"
            }
        ]
        if records:
            fallback_note = "Loaded from media_items fallback."

    rows_html = ""
    for record in records:
        title = ledger_row_value(record, "title", "name", "project_title", "track_title", default="Untitled")
        artist = ledger_row_value(record, "artist", "artists", "artist_name", "primary_artist", default="")
        producer = ledger_row_value(record, "producer", "producer_name", "producers", default="")
        release_date = ledger_row_value(record, "release_date", "date", "created_at", default="")
        platform = ledger_row_value(record, "platform", "source_platform", "streaming_platform", default="")
        status = ledger_row_value(record, "status", "verification_status", default="")
        url = ledger_row_value(record, "url", "source_url", "link", "platform_url", default="")

        title_html = f'<a href="{ledger_escape(url)}" target="_blank" rel="noopener" style="color:#f0d56b;text-decoration:none;font-weight:800;">{ledger_escape(title)}</a>' if url else ledger_escape(title)

        rows_html += f"""
<tr>
<td>{title_html}</td>
<td>{ledger_escape(artist)}</td>
<td>{ledger_escape(producer)}</td>
<td>{ledger_escape(release_date)}</td>
<td>{ledger_escape(platform)}</td>
<td><span class="badge">{ledger_escape(status or "Listed")}</span></td>
</tr>
"""

    if rows_html:
        body = f"""
<div class="table-wrap">
<table>
<thead>
<tr>
<th>Title</th>
<th>Artist(s)</th>
<th>Producer(s)</th>
<th>Date</th>
<th>Platform</th>
<th>Status</th>
</tr>
</thead>
<tbody>
{rows_html}
</tbody>
</table>
</div>
<p><small>{len(records)} music records loaded. {ledger_escape(fallback_note)}</small></p>
"""
    else:
        body = """
<div class="empty">
<h2>No music records loaded yet.</h2>
<p>The music page is working, but the live database did not return records from music_projects or the fallback media table.</p>
</div>
"""

    return ledger_fast_shell(
        "LiteFeet Music",
        "Release table is active. Heavy music cards are paused while the public pages are stabilized.",
        body,
    )


def ledger_override_people_music_fast(paths, view_function):
    try:
        for rule in list(app.url_map.iter_rules()):
            if str(rule.rule) in paths:
                app.view_functions[rule.endpoint] = view_function
                print(f"Restored fast table route {rule.rule} -> {view_function.__name__}")
    except Exception as exc:
        print(f"People/Music route override failed for {paths}: {exc}")


ledger_override_people_music_fast({"/people/dancers", "/dancers"}, people_dancers_fast_table)
ledger_override_people_music_fast({"/litefeet-music"}, litefeet_music_fast_table)


# --- Fix LiteFeet Music fast table source ---
# Live music records are stored in media_items with media_type='music_release'.
# This overrides the earlier fast table that skipped music_release records.

def litefeet_music_media_items_fast_table():
    try:
        records = fetch_all(
            """
            SELECT *
            FROM media_items
            WHERE media_type = 'music_release'
            ORDER BY
                CASE
                    WHEN release_date IS NULL OR release_date = '' THEN created_at
                    ELSE release_date
                END DESC,
                id DESC
            LIMIT 800
            """,
            {},
        ) or []
    except Exception as exc:
        print(f"LiteFeet Music media_items fast fetch failed: {exc}")
        records = []

    rows_html = ""

    for record in records:
        title = ledger_row_value(record, "title", "name", default="Untitled")
        artist = ledger_row_value(record, "artist_or_creator", "artist", "artists", "artist_name", default="")
        release_date = ledger_row_value(record, "release_date", "date", "created_at", default="")
        platform = ledger_row_value(record, "platform", default="")
        status = ledger_row_value(record, "status", "review_status", default="")
        play_count = ledger_row_value(record, "play_count", default="0")
        url = ledger_row_value(record, "url", "source_url", "link", default="")
        item_id = ledger_row_value(record, "id", default="")

        if item_id:
            title_link = f"/litefeet-music/release/{ledger_escape(item_id)}"
            title_html = f'<a href="{title_link}" style="color:#f0d56b;text-decoration:none;font-weight:800;">{ledger_escape(title)}</a>'
        elif url:
            title_html = f'<a href="{ledger_escape(url)}" target="_blank" rel="noopener" style="color:#f0d56b;text-decoration:none;font-weight:800;">{ledger_escape(title)}</a>'
        else:
            title_html = ledger_escape(title)

        source_html = ""
        if url:
            source_html = f'<a href="{ledger_escape(url)}" target="_blank" rel="noopener" style="color:#f0d56b;">Source</a>'

        rows_html += f"""
<tr>
<td>{title_html}</td>
<td>{ledger_escape(artist)}</td>
<td>{ledger_escape(release_date)}</td>
<td>{ledger_escape(platform)}</td>
<td>{ledger_escape(play_count)}</td>
<td><span class="badge">{ledger_escape(status or "Published")}</span></td>
<td>{source_html}</td>
</tr>
"""

    if rows_html:
        body = f"""
<div class="table-wrap">
<table>
<thead>
<tr>
<th>Title</th>
<th>Artist / Creator</th>
<th>Date</th>
<th>Platform</th>
<th>Ledger Plays</th>
<th>Status</th>
<th>Link</th>
</tr>
</thead>
<tbody>
{rows_html}
</tbody>
</table>
</div>
<p><small>{len(records)} LiteFeet Music records loaded from media_items.</small></p>
"""
    else:
        body = """
<div class="empty">
<h2>No music records loaded yet.</h2>
<p>The live database returned zero records from media_items where media_type is music_release.</p>
</div>
"""

    return ledger_fast_shell(
        "LiteFeet Music",
        "Release table is active. Music records are loading from the live release archive.",
        body,
    )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music":
            app.view_functions[rule.endpoint] = litefeet_music_media_items_fast_table
            print(f"Fixed /litefeet-music endpoint {rule.endpoint} to use media_items music_release records.")
except Exception as exc:
    print(f"Could not override LiteFeet Music fast table source: {exc}")


# --- Restore normal LiteFeet Music page with fallback ---
# Bring /litefeet-music back to the real template/page.
# If the full page errors in production, fall back to the fast table instead of showing a 500.

try:
    _original_litefeet_music_view = litefeet_music
except Exception:
    _original_litefeet_music_view = None


def litefeet_music_normal_with_fallback():
    if callable(_original_litefeet_music_view):
        try:
            return _original_litefeet_music_view()
        except Exception as exc:
            print(f"Normal LiteFeet Music page failed; using fast fallback: {exc}")

    fallback = globals().get("litefeet_music_media_items_fast_table") or globals().get("litefeet_music_fast_table")
    if callable(fallback):
        return fallback()

    return emergency_fast_html(
        "LiteFeet Music",
        "The music page is temporarily unavailable while the release archive is being restored.",
        200,
    )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music":
            app.view_functions[rule.endpoint] = litefeet_music_normal_with_fallback
            print(f"Restored normal /litefeet-music endpoint with fallback: {rule.endpoint}")
except Exception as exc:
    print(f"Could not restore normal LiteFeet Music route: {exc}")


# --- Fix normal LiteFeet Music records source ---
# The normal template is fine, but the route was sending empty release lists.
# Force the normal page to use live media_items music_release records.

def litefeet_music_normal_records_fixed():
    selected_platform = request.args.get("platform", "").strip()
    selected_type = request.args.get("type", "").strip()
    search_query = request.args.get("q", "").strip().lower()

    try:
        records = fetch_all(
            """
            SELECT *
            FROM media_items
            WHERE media_type = 'music_release'
            ORDER BY
                CASE
                    WHEN release_date IS NULL OR release_date = '' THEN created_at
                    ELSE release_date
                END DESC,
                id DESC
            LIMIT 800
            """,
            {},
        ) or []
    except Exception as exc:
        print(f"Normal LiteFeet Music fixed fetch failed: {exc}")
        records = []

    releases = []
    for item in records:
        row = dict(item)

        title = str(row.get("title") or "").lower()
        artist = str(row.get("artist_or_creator") or row.get("artist_name") or "").lower()
        producer = str(row.get("producer_name") or "").lower()
        platform = str(row.get("platform") or "").strip()

        if selected_platform and selected_platform != "all" and platform.lower() != selected_platform.lower():
            continue

        if search_query and search_query not in title and search_query not in artist and search_query not in producer:
            continue

        # Normalize fields the template/helpers may expect.
        row.setdefault("feedback_counts", {})
        row.setdefault("rating_average", None)
        row.setdefault("reaction_counts", {})
        row.setdefault("project_title", "")
        row.setdefault("project_id", None)
        row.setdefault("release_stage", row.get("release_stage") or "released")
        row.setdefault("play_count", row.get("play_count") or 0)

        releases.append(row)

    release_radar = releases[:12]
    music_projects = []

    platform_options = []
    seen_platforms = set()
    for item in records:
        platform = (dict(item).get("platform") or "").strip()
        if platform and platform.lower() not in seen_platforms:
            platform_options.append(platform)
            seen_platforms.add(platform.lower())

    try:
        return render_template(
            "litefeet_music.html",
            releases=releases,
            music_releases=releases,
            music_records=releases,
            release_radar=release_radar,
            music_projects=music_projects,
            platform_options=platform_options,
            selected_platform=selected_platform or "all",
            selected_type=selected_type or "all",
            selected_music_type=selected_type or "all",
            search_query=request.args.get("q", ""),
            query=request.args.get("q", ""),
            period=request.args.get("period", "all"),
            selected_period=request.args.get("period", "all"),
            feedback_counts={},
            reaction_counts={},
        )
    except Exception as exc:
        print(f"Normal LiteFeet Music template failed after fixed records fetch: {exc}")

        fallback = globals().get("litefeet_music_media_items_fast_table") or globals().get("litefeet_music_fast_table")
        if callable(fallback):
            return fallback()

        return emergency_fast_html(
            "LiteFeet Music",
            "The music records were found, but the normal page template needs another fix.",
            200,
        )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music":
            app.view_functions[rule.endpoint] = litefeet_music_normal_records_fixed
            print(f"Fixed normal /litefeet-music records endpoint: {rule.endpoint}")
except Exception as exc:
    print(f"Could not fix normal LiteFeet Music records route: {exc}")


# --- Dedicated LiteFeet Music submit flow ---
def ledger_table_columns_for_insert(table_name):
    try:
        if engine.dialect.name == "postgresql":
            rows = fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = :table_name
                ORDER BY ordinal_position
                """,
                {"table_name": table_name},
            )
            return [row.get("column_name") for row in rows]
        rows = fetch_all(f"PRAGMA table_info({table_name})", {})
        return [row.get("name") for row in rows]
    except Exception as exc:
        print(f"Could not inspect {table_name} columns: {exc}")
        return []


def ledger_insert_dynamic(table_name, values):
    columns = ledger_table_columns_for_insert(table_name)
    allowed = {column for column in columns if column and column != "id"}

    payload = {
        key: value
        for key, value in values.items()
        if key in allowed
    }

    if not payload:
        raise RuntimeError(f"No insertable columns found for {table_name}")

    column_sql = ", ".join(payload.keys())
    value_sql = ", ".join([f":{key}" for key in payload.keys()])

    execute_query(
        f"INSERT INTO {table_name} ({column_sql}) VALUES ({value_sql})",
        payload,
    )


@app.route("/litefeet-music/submit", methods=["GET", "POST"])
def submit_litefeet_music_dedicated():
    error = None

    try:
        ensure_media_items_table()
    except Exception as exc:
        print(f"Music submit table check skipped: {exc}")

    try:
        ensure_media_release_key_column()
    except Exception as exc:
        print(f"Music submit release key check skipped: {exc}")

    try:
        ensure_music_release_status_columns()
    except Exception as exc:
        print(f"Music submit status column check skipped: {exc}")

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        artist_or_creator = request.form.get("artist_or_creator", "").strip()
        platform = request.form.get("platform", "").strip()
        url = request.form.get("url", "").strip()
        release_date = request.form.get("release_date", "").strip()
        description = request.form.get("description", "").strip()
        release_stage = request.form.get("release_stage", "released").strip() or "released"
        producer_name = request.form.get("producer_name", "").strip()
        submitter_name = request.form.get("submitter_name", "").strip()
        submitter_contact = request.form.get("submitter_contact", "").strip()

        if not title:
            error = "Add the music title."
        elif not artist_or_creator:
            error = "Add the artist, producer, or creator name."
        else:
            try:
                canonical_release_key = ""
                try:
                    canonical_release_key = music_release_key(title, artist_or_creator)
                except Exception:
                    canonical_release_key = f"{artist_or_creator.lower()}::{title.lower()}"

                existing = []
                try:
                    existing = fetch_all(
                        """
                        SELECT id
                        FROM media_items
                        WHERE media_type = 'music_release'
                          AND canonical_release_key = :canonical_release_key
                        LIMIT 1
                        """,
                        {"canonical_release_key": canonical_release_key},
                    )
                except Exception:
                    existing = []

                if existing:
                    return redirect("/litefeet-music?duplicate=1")

                details = description
                if submitter_name or submitter_contact:
                    details = details + f"\n\nSubmitted by: {submitter_name or 'Not provided'}"
                    details = details + f"\nContact: {submitter_contact or 'Not provided'}"

                values = {
                    "media_type": "music_release",
                    "title": title,
                    "artist_or_creator": artist_or_creator,
                    "artist_name": artist_or_creator,
                    "producer_name": producer_name,
                    "url": url,
                    "platform": platform,
                    "release_date": release_date,
                    "event_name": "",
                    "description": details.strip(),
                    "status": "Published",
                    "review_status": "Published",
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                    "canonical_release_key": canonical_release_key,
                    "release_stage": release_stage,
                    "play_count": 0,
                    "last_played_at": "",
                    "playable_url": "",
                }

                ledger_insert_dynamic("media_items", values)

                return redirect("/litefeet-music?submitted=1&period=all")
            except Exception as exc:
                print(f"Dedicated music submit failed: {exc}")
                error = "The music submission could not be saved. Try again shortly."

    return render_template("submit_music.html", error=error)


def submit_music_release_legacy_redirect():
    if request.method == "POST":
        return submit_litefeet_music_dedicated()
    return redirect("/litefeet-music/submit")


try:
    if "submit_music_release" in app.view_functions:
        app.view_functions["submit_music_release"] = submit_music_release_legacy_redirect
        print("Redirected legacy Add Release route to Submit Music.")
except Exception as exc:
    print(f"Legacy release redirect setup skipped: {exc}")


# --- Unified admin/account login bypass ---
# /account/login accepts either:
# - admin username/password from env
# - regular user email/password from archive_users
try:
    _ledger_previous_account_login_view = app.view_functions.get("account_login")
except Exception:
    _ledger_previous_account_login_view = None


def ledger_mark_admin_logged_in(username):
    session["admin_logged_in"] = True
    session["is_admin"] = True
    session["admin"] = True
    session["admin_username"] = username
    session.permanent = True


def account_login_unified_admin_bypass():
    if request.method == "POST":
        identifier = (
            request.form.get("email")
            or request.form.get("username")
            or request.form.get("login")
            or ""
        ).strip()
        password = (request.form.get("password") or "").strip()

        # Admin bypass comes first, so Admin does not need to be an email address.
        try:
            if identifier and password and check_admin_login(identifier, password):
                ledger_mark_admin_logged_in(identifier)

                next_url = request.args.get("next") or "/admin"
                if not next_url.startswith("/") or next_url.startswith("//"):
                    next_url = "/admin"

                return redirect(next_url)
        except Exception as exc:
            print(f"Unified admin login check failed: {exc}")

    # Fall back to normal account/contributor login.
    if callable(_ledger_previous_account_login_view):
        return _ledger_previous_account_login_view()

    return render_template("account_login.html", error=None)


try:
    app.view_functions["account_login"] = account_login_unified_admin_bypass
    print("Patched /account/login for unified admin/account login.")
except Exception as exc:
    print(f"Could not patch account_login: {exc}")


# Keep /admin/login from becoming a separate login experience.
def admin_login_unified_redirect():
    next_url = request.args.get("next") or "/admin"
    return redirect(url_for("account_login", next=next_url))


try:
    if "admin_login" in app.view_functions:
        app.view_functions["admin_login"] = admin_login_unified_redirect
        print("Redirected /admin/login to unified account login.")
except Exception as exc:
    print(f"Could not redirect admin_login: {exc}")


# --- FINAL LiteFeet Music normal records override ---
# Force normal /litefeet-music to use live records from media_items where media_type='music_release'.
def litefeet_music_final_live_records():
    selected_platform = (request.args.get("platform") or "all").strip()
    selected_type = (request.args.get("type") or "all").strip()
    selected_period = (request.args.get("period") or "all").strip()
    search_query = (request.args.get("q") or "").strip().lower()

    try:
        records = fetch_all(
            """
            SELECT *
            FROM media_items
            WHERE media_type = 'music_release'
            ORDER BY
                CASE
                    WHEN release_date IS NULL OR release_date = '' THEN created_at
                    ELSE release_date
                END DESC,
                id DESC
            LIMIT 800
            """,
            {},
        ) or []
    except Exception as exc:
        print(f"Final LiteFeet Music fetch failed: {exc}")
        records = []

    releases = []
    for row in records:
        item = dict(row)

        title = str(item.get("title") or "").lower()
        artist = str(item.get("artist_or_creator") or item.get("artist_name") or "").lower()
        producer = str(item.get("producer_name") or "").lower()
        platform = str(item.get("platform") or "").strip()

        if selected_platform and selected_platform.lower() not in {"all", "all platforms"}:
            if platform.lower() != selected_platform.lower():
                continue

        if search_query and search_query not in title and search_query not in artist and search_query not in producer:
            continue

        item["feedback_counts"] = item.get("feedback_counts") or {}
        item["reaction_counts"] = item.get("reaction_counts") or {}
        item["rating_average"] = item.get("rating_average") or None
        item["release_stage"] = item.get("release_stage") or "released"
        item["play_count"] = item.get("play_count") or 0

        releases.append(item)

    release_radar = releases[:12]
    music_records = releases
    music_projects = []

    platform_options = []
    seen = set()
    for row in records:
        item = dict(row)
        platform = (item.get("platform") or "").strip()
        if platform and platform.lower() not in seen:
            platform_options.append(platform)
            seen.add(platform.lower())

    try:
        return render_template(
            "litefeet_music.html",
            releases=releases,
            music_releases=releases,
            music_records=music_records,
            release_radar=release_radar,
            latest_music_releases=releases,
            media_items=releases,
            music_projects=music_projects,
            platform_options=platform_options,
            selected_platform=selected_platform,
            selected_type=selected_type,
            selected_music_type=selected_type,
            selected_period=selected_period,
            period=selected_period,
            query=request.args.get("q", ""),
            search_query=request.args.get("q", ""),
            feedback_counts={},
            reaction_counts={},
        )
    except Exception as exc:
        print(f"Final LiteFeet Music template failed: {exc}")
        fallback = globals().get("litefeet_music_media_items_fast_table") or globals().get("litefeet_music_fast_table")
        if callable(fallback):
            return fallback()
        return emergency_fast_html("LiteFeet Music", "Music records were found, but the page template needs another fix.", 200)


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music":
            app.view_functions[rule.endpoint] = litefeet_music_final_live_records
            print(f"FINAL override active for /litefeet-music endpoint: {rule.endpoint}")
except Exception as exc:
    print(f"Final LiteFeet Music route override failed: {exc}")


# --- FINAL unified admin login fix ---
# Keep one login page. Admin username/password can enter through /account/login.
# Admin username match is case-insensitive so "Admin" works if env is "admin".
def ledger_check_admin_login_flexible(username, password):
    try:
        expected_username = os.environ.get("ADMIN_USERNAME", "").strip()
        expected_password = os.environ.get("ADMIN_PASSWORD", "").strip()

        username = (username or "").strip()
        password = (password or "").strip()

        if not expected_username or not expected_password:
            return False

        return username.lower() == expected_username.lower() and password == expected_password
    except Exception as exc:
        print(f"Flexible admin login check failed: {exc}")
        return False


def ledger_set_admin_session(username):
    session["admin_logged_in"] = True
    session["is_admin"] = True
    session["admin"] = True
    session["admin_username"] = username
    session.permanent = True


def account_login_final_unified():
    error = None

    if request.method == "POST":
        identifier = (
            request.form.get("email")
            or request.form.get("username")
            or request.form.get("login")
            or ""
        ).strip()
        password = (request.form.get("password") or "").strip()

        # Admin login first. Does not require an email address.
        if ledger_check_admin_login_flexible(identifier, password):
            ledger_set_admin_session(identifier)

            next_url = request.args.get("next") or "/admin"
            if not next_url.startswith("/") or next_url.startswith("//"):
                next_url = "/admin"

            return redirect(next_url)

        # If it looks like an admin username but failed, do not force email login.
        expected_username = os.environ.get("ADMIN_USERNAME", "").strip()
        if expected_username and identifier.lower() == expected_username.lower():
            error = "That admin login did not work. Check the admin password."
            return render_template("account_login.html", error=error), 200

        # Regular contributor login uses email/password from archive_users.
        email = identifier.lower()

        if not email or not password:
            error = "Add your username and password."
            return render_template("account_login.html", error=error), 200

        if "@" not in email:
            error = "That login did not work. Use your Ledger email, or the admin username."
            return render_template("account_login.html", error=error), 200

        try:
            users = fetch_all(
                """
                SELECT *
                FROM archive_users
                WHERE lower(email) = lower(:email)
                LIMIT 1
                """,
                {"email": email},
            ) or []
        except Exception as exc:
            print(f"Contributor login database check failed for {email}: {exc}")
            error = "Login is temporarily unavailable. Please try again shortly."
            return render_template("account_login.html", error=error), 200

        user = users[0] if users else None

        try:
            password_hash = user.get("password_hash") if user else ""
        except Exception:
            password_hash = ""

        try:
            password_ok = bool(user and password_hash and check_password_hash(password_hash, password))
        except Exception as exc:
            print(f"Contributor password check failed for {email}: {exc}")
            password_ok = False

        if not password_ok:
            error = "That login did not work. Check your username and password."
            return render_template("account_login.html", error=error), 200

        try:
            session["user_id"] = user.get("id")
            session["account_user_id"] = user.get("id")
            session.permanent = True
        except Exception as exc:
            print(f"Contributor session failed for {email}: {exc}")
            error = "Login could not be completed. Please try again."
            return render_template("account_login.html", error=error), 200

        next_url = request.args.get("next") or "/account"
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = "/account"

        return redirect(next_url)

    return render_template("account_login.html", error=error)


try:
    app.view_functions["account_login"] = account_login_final_unified
    print("FINAL unified account/admin login active.")
except Exception as exc:
    print(f"Could not activate final unified login: {exc}")


def admin_login_final_redirect():
    next_url = request.args.get("next") or "/admin"
    return redirect(url_for("account_login", next=next_url))


try:
    if "admin_login" in app.view_functions:
        app.view_functions["admin_login"] = admin_login_final_redirect
        print("FINAL /admin/login redirects to unified login.")
except Exception as exc:
    print(f"Could not activate final admin login redirect: {exc}")


# --- FINAL remove emergency mode and restore real routes ---
# This block intentionally runs after the temporary fast/emergency patches.
# It restores real routes and lets real errors go to the branded 404/500 pages.

def current_user_is_admin():
    try:
        if (
            session.get("admin_logged_in")
            or session.get("admin_authenticated")
            or session.get("is_admin")
            or session.get("admin")
        ):
            return True
    except Exception:
        pass

    try:
        user = current_user()
        if not user:
            return False

        role = str(user.get("role") or "").strip().lower()
        account_status = str(user.get("account_status") or "").strip().lower()

        return role in {"admin", "owner"} or account_status == "admin"
    except Exception:
        return False


def ledger_set_admin_session_final(username):
    session["admin_logged_in"] = True
    session["admin_authenticated"] = True
    session["is_admin"] = True
    session["admin"] = True
    session["admin_username"] = username
    session.permanent = True


def ledger_admin_login_matches(username, password):
    try:
        expected_username = os.environ.get("ADMIN_USERNAME", "").strip()
        expected_password = os.environ.get("ADMIN_PASSWORD", "").strip()

        username = (username or "").strip()
        password = (password or "").strip()

        if not expected_username or not expected_password:
            return False

        return username.lower() == expected_username.lower() and password == expected_password
    except Exception as exc:
        print(f"admin login match failed: {exc}")
        return False


def account_login_final_no_emergency():
    error = None

    if request.method == "POST":
        identifier = (
            request.form.get("email")
            or request.form.get("username")
            or request.form.get("login")
            or ""
        ).strip()
        password = (request.form.get("password") or "").strip()

        if ledger_admin_login_matches(identifier, password):
            ledger_set_admin_session_final(identifier)
            next_url = request.args.get("next") or "/admin"

            if not next_url.startswith("/") or next_url.startswith("//"):
                next_url = "/admin"

            return redirect(next_url)

        email = identifier.lower()

        if not email or not password:
            error = "Add your username and password."
            return render_template("account_login.html", error=error), 200

        if "@" not in email:
            error = "That login did not work. Use your Ledger email, or the admin username."
            return render_template("account_login.html", error=error), 200

        users = fetch_all(
            """
            SELECT *
            FROM archive_users
            WHERE lower(email) = lower(:email)
            LIMIT 1
            """,
            {"email": email},
        ) or []

        user = users[0] if users else None

        if not user:
            error = "That login did not work. Check your username and password."
            return render_template("account_login.html", error=error), 200

        password_hash = user.get("password_hash") or ""

        if not password_hash or not check_password_hash(password_hash, password):
            error = "That login did not work. Check your username and password."
            return render_template("account_login.html", error=error), 200

        session["user_id"] = user.get("id")
        session["account_user_id"] = user.get("id")
        session.permanent = True

        next_url = request.args.get("next") or "/account"

        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = "/account"

        return redirect(next_url)

    return render_template("account_login.html", error=error)


def admin_login_final_no_emergency_redirect():
    next_url = request.args.get("next") or "/admin"
    return redirect(url_for("account_login", next=next_url))


def litefeet_music_real_records_no_emergency():
    q = (request.args.get("q") or "").strip().lower()
    selected_platform = (request.args.get("platform") or "all").strip()
    selected_period = (request.args.get("period") or "all").strip()

    records = fetch_all(
        """
        SELECT *
        FROM media_items
        WHERE media_type = 'music_release'
        ORDER BY
            CASE
                WHEN release_date IS NULL OR release_date = '' THEN created_at
                ELSE release_date
            END DESC,
            id DESC
        LIMIT 800
        """,
        {},
    ) or []

    releases = []
    platforms = []

    for row in records:
        item = dict(row)

        title = str(item.get("title") or "").lower()
        artist = str(item.get("artist_or_creator") or item.get("artist_name") or "").lower()
        producer = str(item.get("producer_name") or "").lower()
        description = str(item.get("description") or "").lower()
        platform = (item.get("platform") or "").strip()

        if platform and platform not in platforms:
            platforms.append(platform)

        if selected_platform.lower() not in {"", "all", "all platforms"}:
            if platform.lower() != selected_platform.lower():
                continue

        if q and q not in title and q not in artist and q not in producer and q not in description:
            continue

        item["feedback_counts"] = item.get("feedback_counts") or {}
        item["reaction_counts"] = item.get("reaction_counts") or {}
        item["rating_average"] = item.get("rating_average") or None
        item["release_stage"] = item.get("release_stage") or "released"
        item["play_count"] = item.get("play_count") or 0

        releases.append(item)

    release_radar = releases[:12]

    return render_template(
        "litefeet_music.html",
        releases=releases,
        music_releases=releases,
        music_records=releases,
        latest_music_releases=releases,
        media_items=releases,
        release_radar=release_radar,
        music_projects=[],
        platform_options=platforms,
        platforms=platforms,
        selected_platform=selected_platform,
        selected_type=request.args.get("type", "all"),
        selected_music_type=request.args.get("type", "all"),
        selected_period=selected_period,
        period=selected_period,
        query=request.args.get("q", ""),
        search_query=request.args.get("q", ""),
        feedback_counts={},
        reaction_counts={},
    )


def ledger_restore_route(paths, function_names):
    for function_name in function_names:
        view_function = globals().get(function_name)
        if callable(view_function):
            for rule in list(app.url_map.iter_rules()):
                if str(rule.rule) in paths:
                    app.view_functions[rule.endpoint] = view_function
                    print(f"RESTORED {rule.rule} -> {function_name}")
            return True

    print(f"No restore function found for {paths}: tried {function_names}")
    return False


# Restore public routes away from emergency pages.
ledger_restore_route({"/"}, ["home", "index"])
ledger_restore_route({"/ask"}, ["ask_archive"])
ledger_restore_route({"/events", "/calendar"}, ["events"])
ledger_restore_route({"/battles"}, ["battles"])
ledger_restore_route({"/awards"}, ["awards"])

# Music gets a real records route, not emergency fallback.
for rule in list(app.url_map.iter_rules()):
    if str(rule.rule) == "/litefeet-music":
        app.view_functions[rule.endpoint] = litefeet_music_real_records_no_emergency
        print(f"RESTORED /litefeet-music -> litefeet_music_real_records_no_emergency")

# Unified login.
app.view_functions["account_login"] = account_login_final_no_emergency

if "admin_login" in app.view_functions:
    app.view_functions["admin_login"] = admin_login_final_no_emergency_redirect


@app.errorhandler(500)
def final_real_500_page(error):
    try:
        logger = globals().get("log_error_event")
        if callable(logger):
            logger(500, error)
    except Exception:
        pass

    try:
        return render_template("error_500.html"), 500
    except Exception:
        return "The Ledger hit an internal error.", 500


@app.errorhandler(404)
def final_real_404_page(error):
    try:
        logger = globals().get("log_error_event")
        if callable(logger):
            logger(404, error)
    except Exception:
        pass

    try:
        return render_template("error_404.html"), 404
    except Exception:
        return "This page is not in the Ledger yet.", 404


# --- Stop favicon from redirecting to Events ---
# Browser favicon requests should never hit /events or any heavy page.
def ledger_favicon_no_redirect():
    response = app.response_class("", status=204)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


try:
    _favicon_found = False
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/favicon.ico":
            app.view_functions[rule.endpoint] = ledger_favicon_no_redirect
            _favicon_found = True
            print(f"Fixed existing favicon endpoint: {rule.endpoint}")

    if not _favicon_found:
        app.add_url_rule(
            "/favicon.ico",
            "ledger_favicon_no_redirect",
            ledger_favicon_no_redirect,
            methods=["GET"],
        )
        print("Added favicon endpoint.")
except Exception as exc:
    print(f"Could not set favicon endpoint: {exc}")

# --- Ledger password reset patch: account forgot/reset password ---
import hashlib as _ledger_pw_hashlib
import os as _ledger_pw_os
import secrets as _ledger_pw_secrets
from datetime import datetime as _ledger_pw_datetime, timedelta as _ledger_pw_timedelta

try:
    import requests as _ledger_pw_requests
except Exception:
    _ledger_pw_requests = None


def ledger_password_reset_now():
    return _ledger_pw_datetime.now()


def ledger_password_reset_iso(dt=None):
    return (dt or ledger_password_reset_now()).isoformat(timespec="seconds")


def ledger_password_reset_hash(token):
    return _ledger_pw_hashlib.sha256(token.encode("utf-8")).hexdigest()


def ensure_password_reset_tokens_table():
    if engine.dialect.name.startswith("postgres"):
        execute_query("""
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TEXT NOT NULL,
                used_at TEXT,
                created_at TEXT NOT NULL
            )
        """)
    else:
        execute_query("""
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TEXT NOT NULL,
                used_at TEXT,
                created_at TEXT NOT NULL
            )
        """)

    execute_query("""
        CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_token_hash
        ON password_reset_tokens (token_hash)
    """)

    execute_query("""
        CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_user_id
        ON password_reset_tokens (user_id)
    """)


def ledger_password_reset_base_url():
    configured = (
        _ledger_pw_os.environ.get("PUBLIC_BASE_URL")
        or _ledger_pw_os.environ.get("SITE_URL")
        or _ledger_pw_os.environ.get("BASE_URL")
    )

    if configured:
        return configured.rstrip("/")

    try:
        return request.host_url.rstrip("/")
    except Exception:
        return ""


def create_password_reset_token(user_id):
    ensure_password_reset_tokens_table()

    token = _ledger_pw_secrets.token_urlsafe(32)
    token_hash = ledger_password_reset_hash(token)
    now = ledger_password_reset_now()
    expires_at = now + _ledger_pw_timedelta(hours=1)

    execute_query(
        """
        INSERT INTO password_reset_tokens (
            user_id,
            token_hash,
            expires_at,
            used_at,
            created_at
        )
        VALUES (
            :user_id,
            :token_hash,
            :expires_at,
            NULL,
            :created_at
        )
        """,
        {
            "user_id": user_id,
            "token_hash": token_hash,
            "expires_at": ledger_password_reset_iso(expires_at),
            "created_at": ledger_password_reset_iso(now),
        },
    )

    return token


def ledger_find_password_reset_record(token):
    ensure_password_reset_tokens_table()

    if not token:
        return None

    token_hash = ledger_password_reset_hash(token)

    rows = fetch_all(
        """
        SELECT password_reset_tokens.*, archive_users.email, archive_users.display_name
        FROM password_reset_tokens
        JOIN archive_users
          ON archive_users.id = password_reset_tokens.user_id
        WHERE password_reset_tokens.token_hash = :token_hash
        LIMIT 1
        """,
        {"token_hash": token_hash},
    )

    return rows[0] if rows else None


def ledger_password_reset_record_is_valid(record):
    if not record:
        return False

    if record["used_at"]:
        return False

    try:
        expires_at = _ledger_pw_datetime.fromisoformat(str(record["expires_at"]))
    except Exception:
        return False

    return expires_at >= ledger_password_reset_now()


def ledger_send_password_reset_email(user, reset_url):
    email = (user.get("email") if hasattr(user, "get") else user["email"]) or ""
    display_name = (user.get("display_name") if hasattr(user, "get") else user["display_name"]) or "there"

    resend_api_key = _ledger_pw_os.environ.get("RESEND_API_KEY", "").strip()
    from_email = (
        _ledger_pw_os.environ.get("PASSWORD_RESET_EMAIL_FROM")
        or _ledger_pw_os.environ.get("ACCOUNT_APPROVAL_EMAIL_FROM")
        or _ledger_pw_os.environ.get("PROFILE_SUGGESTION_EMAIL_FROM")
        or _ledger_pw_os.environ.get("PROOF_EMAIL_FROM")
        or ""
    ).strip()

    subject = "Reset your LiteFeet Ledger password"
    body_text = f"""Peace {display_name},

Use this link to reset your LiteFeet Ledger password:

{reset_url}

This link expires in 1 hour. If you did not request this, you can ignore this email.
"""

    if resend_api_key and from_email and _ledger_pw_requests:
        try:
            response = _ledger_pw_requests.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {resend_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": from_email,
                    "to": [email],
                    "subject": subject,
                    "text": body_text,
                },
                timeout=10,
            )
            response.raise_for_status()
            return True
        except Exception as exc:
            print(f"Password reset email failed: {type(exc).__name__}: {exc}")

    if not _ledger_pw_os.environ.get("DATABASE_URL"):
        print(f"DEV PASSWORD RESET LINK for {email}: {reset_url}")
    else:
        print("Password reset requested, but email env is not fully configured.")

    return False


@app.route("/account/forgot-password", methods=["GET", "POST"])
def account_forgot_password():
    message = ""
    error = ""

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()

        # Always show the same public message so people cannot test which emails exist.
        message = "If that account exists, a reset link was sent."

        if email and "@" in email:
            users = fetch_all(
                "SELECT * FROM archive_users WHERE email = :email LIMIT 1",
                {"email": email},
            )

            if users:
                user = users[0]
                token = create_password_reset_token(user["id"])
                reset_url = (
                    f"{ledger_password_reset_base_url()}"
                    f"{url_for('account_reset_password')}?token={token}"
                )
                ledger_send_password_reset_email(user, reset_url)

    return render_template(
        "account_forgot_password.html",
        message=message,
        error=error,
    )


@app.route("/account/reset-password", methods=["GET", "POST"])
def account_reset_password():
    token = request.values.get("token", "").strip()
    record = ledger_find_password_reset_record(token)

    error = ""
    success = ""
    valid_token = ledger_password_reset_record_is_valid(record)

    if not token:
        error = "Reset token missing."
    elif not valid_token:
        error = "This reset link is invalid, expired, or already used."

    if request.method == "POST" and valid_token:
        password = request.form.get("password", "").strip()
        confirm_password = request.form.get("confirm_password", "").strip()

        if len(password) < 8:
            error = "Password must be at least 8 characters."
        elif password != confirm_password:
            error = "Passwords do not match."
        else:
            execute_query(
                """
                UPDATE archive_users
                SET password_hash = :password_hash
                WHERE id = :user_id
                """,
                {
                    "password_hash": generate_password_hash(password),
                    "user_id": record["user_id"],
                },
            )

            execute_query(
                """
                UPDATE password_reset_tokens
                SET used_at = :used_at
                WHERE id = :token_id
                """,
                {
                    "used_at": ledger_password_reset_iso(),
                    "token_id": record["id"],
                },
            )

            session.pop("user_id", None)
            session.pop("user_role", None)
            session.pop("admin_logged_in", None)

            success = "Your password was reset. You can log in now."
            valid_token = False

    return render_template(
        "account_reset_password.html",
        token=token,
        error=error,
        success=success,
        valid_token=valid_token,
    )

# --- ERROR INBOX PRIVACY + DATE FORMAT PATCH ---
# Adds dismissible error inbox behavior, stream-safe visitor info, and readable ET timestamps.

import os as _ledger_err_os
import re as _ledger_err_re
import traceback as _ledger_err_traceback
from datetime import datetime as _ledger_err_datetime, timezone as _ledger_err_timezone
from zoneinfo import ZoneInfo as _ledger_err_ZoneInfo

try:
    import requests as _ledger_err_requests
except Exception:
    _ledger_err_requests = None


LEDGER_ADMIN_TIMEZONE = _ledger_err_os.environ.get("ADMIN_TIMEZONE", "America/New_York")


def ledger_err_execute(query, params=None):
    try:
        return execute_query(query, params or {})
    except TypeError:
        return execute_query(query)


def ledger_err_fetch_all(query, params=None):
    try:
        return fetch_all(query, params or {})
    except TypeError:
        return fetch_all(query)


def ledger_err_fetch_one(query, params=None):
    rows = ledger_err_fetch_all(query, params or {})
    return rows[0] if rows else None


def ledger_err_table_exists(table_name):
    try:
        row = ledger_err_fetch_one(
            """
            SELECT name
            FROM sqlite_master
            WHERE type='table' AND name=:table_name
            LIMIT 1
            """,
            {"table_name": table_name},
        )
        if engine.dialect.name.startswith("postgres"):
            row = ledger_err_fetch_one(
                """
                SELECT table_name AS name
                FROM information_schema.tables
                WHERE table_name = :table_name
                LIMIT 1
                """,
                {"table_name": table_name},
            )
        return bool(row)
    except Exception:
        return False


def ledger_err_column_exists(table_name, column_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            row = ledger_err_fetch_one(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                  AND column_name = :column_name
                LIMIT 1
                """,
                {"table_name": table_name, "column_name": column_name},
            )
            return bool(row)

        rows = ledger_err_fetch_all(f"PRAGMA table_info({table_name})")
        return any(row.get("name") == column_name for row in rows)
    except Exception:
        return False


def ledger_err_add_column_if_missing(table_name, column_name, column_sql):
    try:
        if not ledger_err_column_exists(table_name, column_name):
            ledger_err_execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}")
            print(f"Added {table_name}.{column_name}")
    except Exception as exc:
        print(f"Could not add {table_name}.{column_name}: {type(exc).__name__}: {exc}")


def ledger_err_ensure_error_events_table():
    try:
        if engine.dialect.name.startswith("postgres"):
            ledger_err_execute("""
                CREATE TABLE IF NOT EXISTS error_events (
                    id SERIAL PRIMARY KEY,
                    status_code INTEGER,
                    path TEXT,
                    method TEXT,
                    referrer TEXT,
                    user_agent TEXT,
                    remote_addr TEXT,
                    user_id TEXT,
                    error_type TEXT,
                    error_message TEXT,
                    traceback_text TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        else:
            ledger_err_execute("""
                CREATE TABLE IF NOT EXISTS error_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status_code INTEGER,
                    path TEXT,
                    method TEXT,
                    referrer TEXT,
                    user_agent TEXT,
                    remote_addr TEXT,
                    user_id TEXT,
                    error_type TEXT,
                    error_message TEXT,
                    traceback_text TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

        ledger_err_add_column_if_missing("error_events", "dismissed_at", "TEXT")
        ledger_err_add_column_if_missing("error_events", "dismissed_by", "TEXT")
        ledger_err_add_column_if_missing("error_events", "dismiss_note", "TEXT")
        ledger_err_add_column_if_missing("error_events", "geo_city", "TEXT")
        ledger_err_add_column_if_missing("error_events", "geo_region", "TEXT")
        ledger_err_add_column_if_missing("error_events", "geo_country", "TEXT")
        ledger_err_add_column_if_missing("error_events", "geo_label", "TEXT")

        ledger_err_execute("""
            CREATE INDEX IF NOT EXISTS idx_error_events_created_at
            ON error_events (created_at)
        """)

        ledger_err_execute("""
            CREATE INDEX IF NOT EXISTS idx_error_events_status_code
            ON error_events (status_code)
        """)

        ledger_err_execute("""
            CREATE INDEX IF NOT EXISTS idx_error_events_dismissed_at
            ON error_events (dismissed_at)
        """)

        return True
    except Exception as exc:
        print(f"LEDGER_ERROR_EVENTS_SETUP_FAILED: {type(exc).__name__}: {exc}")
        return False


def ledger_err_public_ip(raw_ip):
    value = (raw_ip or "").strip()

    if "," in value:
        value = value.split(",", 1)[0].strip()

    if not value:
        return ""

    private_patterns = [
        r"^127\.",
        r"^10\.",
        r"^192\.168\.",
        r"^172\.(1[6-9]|2[0-9]|3[0-1])\.",
        r"^::1$",
        r"^localhost$",
    ]

    if any(_ledger_err_re.search(pattern, value) for pattern in private_patterns):
        return ""

    return value


def ledger_err_geo_lookup(raw_ip):
    ip = ledger_err_public_ip(raw_ip)

    if not ip:
        return {
            "geo_city": "",
            "geo_region": "",
            "geo_country": "",
            "geo_label": "Local / internal request",
        }

    # Best effort. Never let location lookup slow/crash page rendering.
    try:
        if _ledger_err_requests:
            response = _ledger_err_requests.get(
                f"https://ipapi.co/{ip}/json/",
                timeout=2.5,
            )
            if response.ok:
                data = response.json() or {}
                city = (data.get("city") or "").strip()
                region = (data.get("region") or data.get("region_code") or "").strip()
                country = (data.get("country_name") or "").strip()

                parts = [part for part in [city, region, country] if part]
                label = ", ".join(parts) if parts else "Location unavailable"

                return {
                    "geo_city": city,
                    "geo_region": region,
                    "geo_country": country,
                    "geo_label": label,
                }
    except Exception as exc:
        print(f"LEDGER_GEO_LOOKUP_FAILED: {type(exc).__name__}: {exc}")

    return {
        "geo_city": "",
        "geo_region": "",
        "geo_country": "",
        "geo_label": "Location unavailable",
    }


def ledger_err_current_user_id():
    try:
        user = current_user()
        if user:
            return str(user.get("id", ""))
    except Exception:
        pass

    try:
        return str(session.get("user_id") or session.get("account_user_id") or "")
    except Exception:
        return ""


def ledger_err_log_error_event(status_code, error=None):
    try:
        if not ledger_err_ensure_error_events_table():
            return False

        original_error = getattr(error, "original_exception", None) or error
        error_type = type(original_error).__name__ if original_error else ""
        error_message = str(original_error or "")[:2000]

        traceback_text = ""
        if original_error:
            try:
                traceback_text = "".join(
                    _ledger_err_traceback.format_exception(
                        type(original_error),
                        original_error,
                        getattr(original_error, "__traceback__", None),
                    )
                )[-12000:]
            except Exception:
                traceback_text = ""

        try:
            raw_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "")
            geo = ledger_err_geo_lookup(raw_ip)
            path = request.path or ""
            method = request.method or ""
            referrer = request.referrer or ""
            user_agent = request.headers.get("User-Agent", "")
        except Exception:
            raw_ip = ""
            geo = {
                "geo_city": "",
                "geo_region": "",
                "geo_country": "",
                "geo_label": "Location unavailable",
            }
            path = ""
            method = ""
            referrer = ""
            user_agent = ""

        ledger_err_execute(
            """
            INSERT INTO error_events (
                status_code,
                path,
                method,
                referrer,
                user_agent,
                remote_addr,
                user_id,
                error_type,
                error_message,
                traceback_text,
                geo_city,
                geo_region,
                geo_country,
                geo_label
            )
            VALUES (
                :status_code,
                :path,
                :method,
                :referrer,
                :user_agent,
                :remote_addr,
                :user_id,
                :error_type,
                :error_message,
                :traceback_text,
                :geo_city,
                :geo_region,
                :geo_country,
                :geo_label
            )
            """,
            {
                "status_code": int(status_code or 500),
                "path": path,
                "method": method,
                "referrer": referrer,
                "user_agent": user_agent,
                "remote_addr": raw_ip,
                "user_id": ledger_err_current_user_id(),
                "error_type": error_type,
                "error_message": error_message,
                "traceback_text": traceback_text,
                "geo_city": geo.get("geo_city", ""),
                "geo_region": geo.get("geo_region", ""),
                "geo_country": geo.get("geo_country", ""),
                "geo_label": geo.get("geo_label", ""),
            },
        )

        print(f"LEDGER_ERROR_LOGGED status={status_code} path={path} type={error_type}")
        return True
    except Exception as exc:
        print(f"LEDGER_ERROR_LOGGING_FAILED: {type(exc).__name__}: {exc}")
        return False


log_error_event = ledger_err_log_error_event
ensure_error_events_table = ledger_err_ensure_error_events_table


def ledger_format_admin_datetime(value):
    if not value:
        return ""

    raw = str(value).strip()

    try:
        # Handles strings like 2026-07-04 23:56:35.155546 and ISO strings.
        normalized = raw.replace("Z", "+00:00")
        if " " in normalized and "T" not in normalized:
            normalized = normalized.replace(" ", "T", 1)

        dt = _ledger_err_datetime.fromisoformat(normalized)

        # DB timestamps from Render/Postgres are UTC unless explicitly offset.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_ledger_err_timezone.utc)

        local_dt = dt.astimezone(_ledger_err_ZoneInfo(LEDGER_ADMIN_TIMEZONE))

        # Example: 7:56 PM Sat, 04 Jul 2026 ET
        formatted = local_dt.strftime("%I:%M %p %a, %d %b %Y")
        formatted = formatted.lstrip("0")
        return f"{formatted} ET"
    except Exception:
        return raw


def ledger_err_recent_summary(include_dismissed=False):
    summary = {
        "active_count": 0,
        "active_500_count": 0,
        "active_404_count": 0,
        "recent_count": 0,
        "recent_500_count": 0,
        "recent_404_count": 0,
        "dismissed_count": 0,
        "historical_count": 0,
        "latest_path": "",
        "latest_created_at": "",
        "latest_error_type": "",
        "latest_error_message": "",
    }

    try:
        ledger_err_ensure_error_events_table()

        if engine.dialect.name.startswith("postgres"):
            recent_where = "created_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'"
        else:
            recent_where = "created_at >= datetime('now', '-1 day')"

        active = ledger_err_fetch_one("""
            SELECT
                COUNT(*) AS active_count,
                COALESCE(SUM(CASE WHEN status_code = 500 THEN 1 ELSE 0 END), 0) AS active_500_count,
                COALESCE(SUM(CASE WHEN status_code = 404 THEN 1 ELSE 0 END), 0) AS active_404_count
            FROM error_events
            WHERE dismissed_at IS NULL
        """)

        recent = ledger_err_fetch_one(f"""
            SELECT
                COUNT(*) AS recent_count,
                COALESCE(SUM(CASE WHEN status_code = 500 THEN 1 ELSE 0 END), 0) AS recent_500_count,
                COALESCE(SUM(CASE WHEN status_code = 404 THEN 1 ELSE 0 END), 0) AS recent_404_count
            FROM error_events
            WHERE {recent_where}
        """)

        dismissed = ledger_err_fetch_one("""
            SELECT COUNT(*) AS dismissed_count
            FROM error_events
            WHERE dismissed_at IS NOT NULL
        """)

        historical = ledger_err_fetch_one("""
            SELECT COUNT(*) AS historical_count
            FROM error_events
        """)

        latest = ledger_err_fetch_one("""
            SELECT path, created_at, error_type, error_message
            FROM error_events
            WHERE dismissed_at IS NULL
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """)

        for source in [active, recent, dismissed, historical]:
            if not source:
                continue
            for key, val in source.items():
                summary[key] = val or 0

        if latest:
            summary["latest_path"] = latest.get("path") or ""
            summary["latest_created_at"] = latest.get("created_at") or ""
            summary["latest_error_type"] = latest.get("error_type") or ""
            summary["latest_error_message"] = latest.get("error_message") or ""

        return summary
    except Exception as exc:
        print(f"LEDGER_ERROR_SUMMARY_FAILED: {type(exc).__name__}: {exc}")
        return summary


get_admin_error_log_summary = ledger_err_recent_summary


@app.context_processor
def ledger_error_inbox_context():
    return {
        "ledger_format_admin_datetime": ledger_format_admin_datetime,
        "admin_error_log_summary": ledger_err_recent_summary(),
    }


def ledger_err_admin_required():
    try:
        return bool(current_user_is_admin() or session.get("admin_logged_in"))
    except Exception:
        return bool(session.get("admin_logged_in"))


def ledger_err_admin_error_logs():
    if not ledger_err_admin_required():
        return redirect(url_for("account_login", next=request.path))

    ledger_err_ensure_error_events_table()

    status_filter = (request.args.get("status") or "").strip().lower()
    view_filter = (request.args.get("view") or "active").strip().lower()

    where_parts = []
    params = {}

    if view_filter == "dismissed":
        where_parts.append("dismissed_at IS NOT NULL")
    elif view_filter == "all":
        pass
    elif view_filter == "recent":
        if engine.dialect.name.startswith("postgres"):
            where_parts.append("created_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'")
        else:
            where_parts.append("created_at >= datetime('now', '-1 day')")
    else:
        view_filter = "active"
        where_parts.append("dismissed_at IS NULL")

    if status_filter in {"404", "500"}:
        where_parts.append("status_code = :status_code")
        params["status_code"] = int(status_filter)
    else:
        status_filter = ""

    where_sql = ""
    if where_parts:
        where_sql = "WHERE " + " AND ".join(where_parts)

    try:
        errors = ledger_err_fetch_all(
            f"""
            SELECT
                id,
                status_code,
                path,
                method,
                referrer,
                user_agent,
                remote_addr,
                user_id,
                error_type,
                error_message,
                traceback_text,
                created_at,
                dismissed_at,
                dismissed_by,
                dismiss_note,
                geo_city,
                geo_region,
                geo_country,
                geo_label
            FROM error_events
            {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT 300
            """,
            params,
        )
    except Exception as exc:
        print(f"LEDGER_ADMIN_ERROR_LOGS_FETCH_FAILED: {type(exc).__name__}: {exc}")
        errors = []

    return render_template(
        "admin_error_logs.html",
        errors=errors,
        summary=ledger_err_recent_summary(),
        status_filter=status_filter,
        view_filter=view_filter,
    )


app.view_functions["admin_error_logs"] = ledger_err_admin_error_logs


def ledger_err_dismiss_error(error_id):
    if not ledger_err_admin_required():
        return redirect(url_for("account_login", next="/admin/error-logs"))

    ledger_err_ensure_error_events_table()

    note = request.form.get("dismiss_note", "").strip()
    admin_id = ledger_err_current_user_id() or "admin-session"

    ledger_err_execute(
        """
        UPDATE error_events
        SET dismissed_at = CURRENT_TIMESTAMP,
            dismissed_by = :dismissed_by,
            dismiss_note = :dismiss_note
        WHERE id = :error_id
        """,
        {
            "error_id": error_id,
            "dismissed_by": admin_id,
            "dismiss_note": note,
        },
    )

    return redirect(request.referrer or url_for("admin_error_logs"))


def ledger_err_dismiss_visible_errors():
    if not ledger_err_admin_required():
        return redirect(url_for("account_login", next="/admin/error-logs"))

    ledger_err_ensure_error_events_table()

    ids = request.form.getlist("error_ids")
    note = request.form.get("dismiss_note", "").strip() or "Dismissed from current admin filter."
    admin_id = ledger_err_current_user_id() or "admin-session"

    clean_ids = []
    for item in ids:
        try:
            clean_ids.append(int(item))
        except Exception:
            continue

    if clean_ids:
        placeholders = ", ".join([f":id_{idx}" for idx, _ in enumerate(clean_ids)])
        params = {
            f"id_{idx}": error_id
            for idx, error_id in enumerate(clean_ids)
        }
        params["dismissed_by"] = admin_id
        params["dismiss_note"] = note

        ledger_err_execute(
            f"""
            UPDATE error_events
            SET dismissed_at = CURRENT_TIMESTAMP,
                dismissed_by = :dismissed_by,
                dismiss_note = :dismiss_note
            WHERE id IN ({placeholders})
              AND dismissed_at IS NULL
            """,
            params,
        )

    return redirect(request.referrer or url_for("admin_error_logs"))


def ledger_err_test_logger():
    if not ledger_err_admin_required():
        return redirect(url_for("account_login", next="/admin/error-logs"))

    ledger_err_log_error_event(
        500,
        RuntimeError("Manual admin test error. This confirms error logging, display formatting, and dismissal are connected."),
    )

    return redirect(url_for("admin_error_logs"))


app.add_url_rule(
    "/admin/error-logs/<int:error_id>/dismiss",
    "ledger_err_dismiss_error",
    ledger_err_dismiss_error,
    methods=["POST"],
)

app.add_url_rule(
    "/admin/error-logs/dismiss-visible",
    "ledger_err_dismiss_visible_errors",
    ledger_err_dismiss_visible_errors,
    methods=["POST"],
)

app.add_url_rule(
    "/admin/error-logs/test",
    "ledger_err_test_logger",
    ledger_err_test_logger,
    methods=["POST"],
)


def ledger_err_final_404(error):
    ledger_err_log_error_event(404, error)
    try:
        return render_template("error_404.html"), 404
    except Exception:
        return "Page not found.", 404


def ledger_err_final_500(error):
    original_error = getattr(error, "original_exception", None) or error
    ledger_err_log_error_event(500, original_error)
    try:
        return render_template("error_500.html"), 500
    except Exception:
        return "The Ledger hit an internal error. Please try again shortly.", 500


app.register_error_handler(404, ledger_err_final_404)
app.register_error_handler(500, ledger_err_final_500)

print("ERROR INBOX PRIVACY + DATE FORMAT PATCH active.")

# --- LITEFEET ERROR TRANSLATOR + REAL FIXES PATCH ---
# Fixes known production errors, improves error logging, adds stream-safe error inbox,
# and adds plain-English error explanations.

import os as _lf_err_os
import re as _lf_err_re
import unicodedata as _lf_err_unicodedata
import traceback as _lf_err_traceback
from datetime import datetime as _lf_err_datetime, timezone as _lf_err_timezone
from zoneinfo import ZoneInfo as _lf_err_ZoneInfo

try:
    import requests as _lf_err_requests
except Exception:
    _lf_err_requests = None


LITEFEET_ADMIN_TIMEZONE = _lf_err_os.environ.get("ADMIN_TIMEZONE", "America/New_York")


# ---------------------------------------------------------------------------
# Known bug fix 1:
# Music release pages called normalize_name(), but production logs showed:
# NameError: name 'normalize_name' is not defined
# ---------------------------------------------------------------------------
def normalize_name(value):
    value = "" if value is None else str(value)
    value = _lf_err_unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode("ascii")
    value = value.lower().strip()
    value = value.replace("&", " and ")
    value = _lf_err_re.sub(r"[^a-z0-9]+", " ", value)
    value = _lf_err_re.sub(r"\s+", " ", value).strip()
    return value


# ---------------------------------------------------------------------------
# Small DB wrappers that tolerate older helper signatures.
# ---------------------------------------------------------------------------
def lf_err_execute(query, params=None):
    try:
        return execute_query(query, params or {})
    except TypeError:
        return execute_query(query)


def lf_err_fetch_all(query, params=None):
    try:
        return fetch_all(query, params or {})
    except TypeError:
        return fetch_all(query)


def lf_err_fetch_one(query, params=None):
    rows = lf_err_fetch_all(query, params or {})
    return rows[0] if rows else None


def lf_err_column_exists(table_name, column_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            row = lf_err_fetch_one(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                  AND column_name = :column_name
                LIMIT 1
                """,
                {"table_name": table_name, "column_name": column_name},
            )
            return bool(row)

        with engine.connect() as conn:
            rows = conn.execute(text(f"PRAGMA table_info({table_name})")).mappings().all()
        return any(row.get("name") == column_name for row in rows)
    except Exception:
        return False


def lf_err_add_column_if_missing(table_name, column_name, column_sql):
    try:
        if engine.dialect.name.startswith("postgres"):
            lf_err_execute(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}")
            return

        if not lf_err_column_exists(table_name, column_name):
            lf_err_execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}")
    except Exception as exc:
        print(f"LF_ERR_COLUMN_ADD_SKIPPED {table_name}.{column_name}: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# Error table + dismissal/geolocation columns.
# ---------------------------------------------------------------------------
def lf_err_ensure_error_events_table():
    try:
        if engine.dialect.name.startswith("postgres"):
            lf_err_execute("""
                CREATE TABLE IF NOT EXISTS error_events (
                    id SERIAL PRIMARY KEY,
                    status_code INTEGER,
                    path TEXT,
                    method TEXT,
                    referrer TEXT,
                    user_agent TEXT,
                    remote_addr TEXT,
                    user_id TEXT,
                    error_type TEXT,
                    error_message TEXT,
                    traceback_text TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        else:
            lf_err_execute("""
                CREATE TABLE IF NOT EXISTS error_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status_code INTEGER,
                    path TEXT,
                    method TEXT,
                    referrer TEXT,
                    user_agent TEXT,
                    remote_addr TEXT,
                    user_id TEXT,
                    error_type TEXT,
                    error_message TEXT,
                    traceback_text TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

        lf_err_add_column_if_missing("error_events", "dismissed_at", "TEXT")
        lf_err_add_column_if_missing("error_events", "dismissed_by", "TEXT")
        lf_err_add_column_if_missing("error_events", "dismiss_note", "TEXT")
        lf_err_add_column_if_missing("error_events", "geo_city", "TEXT")
        lf_err_add_column_if_missing("error_events", "geo_region", "TEXT")
        lf_err_add_column_if_missing("error_events", "geo_country", "TEXT")
        lf_err_add_column_if_missing("error_events", "geo_label", "TEXT")

        lf_err_execute("""
            CREATE INDEX IF NOT EXISTS idx_error_events_created_at
            ON error_events (created_at)
        """)

        lf_err_execute("""
            CREATE INDEX IF NOT EXISTS idx_error_events_status_code
            ON error_events (status_code)
        """)

        lf_err_execute("""
            CREATE INDEX IF NOT EXISTS idx_error_events_dismissed_at
            ON error_events (dismissed_at)
        """)

        return True
    except Exception as exc:
        print(f"LF_ERR_TABLE_SETUP_FAILED: {type(exc).__name__}: {exc}")
        return False


ensure_error_events_table = lf_err_ensure_error_events_table


# ---------------------------------------------------------------------------
# Known bug fix 2:
# site_visits analytics should never crash the public site.
# Production logs showed network errors while creating/checking site_visits.
# ---------------------------------------------------------------------------
def lf_install_safe_site_visit_wrapper():
    try:
        funcs = list(app.before_request_funcs.get(None, []))
        new_funcs = []
        changed = False

        for fn in funcs:
            fn_name = getattr(fn, "__name__", "")

            if fn_name == "track_public_site_visit" and not getattr(fn, "_litefeet_safe_wrapped", False):
                def make_safe(original):
                    def safe_track_public_site_visit():
                        try:
                            return original()
                        except Exception as exc:
                            print(
                                "LF_SITE_VISIT_TRACKING_SKIPPED "
                                f"{type(exc).__name__}: {str(exc)[:300]}"
                            )
                            return None

                    safe_track_public_site_visit.__name__ = "safe_track_public_site_visit"
                    safe_track_public_site_visit._litefeet_safe_wrapped = True
                    return safe_track_public_site_visit

                new_funcs.append(make_safe(fn))
                changed = True
            else:
                new_funcs.append(fn)

        if changed:
            app.before_request_funcs[None] = new_funcs
            print("Wrapped track_public_site_visit so analytics cannot crash pages.")
    except Exception as exc:
        print(f"LF_SITE_VISIT_WRAPPER_INSTALL_FAILED: {type(exc).__name__}: {exc}")


lf_install_safe_site_visit_wrapper()


# Also wrap the analytics-table initializer if present.
try:
    _lf_original_ensure_admin_analytics_tables = ensure_admin_analytics_tables

    def ensure_admin_analytics_tables():
        try:
            return _lf_original_ensure_admin_analytics_tables()
        except Exception as exc:
            print(f"LF_ANALYTICS_TABLE_CHECK_SKIPPED: {type(exc).__name__}: {str(exc)[:300]}")
            return False

    print("Wrapped ensure_admin_analytics_tables safely.")
except Exception:
    pass


# ---------------------------------------------------------------------------
# Submit route redirects for old/bad links.
# ---------------------------------------------------------------------------
def lf_safe_url_for(endpoint, fallback):
    try:
        return url_for(endpoint)
    except Exception:
        return fallback


def lf_redirect_submit_music():
    return redirect(lf_safe_url_for("submit_litefeet_music_dedicated", "/litefeet-music/submit"))


def lf_redirect_submit_event():
    return redirect(lf_safe_url_for("submit_event", "/events/submit"))


try:
    existing_rules = {str(rule) for rule in app.url_map.iter_rules()}

    if "/submit/music" not in existing_rules:
        app.add_url_rule("/submit/music", "lf_redirect_submit_music", lf_redirect_submit_music, methods=["GET"])

    if "/submit/event" not in existing_rules:
        app.add_url_rule("/submit/event", "lf_redirect_submit_event", lf_redirect_submit_event, methods=["GET"])

    print("Added legacy submit redirects.")
except Exception as exc:
    print(f"LF_SUBMIT_REDIRECTS_SKIPPED: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# Stream-safe formatting and geolocation.
# ---------------------------------------------------------------------------
def ledger_format_admin_datetime(value):
    if not value:
        return ""

    raw = str(value).strip()

    try:
        normalized = raw.replace("Z", "+00:00")

        if " " in normalized and "T" not in normalized:
            normalized = normalized.replace(" ", "T", 1)

        dt = _lf_err_datetime.fromisoformat(normalized)

        # Treat DB timestamps as UTC when no offset is stored.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_lf_err_timezone.utc)

        local_dt = dt.astimezone(_lf_err_ZoneInfo(LITEFEET_ADMIN_TIMEZONE))

        # User requested normal 12-hour time + Day, DD, MM, YYYY.
        # Example: 7:56 PM Sat, 04 Jul 2026 ET
        formatted = local_dt.strftime("%I:%M %p %a, %d %b %Y").lstrip("0")
        return f"{formatted} ET"
    except Exception:
        return raw


def lf_err_public_ip(raw_ip):
    value = (raw_ip or "").strip()

    if "," in value:
        value = value.split(",", 1)[0].strip()

    if not value:
        return ""

    private_patterns = [
        r"^127\.",
        r"^10\.",
        r"^192\.168\.",
        r"^172\.(1[6-9]|2[0-9]|3[0-1])\.",
        r"^::1$",
        r"^localhost$",
    ]

    if any(_lf_err_re.search(pattern, value) for pattern in private_patterns):
        return ""

    return value


def lf_err_geo_lookup(raw_ip):
    ip = lf_err_public_ip(raw_ip)

    if not ip:
        return {
            "geo_city": "",
            "geo_region": "",
            "geo_country": "",
            "geo_label": "Local / internal request",
        }

    try:
        if _lf_err_requests:
            response = _lf_err_requests.get(
                f"https://ipapi.co/{ip}/json/",
                timeout=2.5,
            )
            if response.ok:
                data = response.json() or {}
                city = (data.get("city") or "").strip()
                region = (data.get("region") or data.get("region_code") or "").strip()
                country = (data.get("country_name") or "").strip()

                parts = [part for part in [city, region, country] if part]
                label = ", ".join(parts) if parts else "Location unavailable"

                return {
                    "geo_city": city,
                    "geo_region": region,
                    "geo_country": country,
                    "geo_label": label,
                }
    except Exception as exc:
        print(f"LF_GEO_LOOKUP_SKIPPED: {type(exc).__name__}: {exc}")

    return {
        "geo_city": "",
        "geo_region": "",
        "geo_country": "",
        "geo_label": "Location unavailable",
    }


def ledger_error_location_label(error):
    try:
        label = (error.get("geo_label") or "").strip()
    except Exception:
        label = ""

    if label:
        return label

    return "Location unavailable"


# ---------------------------------------------------------------------------
# Stronger logger.
# ---------------------------------------------------------------------------
def lf_err_current_user_id():
    try:
        user = current_user()
        if user:
            return str(user.get("id", ""))
    except Exception:
        pass

    try:
        return str(session.get("user_id") or session.get("account_user_id") or "")
    except Exception:
        return ""


def lf_err_log_error_event(status_code, error=None):
    try:
        if not lf_err_ensure_error_events_table():
            return False

        original_error = getattr(error, "original_exception", None) or error
        error_type = type(original_error).__name__ if original_error else ""
        error_message = str(original_error or "")[:2000]

        traceback_text = ""
        if original_error:
            try:
                traceback_text = "".join(
                    _lf_err_traceback.format_exception(
                        type(original_error),
                        original_error,
                        getattr(original_error, "__traceback__", None),
                    )
                )[-12000:]
            except Exception:
                traceback_text = ""

        try:
            raw_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "")
            geo = lf_err_geo_lookup(raw_ip)
            path = request.path or ""
            method = request.method or ""
            referrer = request.referrer or ""
            user_agent = request.headers.get("User-Agent", "")
        except Exception:
            raw_ip = ""
            geo = {
                "geo_city": "",
                "geo_region": "",
                "geo_country": "",
                "geo_label": "Location unavailable",
            }
            path = ""
            method = ""
            referrer = ""
            user_agent = ""

        lf_err_execute(
            """
            INSERT INTO error_events (
                status_code,
                path,
                method,
                referrer,
                user_agent,
                remote_addr,
                user_id,
                error_type,
                error_message,
                traceback_text,
                geo_city,
                geo_region,
                geo_country,
                geo_label
            )
            VALUES (
                :status_code,
                :path,
                :method,
                :referrer,
                :user_agent,
                :remote_addr,
                :user_id,
                :error_type,
                :error_message,
                :traceback_text,
                :geo_city,
                :geo_region,
                :geo_country,
                :geo_label
            )
            """,
            {
                "status_code": int(status_code or 500),
                "path": path,
                "method": method,
                "referrer": referrer,
                "user_agent": user_agent,
                "remote_addr": raw_ip,
                "user_id": lf_err_current_user_id(),
                "error_type": error_type,
                "error_message": error_message,
                "traceback_text": traceback_text,
                "geo_city": geo.get("geo_city", ""),
                "geo_region": geo.get("geo_region", ""),
                "geo_country": geo.get("geo_country", ""),
                "geo_label": geo.get("geo_label", ""),
            },
        )

        print(f"LF_ERROR_LOGGED status={status_code} path={path} type={error_type}")
        return True
    except Exception as exc:
        print(f"LF_ERROR_LOGGING_FAILED: {type(exc).__name__}: {exc}")
        return False


log_error_event = lf_err_log_error_event


# ---------------------------------------------------------------------------
# Plain-English translator.
# ---------------------------------------------------------------------------
def ledger_translate_error(error):
    try:
        status_code = int(error.get("status_code") or 0)
    except Exception:
        status_code = 0

    try:
        error_type = (error.get("error_type") or "").strip()
        message = (error.get("error_message") or "").strip()
        path = (error.get("path") or "").strip()
    except Exception:
        error_type = ""
        message = ""
        path = ""

    text = f"{error_type} {message} {path}".lower()

    explanation = {
        "severity": "Medium",
        "category": "General",
        "what_happened": "The app hit an error while loading this request.",
        "what_it_means": "This needs review because the system could not complete the request normally.",
        "likely_cause": "Unknown until the traceback is reviewed.",
        "suggested_fix": "Open the traceback and inspect the route/template mentioned there.",
        "fix_status": "Needs review",
    }

    if "builderror" in text and "endpoint 'index'" in text:
        explanation.update({
            "severity": "High",
            "category": "Broken route/link",
            "what_happened": "A page tried to link to a route named “index,” but this app does not have an index route.",
            "what_it_means": "A template or redirect was using an outdated homepage route name.",
            "likely_cause": "The real homepage endpoint is “home,” not “index.”",
            "suggested_fix": "Replace url_for('index') with url_for('home').",
            "fix_status": "Fixed candidate: this should be fixed after the latest index→home patch is deployed.",
        })
    elif "interfaceerror" in text and "site_visits" in text:
        explanation.update({
            "severity": "High",
            "category": "Analytics/database tracking",
            "what_happened": "The app lost database connection while trying to create or update the site_visits analytics table.",
            "what_it_means": "Visitor tracking was allowed to crash real pages, which should never happen.",
            "likely_cause": "Analytics tracking was running during normal page requests and failing hard on a database/network hiccup.",
            "suggested_fix": "Make site visit tracking best-effort so tracking failures are skipped instead of breaking the page.",
            "fix_status": "Fixed candidate: this patch wraps site visit tracking so analytics cannot crash the site.",
        })
    elif "nameerror" in text and "normalize_name" in text:
        explanation.update({
            "severity": "High",
            "category": "Missing helper function",
            "what_happened": "A LiteFeet Music release page tried to use normalize_name(), but Python could not find that function.",
            "what_it_means": "The release detail page had a missing helper dependency.",
            "likely_cause": "normalize_name was removed, renamed, or defined too late for the route using it.",
            "suggested_fix": "Define normalize_name globally before the release detail route runs.",
            "fix_status": "Fixed candidate: this patch defines normalize_name globally.",
        })
    elif status_code == 404 and any(piece in text for piece in ["wp-admin", "wp-json", "wp-includes", "wlwmanifest", "wordpress"]):
        explanation.update({
            "severity": "Low",
            "category": "Bot/scanner noise",
            "what_happened": "A bot scanned the site for WordPress files.",
            "what_it_means": "This is common internet noise, not a LiteFeet Ledger content problem.",
            "likely_cause": "Automated scanners look for WordPress installs on many domains.",
            "suggested_fix": "No content fix needed. Dismiss or filter these from the main active queue.",
            "fix_status": "Safe to dismiss unless the volume becomes excessive.",
        })
    elif status_code == 404 and "/people/dancers/" in text:
        explanation.update({
            "severity": "Medium",
            "category": "Missing dancer/profile page",
            "what_happened": "Someone opened a dancer profile URL that does not currently exist.",
            "what_it_means": "This could be a missing profile, an old slug, a typo, or a link that needs an alias/redirect.",
            "likely_cause": "The requested dancer slug is not connected to a profile record.",
            "suggested_fix": "If this is a real dancer, create the profile or add a slug alias/redirect. If it is random, dismiss it.",
            "fix_status": "Needs content/alias review.",
        })
    elif status_code == 404 and path in {"/submit/music", "/submit/event"}:
        explanation.update({
            "severity": "Medium",
            "category": "Old submit link",
            "what_happened": "Someone opened an old submit URL.",
            "what_it_means": "The site has a newer submit route, but old links may still exist.",
            "likely_cause": "Old page link, old bookmark, or previous route name.",
            "suggested_fix": "Redirect the old submit URL to the current submit page.",
            "fix_status": "Fixed candidate: this patch adds redirects for /submit/music and /submit/event.",
        })
    elif status_code == 404:
        explanation.update({
            "severity": "Low",
            "category": "Missing page",
            "what_happened": "Someone requested a page that does not exist.",
            "what_it_means": "This may be a bad link, old URL, typo, missing content, or bot traffic.",
            "likely_cause": "The route or content record does not exist.",
            "suggested_fix": "If this is a real Ledger URL, add a redirect or create the missing content. Otherwise dismiss it.",
            "fix_status": "Needs review only if the path looks like real Ledger content.",
        })
    elif status_code >= 500:
        explanation.update({
            "severity": "High",
            "category": "Server error",
            "what_happened": "The server crashed while trying to load this page.",
            "what_it_means": "A user likely saw a 500 error page.",
            "likely_cause": "Usually a code bug, missing helper, database issue, or bad template reference.",
            "suggested_fix": "Open the traceback and patch the specific function/template named there.",
            "fix_status": "Needs review.",
        })

    return explanation


def lf_err_recent_summary():
    summary = {
        "active_count": 0,
        "active_500_count": 0,
        "active_404_count": 0,
        "recent_count": 0,
        "recent_500_count": 0,
        "recent_404_count": 0,
        "dismissed_count": 0,
        "historical_count": 0,
        "latest_path": "",
        "latest_created_at": "",
        "latest_error_type": "",
        "latest_error_message": "",
    }

    try:
        lf_err_ensure_error_events_table()

        if engine.dialect.name.startswith("postgres"):
            recent_where = "created_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'"
        else:
            recent_where = "created_at >= datetime('now', '-1 day')"

        active = lf_err_fetch_one("""
            SELECT
                COUNT(*) AS active_count,
                COALESCE(SUM(CASE WHEN status_code = 500 THEN 1 ELSE 0 END), 0) AS active_500_count,
                COALESCE(SUM(CASE WHEN status_code = 404 THEN 1 ELSE 0 END), 0) AS active_404_count
            FROM error_events
            WHERE dismissed_at IS NULL
        """)

        recent = lf_err_fetch_one(f"""
            SELECT
                COUNT(*) AS recent_count,
                COALESCE(SUM(CASE WHEN status_code = 500 THEN 1 ELSE 0 END), 0) AS recent_500_count,
                COALESCE(SUM(CASE WHEN status_code = 404 THEN 1 ELSE 0 END), 0) AS recent_404_count
            FROM error_events
            WHERE {recent_where}
        """)

        dismissed = lf_err_fetch_one("""
            SELECT COUNT(*) AS dismissed_count
            FROM error_events
            WHERE dismissed_at IS NOT NULL
        """)

        historical = lf_err_fetch_one("""
            SELECT COUNT(*) AS historical_count
            FROM error_events
        """)

        latest = lf_err_fetch_one("""
            SELECT path, created_at, error_type, error_message
            FROM error_events
            WHERE dismissed_at IS NULL
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """)

        for source in [active, recent, dismissed, historical]:
            if not source:
                continue
            for key, val in source.items():
                summary[key] = val or 0

        if latest:
            summary["latest_path"] = latest.get("path") or ""
            summary["latest_created_at"] = latest.get("created_at") or ""
            summary["latest_error_type"] = latest.get("error_type") or ""
            summary["latest_error_message"] = latest.get("error_message") or ""

        return summary
    except Exception as exc:
        print(f"LF_ERROR_SUMMARY_FAILED: {type(exc).__name__}: {exc}")
        return summary


get_admin_error_log_summary = lf_err_recent_summary


@app.context_processor
def lf_error_inbox_context():
    return {
        "ledger_format_admin_datetime": ledger_format_admin_datetime,
        "ledger_translate_error": ledger_translate_error,
        "ledger_error_location_label": ledger_error_location_label,
        "admin_error_log_summary": lf_err_recent_summary(),
    }


def lf_err_admin_required():
    try:
        return bool(current_user_is_admin() or session.get("admin_logged_in"))
    except Exception:
        return bool(session.get("admin_logged_in"))


def lf_admin_error_logs_view():
    if not lf_err_admin_required():
        return redirect(url_for("account_login", next=request.path))

    lf_err_ensure_error_events_table()

    status_filter = (request.args.get("status") or "").strip().lower()
    view_filter = (request.args.get("view") or "active").strip().lower()

    where_parts = []
    params = {}

    if view_filter == "dismissed":
        where_parts.append("dismissed_at IS NOT NULL")
    elif view_filter == "all":
        pass
    elif view_filter == "recent":
        if engine.dialect.name.startswith("postgres"):
            where_parts.append("created_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'")
        else:
            where_parts.append("created_at >= datetime('now', '-1 day')")
    else:
        view_filter = "active"
        where_parts.append("dismissed_at IS NULL")

    if status_filter in {"404", "500"}:
        where_parts.append("status_code = :status_code")
        params["status_code"] = int(status_filter)
    else:
        status_filter = ""

    where_sql = ""
    if where_parts:
        where_sql = "WHERE " + " AND ".join(where_parts)

    try:
        errors = lf_err_fetch_all(
            f"""
            SELECT
                id,
                status_code,
                path,
                method,
                referrer,
                user_agent,
                remote_addr,
                user_id,
                error_type,
                error_message,
                traceback_text,
                created_at,
                dismissed_at,
                dismissed_by,
                dismiss_note,
                geo_city,
                geo_region,
                geo_country,
                geo_label
            FROM error_events
            {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT 300
            """,
            params,
        )
    except Exception as exc:
        print(f"LF_ADMIN_ERROR_LOGS_FETCH_FAILED: {type(exc).__name__}: {exc}")
        errors = []

    return render_template(
        "admin_error_logs.html",
        errors=errors,
        summary=lf_err_recent_summary(),
        status_filter=status_filter,
        view_filter=view_filter,
    )


app.view_functions["admin_error_logs"] = lf_admin_error_logs_view


def lf_dismiss_error(error_id):
    if not lf_err_admin_required():
        return redirect(url_for("account_login", next="/admin/error-logs"))

    lf_err_ensure_error_events_table()

    note = request.form.get("dismiss_note", "").strip()
    admin_id = lf_err_current_user_id() or "admin-session"

    lf_err_execute(
        """
        UPDATE error_events
        SET dismissed_at = CURRENT_TIMESTAMP,
            dismissed_by = :dismissed_by,
            dismiss_note = :dismiss_note
        WHERE id = :error_id
        """,
        {
            "error_id": error_id,
            "dismissed_by": admin_id,
            "dismiss_note": note,
        },
    )

    return redirect(request.referrer or url_for("admin_error_logs"))


def lf_dismiss_visible_errors():
    if not lf_err_admin_required():
        return redirect(url_for("account_login", next="/admin/error-logs"))

    lf_err_ensure_error_events_table()

    ids = request.form.getlist("error_ids")
    note = request.form.get("dismiss_note", "").strip() or "Dismissed from current admin filter."
    admin_id = lf_err_current_user_id() or "admin-session"

    clean_ids = []
    for item in ids:
        try:
            clean_ids.append(int(item))
        except Exception:
            continue

    if clean_ids:
        placeholders = ", ".join([f":id_{idx}" for idx, _ in enumerate(clean_ids)])
        params = {
            f"id_{idx}": error_id
            for idx, error_id in enumerate(clean_ids)
        }
        params["dismissed_by"] = admin_id
        params["dismiss_note"] = note

        lf_err_execute(
            f"""
            UPDATE error_events
            SET dismissed_at = CURRENT_TIMESTAMP,
                dismissed_by = :dismissed_by,
                dismiss_note = :dismiss_note
            WHERE id IN ({placeholders})
              AND dismissed_at IS NULL
            """,
            params,
        )

    return redirect(request.referrer or url_for("admin_error_logs"))


def lf_test_error_logger():
    if not lf_err_admin_required():
        return redirect(url_for("account_login", next="/admin/error-logs"))

    lf_err_log_error_event(
        500,
        RuntimeError("Manual admin test error. This confirms error logging, plain-English translation, date formatting, and dismissal are connected."),
    )

    return redirect(url_for("admin_error_logs"))


if "lf_dismiss_error" not in app.view_functions:
    app.add_url_rule(
        "/admin/error-logs/<int:error_id>/dismiss",
        "lf_dismiss_error",
        lf_dismiss_error,
        methods=["POST"],
    )
else:
    app.view_functions["lf_dismiss_error"] = lf_dismiss_error

if "lf_dismiss_visible_errors" not in app.view_functions:
    app.add_url_rule(
        "/admin/error-logs/dismiss-visible",
        "lf_dismiss_visible_errors",
        lf_dismiss_visible_errors,
        methods=["POST"],
    )
else:
    app.view_functions["lf_dismiss_visible_errors"] = lf_dismiss_visible_errors

if "lf_test_error_logger" not in app.view_functions:
    app.add_url_rule(
        "/admin/error-logs/test",
        "lf_test_error_logger",
        lf_test_error_logger,
        methods=["POST"],
    )
else:
    app.view_functions["lf_test_error_logger"] = lf_test_error_logger


def lf_final_404(error):
    lf_err_log_error_event(404, error)
    try:
        return render_template("error_404.html"), 404
    except Exception:
        return "Page not found.", 404


def lf_final_500(error):
    original_error = getattr(error, "original_exception", None) or error
    lf_err_log_error_event(500, original_error)
    try:
        return render_template("error_500.html"), 500
    except Exception:
        return "The Ledger hit an internal error. Please try again shortly.", 500


app.register_error_handler(404, lf_final_404)
app.register_error_handler(500, lf_final_500)

print("LITEFEET ERROR TRANSLATOR + REAL FIXES PATCH active.")

# --- LITEFEET MUSIC REAL RECORDS + HOME TIMING PATCH ---
# Fixes /litefeet-music showing empty even when homepage has music records.
# Also times / and /litefeet-music requests in logs so home slowness is visible.

import time as _lf_music_time


def lf_music_fetch_all_safe(query, params=None):
    try:
        return fetch_all(query, params or {})
    except TypeError:
        return fetch_all(query)
    except Exception as exc:
        print(f"LF_MUSIC_FETCH_FAILED: {type(exc).__name__}: {exc}")
        return []


def lf_music_fetch_one_safe(query, params=None):
    rows = lf_music_fetch_all_safe(query, params or {})
    return rows[0] if rows else None


def lf_music_table_columns(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = lf_music_fetch_all_safe(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                """,
                {"table_name": table_name},
            )
            return {row.get("column_name") for row in rows}

        with engine.connect() as conn:
            rows = conn.execute(text(f"PRAGMA table_info({table_name})")).mappings().all()
        return {row.get("name") for row in rows}
    except Exception as exc:
        print(f"LF_MUSIC_COLUMN_LOOKUP_FAILED {table_name}: {type(exc).__name__}: {exc}")
        return set()


def lf_music_table_exists(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            row = lf_music_fetch_one_safe(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_name = :table_name
                LIMIT 1
                """,
                {"table_name": table_name},
            )
            return bool(row)

        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name LIMIT 1"),
                {"name": table_name},
            ).mappings().first()
        return bool(row)
    except Exception:
        return False


def lf_music_value(row, *keys):
    for key in keys:
        try:
            value = row.get(key)
        except Exception:
            value = None
        if value not in [None, ""]:
            return value
    return ""


def lf_music_records_query():
    if not lf_music_table_exists("media_items"):
        return []

    cols = lf_music_table_columns("media_items")
    if not cols:
        return []

    select_cols = []
    for col in [
        "id",
        "title",
        "artist",
        "producer",
        "media_type",
        "type",
        "category",
        "platform",
        "url",
        "link",
        "external_url",
        "description",
        "created_at",
        "release_date",
        "published_at",
    ]:
        if col in cols:
            select_cols.append(col)

    if not select_cols:
        select_cols = ["id"]

    searchable = [c for c in ["media_type", "type", "category", "title", "artist", "producer", "platform", "description"] if c in cols]

    where = ""
    params = {}

    # Broad match so the page does not hide records because one old patch used the wrong media_type.
    if searchable:
        clauses = []
        for idx, col in enumerate(searchable):
            clauses.append(f"LOWER(COALESCE(CAST({col} AS TEXT), '')) LIKE :term_music")
            clauses.append(f"LOWER(COALESCE(CAST({col} AS TEXT), '')) LIKE :term_release")
            clauses.append(f"LOWER(COALESCE(CAST({col} AS TEXT), '')) LIKE :term_track")
            clauses.append(f"LOWER(COALESCE(CAST({col} AS TEXT), '')) LIKE :term_beat")
        where = "WHERE " + " OR ".join(clauses)
        params = {
            "term_music": "%music%",
            "term_release": "%release%",
            "term_track": "%track%",
            "term_beat": "%beat%",
        }

    order_col = "created_at" if "created_at" in cols else "id"

    rows = lf_music_fetch_all_safe(
        f"""
        SELECT {", ".join(select_cols)}
        FROM media_items
        {where}
        ORDER BY {order_col} DESC
        LIMIT 200
        """,
        params,
    )

    # If broad music search still returns zero, show all media_items rather than an empty page.
    if not rows:
        rows = lf_music_fetch_all_safe(
            f"""
            SELECT {", ".join(select_cols)}
            FROM media_items
            ORDER BY {order_col} DESC
            LIMIT 200
            """,
            {},
        )

    records = []
    for row in rows:
        records.append({
            "id": lf_music_value(row, "id"),
            "title": lf_music_value(row, "title") or "Untitled music record",
            "artist": lf_music_value(row, "artist"),
            "producer": lf_music_value(row, "producer"),
            "media_type": lf_music_value(row, "media_type", "type", "category"),
            "platform": lf_music_value(row, "platform"),
            "url": lf_music_value(row, "url", "link", "external_url"),
            "description": lf_music_value(row, "description"),
            "created_at": lf_music_value(row, "release_date", "published_at", "created_at"),
        })

    return records


def litefeet_music_records_fixed():
    q = (request.args.get("q") or "").strip().lower()
    type_filter = (request.args.get("type") or "").strip().lower()
    platform_filter = (request.args.get("platform") or "").strip().lower()

    records = lf_music_records_query()

    if q:
        records = [
            record for record in records
            if q in " ".join([
                str(record.get("title", "")),
                str(record.get("artist", "")),
                str(record.get("producer", "")),
                str(record.get("description", "")),
            ]).lower()
        ]

    if type_filter and type_filter not in ["all", "all music"]:
        records = [
            record for record in records
            if type_filter in str(record.get("media_type", "")).lower()
        ]

    if platform_filter and platform_filter not in ["all", "all platforms"]:
        records = [
            record for record in records
            if platform_filter in str(record.get("platform", "")).lower()
        ]

    platforms = sorted({
        str(record.get("platform", "")).strip()
        for record in records
        if str(record.get("platform", "")).strip()
    })

    types = sorted({
        str(record.get("media_type", "")).strip()
        for record in records
        if str(record.get("media_type", "")).strip()
    })

    return render_template(
        "litefeet_music.html",
        music_records=records,
        records=records,
        media_items=records,
        releases=records,
        total_music_records=len(records),
        platforms=platforms,
        music_types=types,
        selected_q=q,
        selected_type=type_filter,
        selected_platform=platform_filter,
    )


try:
    for _rule in list(app.url_map.iter_rules()):
        if str(_rule) == "/litefeet-music":
            app.view_functions[_rule.endpoint] = litefeet_music_records_fixed
            print(f"LF_MUSIC_PAGE_OVERRIDE active for endpoint {_rule.endpoint}")
except Exception as exc:
    print(f"LF_MUSIC_PAGE_OVERRIDE_FAILED: {type(exc).__name__}: {exc}")


@app.before_request
def lf_route_timing_start():
    try:
        if request.path in ["/", "/litefeet-music"]:
            g._lf_route_started_at = _lf_music_time.perf_counter()
    except Exception:
        pass


@app.after_request
def lf_route_timing_end(response):
    try:
        started = getattr(g, "_lf_route_started_at", None)
        if started is not None:
            elapsed_ms = int((_lf_music_time.perf_counter() - started) * 1000)
            print(f"LF_ROUTE_TIMING path={request.path} status={response.status_code} elapsed_ms={elapsed_ms}")
    except Exception:
        pass
    return response



# --- FINAL FIX: LiteFeet Music uses same published music source as homepage ---
# Home already shows music from media_items where media_type='music_release' and status='Published'.
# This final override makes /litefeet-music use that same source instead of older stacked overrides.

def litefeet_music_same_source_as_home():
    q = (request.args.get("q") or "").strip().lower()
    selected_platform = (request.args.get("platform") or "all").strip()
    selected_type = (request.args.get("type") or "all").strip()

    try:
        records = fetch_all(
            """
            SELECT *
            FROM media_items
            WHERE media_type = 'music_release'
              AND status = 'Published'
            ORDER BY
                CASE
                    WHEN release_date IS NULL OR release_date = '' THEN created_at
                    ELSE release_date
                END DESC,
                created_at DESC,
                id DESC
            LIMIT 800
            """,
            {},
        ) or []
    except Exception as exc:
        print(f"FINAL_LITEFEET_MUSIC_SOURCE_FAILED: {type(exc).__name__}: {exc}")
        records = []

    rows = []
    platforms = []
    types = []

    for row in records:
        item = dict(row)

        title = str(item.get("title") or "").lower()
        artist = str(item.get("artist_or_creator") or item.get("artist") or item.get("artist_name") or "").lower()
        producer = str(item.get("producer_name") or item.get("producer") or "").lower()
        description = str(item.get("description") or "").lower()
        platform = str(item.get("platform") or "").strip()
        media_type = str(item.get("media_type") or "music_release").strip()

        if platform and platform not in platforms:
            platforms.append(platform)

        if media_type and media_type not in types:
            types.append(media_type)

        if selected_platform.lower() not in {"", "all", "all platforms"}:
            if platform.lower() != selected_platform.lower():
                continue

        if selected_type.lower() not in {"", "all", "all music"}:
            if media_type.lower() != selected_type.lower():
                continue

        if q and q not in title and q not in artist and q not in producer and q not in description:
            continue

        item["artist"] = item.get("artist") or item.get("artist_or_creator") or item.get("artist_name") or ""
        item["producer"] = item.get("producer") or item.get("producer_name") or ""
        item["media_type"] = media_type
        item["created_at"] = item.get("release_date") or item.get("created_at") or ""
        item["url"] = item.get("url") or item.get("link") or item.get("external_url") or ""

        rows.append(item)

    return render_template(
        "litefeet_music.html",
        music_records=rows,
        records=rows,
        media_items=rows,
        releases=rows,
        latest_music_releases=rows,
        release_radar=rows[:12],
        total_music_records=len(rows),
        platforms=platforms,
        music_types=types,
        selected_q=request.args.get("q", ""),
        selected_type=selected_type,
        selected_platform=selected_platform,
    )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music":
            app.view_functions[rule.endpoint] = litefeet_music_same_source_as_home
            print(f"FINAL /litefeet-music uses same source as homepage: {rule.endpoint}")
except Exception as exc:
    print(f"FINAL /litefeet-music homepage-source override failed: {type(exc).__name__}: {exc}")

# --- FINAL FIX: LiteFeet Music public play/reaction stats ---
# Shows play counts and reaction stats publicly, while still requiring login to submit reactions.

def litefeet_music_public_stats_source():
    q = (request.args.get("q") or "").strip().lower()
    selected_platform = (request.args.get("platform") or "all").strip()
    selected_type = (request.args.get("type") or "all").strip()

    try:
        ensure_media_items_table()
    except Exception as exc:
        print(f"LF_MUSIC_PUBLIC_STATS ensure_media_items_table skipped: {type(exc).__name__}: {exc}")

    try:
        ensure_music_play_count_columns()
    except Exception as exc:
        print(f"LF_MUSIC_PUBLIC_STATS ensure_music_play_count_columns skipped: {type(exc).__name__}: {exc}")

    try:
        ensure_music_feedback_table()
    except Exception as exc:
        print(f"LF_MUSIC_PUBLIC_STATS ensure_music_feedback_table skipped: {type(exc).__name__}: {exc}")

    try:
        records = fetch_all(
            """
            SELECT
                m.*,
                COALESCE(f.feedback_count, 0) AS feedback_count,
                COALESCE(f.avg_rating, 0) AS avg_rating,
                COALESCE(f.would_lab_count, 0) AS would_lab_count,
                COALESCE(f.would_battle_count, 0) AS would_battle_count,
                COALESCE(f.would_shoot_video_count, 0) AS would_shoot_video_count
            FROM media_items m
            LEFT JOIN (
                SELECT
                    media_item_id,
                    COUNT(*) AS feedback_count,
                    AVG(rating) AS avg_rating,
                    SUM(CASE WHEN would_lab = 1 THEN 1 ELSE 0 END) AS would_lab_count,
                    SUM(CASE WHEN would_battle = 1 THEN 1 ELSE 0 END) AS would_battle_count,
                    SUM(CASE WHEN would_shoot_video = 1 THEN 1 ELSE 0 END) AS would_shoot_video_count
                FROM music_feedback
                GROUP BY media_item_id
            ) f ON f.media_item_id = m.id
            WHERE m.media_type = 'music_release'
              AND m.status = 'Published'
            ORDER BY
                CASE
                    WHEN m.release_date IS NULL OR m.release_date = '' THEN m.created_at
                    ELSE m.release_date
                END DESC,
                m.created_at DESC,
                m.id DESC
            LIMIT 800
            """,
            {},
        ) or []
    except Exception as exc:
        print(f"FINAL_LITEFEET_MUSIC_PUBLIC_STATS_FAILED: {type(exc).__name__}: {exc}")
        records = []

    rows = []
    platforms = []
    types = []

    for row in records:
        item = dict(row)

        title = str(item.get("title") or "").lower()
        artist = str(item.get("artist_or_creator") or item.get("artist") or item.get("artist_name") or "").lower()
        producer = str(item.get("producer_name") or item.get("producer") or "").lower()
        description = str(item.get("description") or "").lower()
        platform = str(item.get("platform") or "").strip()
        media_type = str(item.get("media_type") or "music_release").strip()

        if platform and platform not in platforms:
            platforms.append(platform)

        if media_type and media_type not in types:
            types.append(media_type)

        if selected_platform.lower() not in {"", "all", "all platforms"}:
            if platform.lower() != selected_platform.lower():
                continue

        if selected_type.lower() not in {"", "all", "all music"}:
            if media_type.lower() != selected_type.lower():
                continue

        if q and q not in title and q not in artist and q not in producer and q not in description:
            continue

        item["artist"] = item.get("artist") or item.get("artist_or_creator") or item.get("artist_name") or ""
        item["producer"] = item.get("producer") or item.get("producer_name") or ""
        item["media_type"] = media_type
        item["created_at"] = item.get("release_date") or item.get("created_at") or ""
        item["url"] = item.get("playable_url") or item.get("url") or item.get("link") or item.get("external_url") or ""
        item["play_count"] = item.get("play_count") or 0
        item["feedback_count"] = item.get("feedback_count") or 0
        item["avg_rating"] = item.get("avg_rating") or 0
        item["would_lab_count"] = item.get("would_lab_count") or 0
        item["would_battle_count"] = item.get("would_battle_count") or 0
        item["would_shoot_video_count"] = item.get("would_shoot_video_count") or 0

        rows.append(item)

    return render_template(
        "litefeet_music.html",
        music_records=rows,
        records=rows,
        media_items=rows,
        releases=rows,
        latest_music_releases=rows,
        release_radar=rows[:12],
        total_music_records=len(rows),
        platforms=platforms,
        music_types=types,
        selected_q=request.args.get("q", ""),
        selected_type=selected_type,
        selected_platform=selected_platform,
    )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music":
            app.view_functions[rule.endpoint] = litefeet_music_public_stats_source
            print(f"FINAL /litefeet-music public stats source active: {rule.endpoint}")
except Exception as exc:
    print(f"FINAL /litefeet-music public stats override failed: {type(exc).__name__}: {exc}")

# --- FINAL PEOPLE DIRECTORY FILTERS STATS PATCH ---
# Public People & Teams directory:
# - scrollable table showing about 10 rows
# - filters by team, borough/scene, and multi-role tags
# - default sort by most recently accessed profile
# - optional name A-Z / Z-A sorting
# - profile view stats and battle stats shown as details, not sortable stats

import re as _people_dir_re
from datetime import datetime as _people_dir_datetime

try:
    from sqlalchemy import text as _people_dir_text
except Exception:
    _people_dir_text = text


def people_dir_execute(query, params=None):
    try:
        return execute_query(query, params or {})
    except TypeError:
        return execute_query(query)


def people_dir_fetch_all(query, params=None):
    try:
        return fetch_all(query, params or {})
    except TypeError:
        return fetch_all(query)
    except Exception as exc:
        print(f"PEOPLE_DIR_FETCH_FAILED: {type(exc).__name__}: {exc}")
        return []


def people_dir_table_exists(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = people_dir_fetch_all(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_name = :table_name
                LIMIT 1
                """,
                {"table_name": table_name},
            )
            return bool(rows)

        with engine.connect() as conn:
            row = conn.execute(
                _people_dir_text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name LIMIT 1"),
                {"name": table_name},
            ).mappings().first()
            return bool(row)
    except Exception:
        return False


def people_dir_columns(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = people_dir_fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                """,
                {"table_name": table_name},
            )
            return {row.get("column_name") for row in rows}

        with engine.connect() as conn:
            rows = conn.execute(_people_dir_text(f"PRAGMA table_info({table_name})")).mappings().all()
            return {row.get("name") for row in rows}
    except Exception as exc:
        print(f"PEOPLE_DIR_COLUMNS_FAILED {table_name}: {type(exc).__name__}: {exc}")
        return set()


def people_dir_ensure_profile_views_table():
    try:
        if engine.dialect.name.startswith("postgres"):
            people_dir_execute("""
                CREATE TABLE IF NOT EXISTS profile_views (
                    id SERIAL PRIMARY KEY,
                    profile_id INTEGER,
                    profile_slug TEXT,
                    profile_name TEXT,
                    path TEXT,
                    user_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        else:
            people_dir_execute("""
                CREATE TABLE IF NOT EXISTS profile_views (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER,
                    profile_slug TEXT,
                    profile_name TEXT,
                    path TEXT,
                    user_id TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

        people_dir_execute("CREATE INDEX IF NOT EXISTS idx_profile_views_profile_id ON profile_views (profile_id)")
        people_dir_execute("CREATE INDEX IF NOT EXISTS idx_profile_views_created_at ON profile_views (created_at)")
        return True
    except Exception as exc:
        print(f"PEOPLE_DIR_PROFILE_VIEWS_SETUP_FAILED: {type(exc).__name__}: {exc}")
        return False


def people_dir_slugify(value):
    value = (value or "").lower().strip()
    value = _people_dir_re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-")


def people_dir_split_roles(value):
    raw = value or ""
    parts = _people_dir_re.split(r"[,;/|]+", raw)
    out = []

    for part in parts:
        role = part.strip()
        if role and role.lower() not in {existing.lower() for existing in out}:
            out.append(role)

    return out


def people_dir_profile_url(profile):
    profile_id = profile.get("id")
    name = profile.get("dance_name") or profile.get("real_name") or profile.get("name") or ""
    slug = profile.get("slug") or profile.get("profile_slug") or people_dir_slugify(name)

    if slug:
        return f"/people/dancers/{slug}"
    if profile_id:
        return f"/dancers/{profile_id}"

    return "/people/dancers"


def people_dir_current_user_id():
    try:
        user = current_user()
        if user:
            return str(user.get("id") or "")
    except Exception:
        pass

    try:
        return str(session.get("user_id") or session.get("account_user_id") or "")
    except Exception:
        return ""


def people_dir_find_profile_from_path(path):
    path = path or ""

    if not any(path.startswith(prefix) for prefix in ["/people/dancers/", "/dancers/"]):
        return None

    if path.rstrip("/") in {"/people/dancers", "/dancers"}:
        return None

    key = path.rstrip("/").split("/")[-1].strip()
    if not key:
        return None

    cols = people_dir_columns("dancer_profiles")
    if not cols:
        return None

    if key.isdigit() and "id" in cols:
        rows = people_dir_fetch_all(
            "SELECT * FROM dancer_profiles WHERE id = :id LIMIT 1",
            {"id": int(key)},
        )
        return rows[0] if rows else None

    checks = []
    params = {"key": key, "key_lower": key.lower()}

    if "slug" in cols:
        checks.append("LOWER(slug) = :key_lower")
    if "profile_slug" in cols:
        checks.append("LOWER(profile_slug) = :key_lower")
    if "dance_name" in cols:
        checks.append("LOWER(REPLACE(dance_name, ' ', '-')) = :key_lower")
        checks.append("LOWER(dance_name) = LOWER(REPLACE(:key, '-', ' '))")
    if "real_name" in cols:
        checks.append("LOWER(REPLACE(real_name, ' ', '-')) = :key_lower")
        checks.append("LOWER(real_name) = LOWER(REPLACE(:key, '-', ' '))")
    if "name" in cols:
        checks.append("LOWER(REPLACE(name, ' ', '-')) = :key_lower")
        checks.append("LOWER(name) = LOWER(REPLACE(:key, '-', ' '))")

    if not checks:
        return None

    rows = people_dir_fetch_all(
        f"""
        SELECT *
        FROM dancer_profiles
        WHERE {" OR ".join(checks)}
        LIMIT 1
        """,
        params,
    )
    return rows[0] if rows else None


@app.before_request
def people_dir_track_profile_access():
    try:
        if request.method != "GET":
            return None

        profile = people_dir_find_profile_from_path(request.path)
        if not profile:
            return None

        people_dir_ensure_profile_views_table()

        profile_name = profile.get("dance_name") or profile.get("real_name") or profile.get("name") or ""
        profile_slug = profile.get("slug") or profile.get("profile_slug") or people_dir_slugify(profile_name)

        people_dir_execute(
            """
            INSERT INTO profile_views (
                profile_id,
                profile_slug,
                profile_name,
                path,
                user_id,
                created_at
            )
            VALUES (
                :profile_id,
                :profile_slug,
                :profile_name,
                :path,
                :user_id,
                CURRENT_TIMESTAMP
            )
            """,
            {
                "profile_id": profile.get("id"),
                "profile_slug": profile_slug,
                "profile_name": profile_name,
                "path": request.path,
                "user_id": people_dir_current_user_id(),
            },
        )
    except Exception as exc:
        print(f"PEOPLE_DIR_PROFILE_ACCESS_TRACK_SKIPPED: {type(exc).__name__}: {exc}")

    return None


def people_dir_profile_view_stats():
    stats = {}

    try:
        people_dir_ensure_profile_views_table()

        if engine.dialect.name.startswith("postgres"):
            recent_where = "created_at >= CURRENT_TIMESTAMP - INTERVAL '7 days'"
        else:
            recent_where = "created_at >= datetime('now', '-7 days')"

        total_rows = people_dir_fetch_all("""
            SELECT
                profile_id,
                COUNT(*) AS total_views,
                MAX(created_at) AS last_accessed_at
            FROM profile_views
            WHERE profile_id IS NOT NULL
            GROUP BY profile_id
        """)

        recent_rows = people_dir_fetch_all(f"""
            SELECT
                profile_id,
                COUNT(*) AS views_7d
            FROM profile_views
            WHERE profile_id IS NOT NULL
              AND {recent_where}
            GROUP BY profile_id
        """)

        for row in total_rows:
            pid = row.get("profile_id")
            stats[pid] = {
                "total_views": row.get("total_views") or 0,
                "views_7d": 0,
                "last_accessed_at": row.get("last_accessed_at") or "",
            }

        for row in recent_rows:
            pid = row.get("profile_id")
            stats.setdefault(pid, {"total_views": 0, "views_7d": 0, "last_accessed_at": ""})
            stats[pid]["views_7d"] = row.get("views_7d") or 0

    except Exception as exc:
        print(f"PEOPLE_DIR_PROFILE_VIEW_STATS_FAILED: {type(exc).__name__}: {exc}")

    return stats


def people_dir_battle_stats_for_profiles(profiles):
    stats = {}

    for profile in profiles:
        stats[profile.get("id")] = {
            "battle_total": 0,
            "battle_wins": 0,
            "battle_losses": 0,
        }

    try:
        if not people_dir_table_exists("battle_records"):
            return stats

        cols = people_dir_columns("battle_records")
        rows = people_dir_fetch_all("SELECT * FROM battle_records LIMIT 5000")

        participant_cols = [
            col for col in cols
            if any(term in col.lower() for term in ["dancer", "participant", "competitor", "opponent", "challenger", "player", "name"])
        ]

        winner_cols = [
            col for col in cols
            if "winner" in col.lower() or col.lower() in {"win", "won_by"}
        ]

        loser_cols = [
            col for col in cols
            if "loser" in col.lower()
        ]

        for profile in profiles:
            pid = profile.get("id")
            names = [
                profile.get("dance_name"),
                profile.get("real_name"),
                profile.get("name"),
            ]
            names = [str(name).strip().lower() for name in names if str(name or "").strip()]

            total = 0
            wins = 0
            losses = 0

            for row in rows:
                participant_text = " ".join(str(row.get(col) or "").lower() for col in participant_cols)
                winner_text = " ".join(str(row.get(col) or "").lower() for col in winner_cols)
                loser_text = " ".join(str(row.get(col) or "").lower() for col in loser_cols)

                appears = any(name in participant_text for name in names)
                won = any(name in winner_text for name in names)
                lost = any(name in loser_text for name in names)

                if appears or won or lost:
                    total += 1
                if won:
                    wins += 1
                if lost:
                    losses += 1

            stats[pid] = {
                "battle_total": total,
                "battle_wins": wins,
                "battle_losses": losses,
            }

    except Exception as exc:
        print(f"PEOPLE_DIR_BATTLE_STATS_FAILED: {type(exc).__name__}: {exc}")

    return stats


def people_dancers_directory_final():
    try:
        ensure_person_role_columns()
    except Exception:
        pass

    try:
        ensure_profile_slug_column()
    except Exception:
        pass

    people_dir_ensure_profile_views_table()

    selected_sort = (request.args.get("sort") or "recent").strip().lower()
    selected_team = (request.args.get("team") or "all").strip()
    selected_borough = (request.args.get("borough") or "all").strip()
    selected_role = (request.args.get("role") or "all").strip()

    profiles = people_dir_fetch_all(
        """
        SELECT *
        FROM dancer_profiles
        WHERE status IN (
            'Approved',
            'Verified',
            'Community Supported',
            'Needs Verification',
            'Ghost Profile',
            'Active'
        )
        ORDER BY lower(COALESCE(dance_name, real_name, '')) ASC
        LIMIT 1000
        """
    )

    profiles = [dict(row) for row in profiles]
    view_stats = people_dir_profile_view_stats()
    battle_stats = people_dir_battle_stats_for_profiles(profiles)

    teams = []
    boroughs = []
    roles = []

    for profile in profiles:
        pid = profile.get("id")

        display_name = profile.get("dance_name") or profile.get("real_name") or profile.get("name") or "Unnamed profile"
        team = (profile.get("team_affiliation") or profile.get("team_name") or "").strip()
        borough = (profile.get("borough_scene") or profile.get("borough") or profile.get("scene") or "").strip()

        raw_roles = profile.get("role_tags") or profile.get("role") or "Dancer"
        role_list = people_dir_split_roles(raw_roles) or ["Dancer"]

        pviews = view_stats.get(pid, {"total_views": 0, "views_7d": 0, "last_accessed_at": ""})
        bstats = battle_stats.get(pid, {"battle_total": 0, "battle_wins": 0, "battle_losses": 0})

        profile["display_name"] = display_name
        profile["display_team"] = team
        profile["display_borough"] = borough
        profile["role_list"] = role_list
        profile["display_roles"] = ", ".join(role_list)
        profile["display_status"] = profile.get("activity_status") or profile.get("status") or "Unknown"
        profile["profile_url"] = people_dir_profile_url(profile)
        profile["views_7d"] = pviews.get("views_7d") or 0
        profile["total_views"] = pviews.get("total_views") or 0
        profile["last_accessed_at"] = pviews.get("last_accessed_at") or ""
        profile["battle_total"] = bstats.get("battle_total") or 0
        profile["battle_wins"] = bstats.get("battle_wins") or 0
        profile["battle_losses"] = bstats.get("battle_losses") or 0

        if team and team not in teams:
            teams.append(team)
        if borough and borough not in boroughs:
            boroughs.append(borough)
        for role in role_list:
            if role and role not in roles:
                roles.append(role)

    filtered = []

    for profile in profiles:
        if selected_team.lower() != "all" and (profile.get("display_team") or "").lower() != selected_team.lower():
            continue

        if selected_borough.lower() != "all" and (profile.get("display_borough") or "").lower() != selected_borough.lower():
            continue

        if selected_role.lower() != "all":
            if not any(role.lower() == selected_role.lower() for role in profile.get("role_list", [])):
                continue

        filtered.append(profile)

    if selected_sort == "az":
        filtered.sort(key=lambda profile: (profile.get("display_name") or "").lower())
    elif selected_sort == "za":
        filtered.sort(key=lambda profile: (profile.get("display_name") or "").lower(), reverse=True)
    else:
        selected_sort = "recent"
        filtered.sort(
            key=lambda profile: (
                1 if profile.get("last_accessed_at") else 0,
                str(profile.get("last_accessed_at") or ""),
                int(profile.get("total_views") or 0),
                (profile.get("display_name") or "").lower(),
            ),
            reverse=True,
        )

    return render_template(
        "people_dancers_directory.html",
        profiles=filtered,
        total_profiles=len(profiles),
        filtered_count=len(filtered),
        teams=sorted(teams, key=lambda x: x.lower()),
        boroughs=sorted(boroughs, key=lambda x: x.lower()),
        roles=sorted(roles, key=lambda x: x.lower()),
        selected_sort=selected_sort,
        selected_team=selected_team,
        selected_borough=selected_borough,
        selected_role=selected_role,
    )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) in {"/people/dancers", "/dancers"}:
            app.view_functions[rule.endpoint] = people_dancers_directory_final
            print(f"FINAL people directory override active: {rule.rule} -> {rule.endpoint}")
except Exception as exc:
    print(f"FINAL people directory override failed: {type(exc).__name__}: {exc}")

# --- PEOPLE TEAMS TABLE FIX PATCH ---
# People & Teams:
# - A-Z default
# - Name header toggles A-Z/Z-A
# - no explanatory "showing/default view" text above table
# - activity range: 7d / 30d / 1y / custom
# - profile activity rows: profile views, comments, flowers
# - summary directly under table

import re as _pt_re
from datetime import datetime as _pt_datetime, timedelta as _pt_timedelta, timezone as _pt_timezone
from urllib.parse import urlencode as _pt_urlencode

try:
    from sqlalchemy import text as _pt_text
except Exception:
    _pt_text = text


def pt_fetch_all(query, params=None):
    try:
        return fetch_all(query, params or {})
    except TypeError:
        return fetch_all(query)
    except Exception as exc:
        print(f"PT_FETCH_ALL_FAILED: {type(exc).__name__}: {exc}")
        return []


def pt_table_exists(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = pt_fetch_all(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_name = :table_name
                LIMIT 1
                """,
                {"table_name": table_name},
            )
            return bool(rows)

        with engine.connect() as conn:
            row = conn.execute(
                _pt_text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name LIMIT 1"),
                {"name": table_name},
            ).mappings().first()
            return bool(row)
    except Exception:
        return False


def pt_columns(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = pt_fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                """,
                {"table_name": table_name},
            )
            return {row.get("column_name") for row in rows}

        with engine.connect() as conn:
            rows = conn.execute(_pt_text(f"PRAGMA table_info({table_name})")).mappings().all()
            return {row.get("name") for row in rows}
    except Exception as exc:
        print(f"PT_COLUMNS_FAILED {table_name}: {type(exc).__name__}: {exc}")
        return set()


def pt_int(value):
    try:
        return int(value or 0)
    except Exception:
        return 0


def pt_norm(value):
    value = "" if value is None else str(value)
    value = value.lower().strip()
    value = _pt_re.sub(r"[^a-z0-9]+", " ", value)
    return _pt_re.sub(r"\s+", " ", value).strip()


def pt_parse_date(value):
    if not value:
        return None

    raw = str(value).strip()

    try:
        normalized = raw.replace("Z", "+00:00")
        if " " in normalized and "T" not in normalized:
            normalized = normalized.replace(" ", "T", 1)
        dt = _pt_datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_pt_timezone.utc)
        return dt.astimezone(_pt_timezone.utc)
    except Exception:
        pass

    for fmt in ["%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y"]:
        try:
            return _pt_datetime.strptime(raw[:19], fmt).replace(tzinfo=_pt_timezone.utc)
        except Exception:
            continue

    return None


def pt_activity_range():
    selected = (request.args.get("activity_range") or "7d").strip().lower()
    now = _pt_datetime.now(_pt_timezone.utc)

    custom_start = (request.args.get("start") or "").strip()
    custom_end = (request.args.get("end") or "").strip()

    if selected == "30d":
        return "30d", "Last 30 days", now - _pt_timedelta(days=30), now, custom_start, custom_end

    if selected in {"1y", "year"}:
        return "1y", "Last 1 year", now - _pt_timedelta(days=365), now, custom_start, custom_end

    if selected == "custom":
        start_dt = pt_parse_date(custom_start)
        end_dt = pt_parse_date(custom_end)

        if start_dt and not end_dt:
            end_dt = now
        if end_dt:
            end_dt = end_dt + _pt_timedelta(days=1)

        if start_dt:
            return "custom", "Custom range", start_dt, end_dt or now, custom_start, custom_end

    return "7d", "Last 7 days", now - _pt_timedelta(days=7), now, custom_start, custom_end


def pt_in_window(value, start_dt, end_dt):
    dt = pt_parse_date(value)
    if not dt:
        return False
    if start_dt and dt < start_dt:
        return False
    if end_dt and dt > end_dt:
        return False
    return True


def pt_split_roles(value):
    parts = _pt_re.split(r"[,;/|]+", value or "")
    roles = []

    for part in parts:
        role = part.strip()
        if role and role.lower() not in {existing.lower() for existing in roles}:
            roles.append(role)

    return roles


def pt_profile_url(profile):
    name = profile.get("dance_name") or profile.get("real_name") or profile.get("name") or ""
    slug = profile.get("slug") or profile.get("profile_slug") or ""

    if not slug:
        slug = _pt_re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")

    if slug:
        return f"/people/dancers/{slug}"

    if profile.get("id"):
        return f"/dancers/{profile.get('id')}"

    return "/people/dancers"


def pt_match_profile(row, cols, profile):
    pid = profile.get("id")

    for id_col in ["profile_id", "dancer_profile_id", "dancer_id", "person_id", "recipient_profile_id"]:
        if id_col in cols and row.get(id_col) not in [None, ""]:
            try:
                if int(row.get(id_col)) == int(pid):
                    return True
            except Exception:
                pass

    names = [
        profile.get("dance_name"),
        profile.get("real_name"),
        profile.get("name"),
        profile.get("slug"),
        profile.get("profile_slug"),
    ]
    names = [pt_norm(name) for name in names if str(name or "").strip()]

    text_cols = [
        "profile_slug",
        "slug",
        "profile_name",
        "dancer_name",
        "name",
        "recipient_name",
        "comment_for",
        "target_name",
    ]

    row_text = pt_norm(" ".join(str(row.get(col) or "") for col in text_cols if col in cols))

    return bool(row_text and any(name and name in row_text for name in names))


def pt_count_activity_table(table_name, profiles, start_dt, end_dt):
    counts = {profile.get("id"): 0 for profile in profiles}

    if not pt_table_exists(table_name):
        return counts

    try:
        cols = pt_columns(table_name)
        rows = pt_fetch_all(f"SELECT * FROM {table_name} LIMIT 50000")

        date_cols = [
            col for col in [
                "created_at",
                "updated_at",
                "submitted_at",
                "timestamp",
                "date",
                "flowered_at",
                "commented_at",
                "viewed_at",
            ]
            if col in cols
        ]

        for row in rows:
            if date_cols:
                if not any(pt_in_window(row.get(col), start_dt, end_dt) for col in date_cols):
                    continue

            for profile in profiles:
                if pt_match_profile(row, cols, profile):
                    counts[profile.get("id")] += 1
                    break

    except Exception as exc:
        print(f"PT_ACTIVITY_COUNT_FAILED {table_name}: {type(exc).__name__}: {exc}")

    return counts


def pt_claimed_profiles_count():
    if not pt_table_exists("profile_claims"):
        return 0

    try:
        cols = pt_columns("profile_claims")
        rows = pt_fetch_all("SELECT * FROM profile_claims LIMIT 50000")
        claimed = set()
        good_statuses = {"approved", "accepted", "active", "claimed", "verified", "owner"}

        for row in rows:
            status = ""

            for col in ["status", "claim_status", "review_status"]:
                if col in cols and row.get(col):
                    status = str(row.get(col)).strip().lower()
                    break

            if status and status not in good_statuses:
                continue

            for col in ["profile_id", "dancer_profile_id", "dancer_id"]:
                if col in cols and row.get(col) not in [None, ""]:
                    claimed.add(str(row.get(col)))
                    break

        return len(claimed)
    except Exception as exc:
        print(f"PT_CLAIMED_COUNT_FAILED: {type(exc).__name__}: {exc}")
        return 0


def pt_battle_stats(profiles):
    stats = {
        profile.get("id"): {
            "battle_total": 0,
            "battle_wins": 0,
            "battle_losses": 0,
        }
        for profile in profiles
    }

    if not pt_table_exists("battle_records"):
        return stats

    try:
        cols = pt_columns("battle_records")
        rows = pt_fetch_all("SELECT * FROM battle_records LIMIT 10000")

        participant_cols = [
            col for col in cols
            if any(term in col.lower() for term in [
                "dancer",
                "participant",
                "competitor",
                "opponent",
                "challenger",
                "player",
                "name",
            ])
        ]

        winner_cols = [col for col in cols if "winner" in col.lower() or col.lower() in {"win", "won_by"}]
        loser_cols = [col for col in cols if "loser" in col.lower()]

        for profile in profiles:
            pid = profile.get("id")
            names = [
                pt_norm(profile.get("dance_name")),
                pt_norm(profile.get("real_name")),
                pt_norm(profile.get("name")),
            ]
            names = [name for name in names if name]

            total = 0
            wins = 0
            losses = 0

            for row in rows:
                participant_text = pt_norm(" ".join(str(row.get(col) or "") for col in participant_cols))
                winner_text = pt_norm(" ".join(str(row.get(col) or "") for col in winner_cols))
                loser_text = pt_norm(" ".join(str(row.get(col) or "") for col in loser_cols))

                appears = any(name in participant_text for name in names)
                won = any(name in winner_text for name in names)
                lost = any(name in loser_text for name in names)

                if appears or won or lost:
                    total += 1
                if won:
                    wins += 1
                if lost:
                    losses += 1

            stats[pid] = {
                "battle_total": total,
                "battle_wins": wins,
                "battle_losses": losses,
            }

    except Exception as exc:
        print(f"PT_BATTLE_STATS_FAILED: {type(exc).__name__}: {exc}")

    return stats


def people_teams_table_fix_page():
    selected_sort = (request.args.get("sort") or "az").strip().lower()
    selected_team = (request.args.get("team") or "all").strip()
    selected_borough = (request.args.get("borough") or "all").strip()
    selected_role = (request.args.get("role") or "all").strip()

    selected_range, activity_label, start_dt, end_dt, custom_start, custom_end = pt_activity_range()

    profiles = [dict(row) for row in pt_fetch_all("SELECT * FROM dancer_profiles LIMIT 2000")]

    allowed_statuses = {
        "approved",
        "verified",
        "community supported",
        "needs verification",
        "ghost profile",
        "active",
        "",
    }

    profiles = [
        profile for profile in profiles
        if str(profile.get("status") or "").strip().lower() in allowed_statuses
    ]

    profile_views = pt_count_activity_table("profile_views", profiles, start_dt, end_dt)
    comments = pt_count_activity_table("community_perspectives", profiles, start_dt, end_dt)
    flowers = pt_count_activity_table("dancer_flowers", profiles, start_dt, end_dt)
    battles = pt_battle_stats(profiles)

    teams = []
    boroughs = []
    roles = []

    for profile in profiles:
        pid = profile.get("id")

        display_name = profile.get("dance_name") or profile.get("real_name") or profile.get("name") or "Unnamed profile"
        team = (profile.get("team_affiliation") or profile.get("team_name") or "").strip()
        borough = (profile.get("borough_scene") or profile.get("borough") or profile.get("scene") or "").strip()
        role_list = pt_split_roles(profile.get("role_tags") or profile.get("role") or "Dancer") or ["Dancer"]
        battle = battles.get(pid, {})

        profile["display_name"] = display_name
        profile["display_team"] = team
        profile["display_borough"] = borough
        profile["role_list"] = role_list
        profile["profile_url"] = pt_profile_url(profile)
        profile["display_status"] = profile.get("activity_status") or profile.get("status") or "Active"

        profile["activity_views"] = pt_int(profile_views.get(pid))
        profile["activity_comments"] = pt_int(comments.get(pid))
        profile["activity_flowers"] = pt_int(flowers.get(pid))

        profile["battle_total"] = pt_int(battle.get("battle_total"))
        profile["battle_wins"] = pt_int(battle.get("battle_wins"))
        profile["battle_losses"] = pt_int(battle.get("battle_losses"))

        if team and team not in teams:
            teams.append(team)

        if borough and borough not in boroughs:
            boroughs.append(borough)

        for role in role_list:
            if role and role not in roles:
                roles.append(role)

    filtered = []

    for profile in profiles:
        if selected_team.lower() != "all" and (profile.get("display_team") or "").lower() != selected_team.lower():
            continue

        if selected_borough.lower() != "all" and (profile.get("display_borough") or "").lower() != selected_borough.lower():
            continue

        if selected_role.lower() != "all":
            if not any(role.lower() == selected_role.lower() for role in profile.get("role_list", [])):
                continue

        filtered.append(profile)

    if selected_sort == "za":
        filtered.sort(key=lambda profile: (profile.get("display_name") or "").lower(), reverse=True)
    elif selected_sort == "recent":
        filtered.sort(
            key=lambda profile: (
                pt_int(profile.get("activity_views")),
                pt_int(profile.get("activity_comments")),
                pt_int(profile.get("activity_flowers")),
                (profile.get("display_name") or "").lower(),
            ),
            reverse=True,
        )
    else:
        selected_sort = "az"
        filtered.sort(key=lambda profile: (profile.get("display_name") or "").lower())

    params = {
        "team": selected_team,
        "borough": selected_borough,
        "role": selected_role,
        "activity_range": selected_range,
    }

    if custom_start:
        params["start"] = custom_start

    if custom_end:
        params["end"] = custom_end

    name_sort_url = "/people/dancers?" + _pt_urlencode({
        **params,
        "sort": "za" if selected_sort == "az" else "az",
    })

    return render_template(
        "people_dancers_directory.html",
        profiles=filtered,
        total_profiles=len(profiles),
        claimed_profiles=pt_claimed_profiles_count(),
        teams=sorted(teams, key=lambda value: value.lower()),
        boroughs=sorted(boroughs, key=lambda value: value.lower()),
        roles=sorted(roles, key=lambda value: value.lower()),
        selected_sort=selected_sort,
        selected_team=selected_team,
        selected_borough=selected_borough,
        selected_role=selected_role,
        selected_activity_range=selected_range,
        activity_label=activity_label,
        custom_start=custom_start,
        custom_end=custom_end,
        name_sort_url=name_sort_url,
    )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) in {"/people/dancers", "/dancers"}:
            app.view_functions[rule.endpoint] = people_teams_table_fix_page
            print(f"PEOPLE TEAMS TABLE FIX active: {rule.rule} -> {rule.endpoint}")
except Exception as exc:
    print(f"PEOPLE TEAMS TABLE FIX failed: {type(exc).__name__}: {exc}")

# --- MUSIC DUPLICATE FLAG REPORT PATCH ---
# LiteFeet Music:
# - keeps duplicate DB records separate
# - detects duplicate-looking rows
# - flags possible duplicates
# - lets users report duplicates
# - stores reports for review
# - keeps long titles/descriptions wrapped in the table

import re as _md_re
from urllib.parse import urlparse as _md_urlparse, parse_qs as _md_parse_qs

try:
    from sqlalchemy import text as _md_text
except Exception:
    _md_text = text


def md_execute(query, params=None):
    try:
        return execute_query(query, params or {})
    except TypeError:
        return execute_query(query)


def md_fetch_all(query, params=None):
    try:
        return fetch_all(query, params or {})
    except TypeError:
        return fetch_all(query)
    except Exception as exc:
        print(f"MD_FETCH_ALL_FAILED: {type(exc).__name__}: {exc}")
        return []


def md_fetch_one(query, params=None):
    rows = md_fetch_all(query, params or {})
    return rows[0] if rows else None


def md_table_exists(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            return bool(md_fetch_one(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_name = :table_name
                LIMIT 1
                """,
                {"table_name": table_name},
            ))

        with engine.connect() as conn:
            row = conn.execute(
                _md_text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name LIMIT 1"),
                {"name": table_name},
            ).mappings().first()
            return bool(row)
    except Exception:
        return False


def md_columns(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = md_fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                """,
                {"table_name": table_name},
            )
            return {row.get("column_name") for row in rows}

        with engine.connect() as conn:
            rows = conn.execute(_md_text(f"PRAGMA table_info({table_name})")).mappings().all()
            return {row.get("name") for row in rows}
    except Exception as exc:
        print(f"MD_COLUMNS_FAILED {table_name}: {type(exc).__name__}: {exc}")
        return set()


def md_ensure_duplicate_reports_table():
    try:
        if engine.dialect.name.startswith("postgres"):
            md_execute("""
                CREATE TABLE IF NOT EXISTS music_duplicate_reports (
                    id SERIAL PRIMARY KEY,
                    media_item_id INTEGER NOT NULL,
                    possible_duplicate_id INTEGER,
                    reporter_user_id TEXT,
                    reporter_note TEXT,
                    status TEXT DEFAULT 'open',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    reviewed_at TEXT,
                    resolution_note TEXT
                )
            """)
        else:
            md_execute("""
                CREATE TABLE IF NOT EXISTS music_duplicate_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_item_id INTEGER NOT NULL,
                    possible_duplicate_id INTEGER,
                    reporter_user_id TEXT,
                    reporter_note TEXT,
                    status TEXT DEFAULT 'open',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    reviewed_at TEXT,
                    resolution_note TEXT
                )
            """)

        md_execute("CREATE INDEX IF NOT EXISTS idx_music_duplicate_reports_media_item_id ON music_duplicate_reports (media_item_id)")
        md_execute("CREATE INDEX IF NOT EXISTS idx_music_duplicate_reports_status ON music_duplicate_reports (status)")
        return True
    except Exception as exc:
        print(f"MD_DUPLICATE_REPORT_TABLE_FAILED: {type(exc).__name__}: {exc}")
        return False


def md_int(value):
    try:
        return int(value or 0)
    except Exception:
        return 0


def md_float(value):
    try:
        return float(value or 0)
    except Exception:
        return 0.0


def md_norm(value):
    value = "" if value is None else str(value)
    value = value.lower().strip()
    value = _md_re.sub(r"[^a-z0-9]+", " ", value)
    return _md_re.sub(r"\s+", " ", value).strip()


def md_youtube_id(raw_url):
    value = (raw_url or "").strip()

    if not value:
        return ""

    if "://" not in value:
        value = "https://" + value

    try:
        parsed = _md_urlparse(value)
        host = (parsed.netloc or "").lower().replace("www.", "")
        path = parsed.path or ""

        if host == "youtu.be":
            return path.strip("/").split("/")[0]

        if "youtube.com" in host:
            query = _md_parse_qs(parsed.query or "")

            if query.get("v"):
                return query["v"][0]

            for prefix in ["/shorts/", "/embed/", "/live/"]:
                if path.startswith(prefix):
                    return path.replace(prefix, "", 1).strip("/").split("/")[0]
    except Exception:
        return ""

    return ""


def md_url_key(raw_url):
    raw_url = (raw_url or "").strip()

    if not raw_url:
        return ""

    youtube_id = md_youtube_id(raw_url)

    if youtube_id:
        return f"youtube:{youtube_id}"

    try:
        parsed = _md_urlparse(raw_url if "://" in raw_url else "https://" + raw_url)
        host = (parsed.netloc or "").lower().replace("www.", "")
        path = (parsed.path or "").rstrip("/")
        return f"{host}{path}".lower()
    except Exception:
        return raw_url.lower()


def md_duplicate_key(item):
    url = item.get("playable_url") or item.get("url") or item.get("link") or item.get("external_url") or ""
    url_key = md_url_key(url)

    if url_key:
        return f"url:{url_key}"

    title = md_norm(item.get("title"))
    creator = md_norm(
        item.get("artist_or_creator")
        or item.get("artist")
        or item.get("artist_name")
        or item.get("producer")
        or item.get("producer_name")
        or ""
    )
    platform = md_norm(item.get("platform"))

    return f"text:{title}|{creator}|{platform}"


def md_current_user_id():
    try:
        user = current_user()
        if user:
            return str(user.get("id") or "")
    except Exception:
        pass

    try:
        return str(session.get("user_id") or session.get("account_user_id") or "")
    except Exception:
        return ""


def md_music_play_stats():
    stats = {}

    if not md_table_exists("music_play_events"):
        return stats

    try:
        cols = md_columns("music_play_events")
        id_col = "media_item_id" if "media_item_id" in cols else "item_id" if "item_id" in cols else None

        if not id_col:
            return stats

        rows = md_fetch_all(
            f"""
            SELECT {id_col} AS media_item_id, COUNT(*) AS play_events
            FROM music_play_events
            GROUP BY {id_col}
            """
        )

        for row in rows:
            stats[row.get("media_item_id")] = md_int(row.get("play_events"))
    except Exception as exc:
        print(f"MD_PLAY_STATS_FAILED: {type(exc).__name__}: {exc}")

    return stats


def md_music_feedback_stats():
    stats = {}

    if not md_table_exists("music_feedback"):
        return stats

    try:
        cols = md_columns("music_feedback")
        id_col = "media_item_id" if "media_item_id" in cols else "item_id" if "item_id" in cols else None

        if not id_col:
            return stats

        rows = md_fetch_all("SELECT * FROM music_feedback LIMIT 10000")

        for row in rows:
            media_id = row.get(id_col)

            stats.setdefault(media_id, {
                "feedback_count": 0,
                "rating_sum": 0.0,
                "rating_count": 0,
            })

            stats[media_id]["feedback_count"] += 1

            if "rating" in cols and row.get("rating") not in [None, ""]:
                stats[media_id]["rating_sum"] += md_float(row.get("rating"))
                stats[media_id]["rating_count"] += 1

        for media_id, stat in stats.items():
            if stat["rating_count"]:
                stat["avg_rating"] = stat["rating_sum"] / stat["rating_count"]
            else:
                stat["avg_rating"] = 0

    except Exception as exc:
        print(f"MD_FEEDBACK_STATS_FAILED: {type(exc).__name__}: {exc}")

    return stats


def md_open_duplicate_report_counts():
    counts = {}

    try:
        md_ensure_duplicate_reports_table()

        rows = md_fetch_all(
            """
            SELECT media_item_id, COUNT(*) AS open_reports
            FROM music_duplicate_reports
            WHERE status = 'open'
            GROUP BY media_item_id
            """
        )

        for row in rows:
            counts[row.get("media_item_id")] = md_int(row.get("open_reports"))
    except Exception as exc:
        print(f"MD_REPORT_COUNTS_FAILED: {type(exc).__name__}: {exc}")

    return counts


def md_prepare_music_rows(records):
    play_stats = md_music_play_stats()
    feedback_stats = md_music_feedback_stats()
    report_counts = md_open_duplicate_report_counts()

    rows = []
    groups = {}

    for record in records:
        item = dict(record)
        media_id = item.get("id")

        feedback = feedback_stats.get(media_id, {})
        db_play_count = md_int(item.get("play_count") or item.get("plays"))
        event_play_count = md_int(play_stats.get(media_id))

        item["play_count"] = max(db_play_count, event_play_count)
        item["feedback_count"] = md_int(
            feedback.get("feedback_count")
            or item.get("feedback_count")
            or item.get("reaction_count")
        )
        item["avg_rating"] = md_float(feedback.get("avg_rating") or item.get("avg_rating"))

        item["artist"] = item.get("artist") or item.get("artist_or_creator") or item.get("artist_name") or ""
        item["producer"] = item.get("producer") or item.get("producer_name") or ""
        item["url"] = item.get("playable_url") or item.get("url") or item.get("link") or item.get("external_url") or ""
        item["media_type"] = item.get("media_type") or "music_release"
        item["open_duplicate_reports"] = md_int(report_counts.get(media_id))

        key = md_duplicate_key(item)
        item["duplicate_key"] = key

        groups.setdefault(key, [])
        groups[key].append(item)

        rows.append(item)

    for item in rows:
        group = groups.get(item.get("duplicate_key"), [])
        possible_ids = [
            str(other.get("id"))
            for other in group
            if other.get("id") and other.get("id") != item.get("id")
        ]

        item["possible_duplicate_count"] = max(0, len(group) - 1)
        item["possible_duplicate_ids"] = ",".join(possible_ids)

    return rows


def litefeet_music_duplicate_flag_page():
    q = (request.args.get("q") or "").strip().lower()
    selected_platform = (request.args.get("platform") or "all").strip()
    selected_type = (request.args.get("type") or "all").strip()

    try:
        ensure_media_items_table()
    except Exception:
        pass

    md_ensure_duplicate_reports_table()

    records = md_fetch_all(
        """
        SELECT *
        FROM media_items
        WHERE media_type = 'music_release'
          AND status = 'Published'
        ORDER BY
            CASE
                WHEN release_date IS NULL OR release_date = '' THEN created_at
                ELSE release_date
            END DESC,
            created_at DESC,
            id DESC
        LIMIT 1000
        """
    )

    rows = md_prepare_music_rows(records)

    platforms = sorted({
        str(item.get("platform") or "").strip()
        for item in rows
        if str(item.get("platform") or "").strip()
    }, key=lambda value: value.lower())

    music_types = sorted({
        str(item.get("media_type") or "music_release").strip()
        for item in rows
        if str(item.get("media_type") or "music_release").strip()
    }, key=lambda value: value.lower())

    filtered = []

    for item in rows:
        platform = str(item.get("platform") or "").strip()
        media_type = str(item.get("media_type") or "music_release").strip()

        if selected_platform.lower() not in {"", "all", "all platforms"}:
            if platform.lower() != selected_platform.lower():
                continue

        if selected_type.lower() not in {"", "all", "all music"}:
            if media_type.lower() != selected_type.lower():
                continue

        search_text = " ".join([
            str(item.get("title") or ""),
            str(item.get("artist") or ""),
            str(item.get("producer") or ""),
            str(item.get("description") or ""),
            str(platform),
        ]).lower()

        if q and q not in search_text:
            continue

        filtered.append(item)

    return render_template(
        "litefeet_music.html",
        music_records=filtered,
        records=filtered,
        media_items=filtered,
        releases=filtered,
        latest_music_releases=filtered,
        platforms=platforms,
        music_types=music_types,
        selected_q=request.args.get("q", ""),
        selected_type=selected_type,
        selected_platform=selected_platform,
    )


def litefeet_music_report_duplicate():
    md_ensure_duplicate_reports_table()

    media_item_id = request.form.get("media_item_id") or ""
    possible_duplicate_id = request.form.get("possible_duplicate_id") or ""
    reporter_note = (request.form.get("reporter_note") or "").strip()

    try:
        media_item_id = int(media_item_id)
    except Exception:
        media_item_id = 0

    try:
        possible_duplicate_id = int(possible_duplicate_id) if possible_duplicate_id else None
    except Exception:
        possible_duplicate_id = None

    if not media_item_id:
        return redirect(request.referrer or "/litefeet-music")

    reporter_user_id = md_current_user_id() or "public"

    existing = md_fetch_one(
        """
        SELECT id
        FROM music_duplicate_reports
        WHERE media_item_id = :media_item_id
          AND COALESCE(possible_duplicate_id, 0) = COALESCE(:possible_duplicate_id, 0)
          AND reporter_user_id = :reporter_user_id
          AND status = 'open'
        LIMIT 1
        """,
        {
            "media_item_id": media_item_id,
            "possible_duplicate_id": possible_duplicate_id or 0,
            "reporter_user_id": reporter_user_id,
        },
    )

    if not existing:
        md_execute(
            """
            INSERT INTO music_duplicate_reports (
                media_item_id,
                possible_duplicate_id,
                reporter_user_id,
                reporter_note,
                status,
                created_at
            )
            VALUES (
                :media_item_id,
                :possible_duplicate_id,
                :reporter_user_id,
                :reporter_note,
                'open',
                CURRENT_TIMESTAMP
            )
            """,
            {
                "media_item_id": media_item_id,
                "possible_duplicate_id": possible_duplicate_id,
                "reporter_user_id": reporter_user_id,
                "reporter_note": reporter_note,
            },
        )

    return redirect(request.referrer or "/litefeet-music")


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music":
            app.view_functions[rule.endpoint] = litefeet_music_duplicate_flag_page
            print(f"MUSIC DUPLICATE FLAG REPORT active: {rule.endpoint}")

    if "litefeet_music_report_duplicate" not in app.view_functions:
        app.add_url_rule(
            "/litefeet-music/report-duplicate",
            "litefeet_music_report_duplicate",
            litefeet_music_report_duplicate,
            methods=["POST"],
        )
except Exception as exc:
    print(f"MUSIC DUPLICATE FLAG REPORT setup failed: {type(exc).__name__}: {exc}")

# --- SITEWIDE DUPLICATE REPORTS PATCH ---
# Site-wide duplicate review:
# - generic duplicate_reports table
# - generic owner/admin alert table
# - /report-duplicate route
# - /admin/duplicate-reports review queue
# - bridges LiteFeet Music duplicate reports into the same queue

try:
    from sqlalchemy import text as _sdr_text
except Exception:
    _sdr_text = text


def sdr_execute(query, params=None):
    params = params or {}
    with engine.begin() as conn:
        conn.execute(_sdr_text(query), params)


def sdr_fetch_all(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(_sdr_text(query), params).mappings().all()]
    except Exception as exc:
        print(f"SITEWIDE_DUPLICATE_FETCH_FAILED: {type(exc).__name__}: {exc}")
        return []


def sdr_fetch_one(query, params=None):
    rows = sdr_fetch_all(query, params or {})
    return rows[0] if rows else None


def sdr_table_exists(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            return bool(sdr_fetch_one(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_name = :table_name
                LIMIT 1
                """,
                {"table_name": table_name},
            ))

        return bool(sdr_fetch_one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=:table_name LIMIT 1",
            {"table_name": table_name},
        ))
    except Exception:
        return False


def sdr_columns(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = sdr_fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                """,
                {"table_name": table_name},
            )
            return {row.get("column_name") for row in rows}

        rows = sdr_fetch_all(f"PRAGMA table_info({table_name})")
        return {row.get("name") for row in rows}
    except Exception:
        return set()


def sdr_ensure_tables():
    if engine.dialect.name.startswith("postgres"):
        sdr_execute("""
            CREATE TABLE IF NOT EXISTS duplicate_reports (
                id SERIAL PRIMARY KEY,
                resource_type TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                resource_title TEXT,
                duplicate_resource_type TEXT,
                duplicate_resource_id TEXT,
                duplicate_title TEXT,
                reporter_user_id TEXT,
                reporter_name TEXT,
                reporter_contact TEXT,
                reporter_note TEXT,
                owner_user_id TEXT,
                status TEXT DEFAULT 'open',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                reviewed_at TIMESTAMP,
                resolution_note TEXT
            )
        """)

        sdr_execute("""
            CREATE TABLE IF NOT EXISTS duplicate_report_alerts (
                id SERIAL PRIMARY KEY,
                report_id TEXT,
                audience TEXT DEFAULT 'admin',
                owner_user_id TEXT,
                resource_type TEXT,
                resource_id TEXT,
                status TEXT DEFAULT 'unread',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
    else:
        sdr_execute("""
            CREATE TABLE IF NOT EXISTS duplicate_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                resource_type TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                resource_title TEXT,
                duplicate_resource_type TEXT,
                duplicate_resource_id TEXT,
                duplicate_title TEXT,
                reporter_user_id TEXT,
                reporter_name TEXT,
                reporter_contact TEXT,
                reporter_note TEXT,
                owner_user_id TEXT,
                status TEXT DEFAULT 'open',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                reviewed_at TEXT,
                resolution_note TEXT
            )
        """)

        sdr_execute("""
            CREATE TABLE IF NOT EXISTS duplicate_report_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id TEXT,
                audience TEXT DEFAULT 'admin',
                owner_user_id TEXT,
                resource_type TEXT,
                resource_id TEXT,
                status TEXT DEFAULT 'unread',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

    sdr_execute("CREATE INDEX IF NOT EXISTS idx_duplicate_reports_status ON duplicate_reports (status)")
    sdr_execute("CREATE INDEX IF NOT EXISTS idx_duplicate_reports_resource ON duplicate_reports (resource_type, resource_id)")
    sdr_execute("CREATE INDEX IF NOT EXISTS idx_duplicate_alerts_status ON duplicate_report_alerts (status)")


def sdr_current_user_id():
    try:
        value = session.get("user_id") or session.get("account_user_id") or session.get("admin_user_id")
        if value:
            return str(value)
    except Exception:
        pass

    try:
        user_obj = current_user() if callable(current_user) else current_user
        if isinstance(user_obj, dict):
            return str(user_obj.get("id") or "")
        if hasattr(user_obj, "get_id"):
            return str(user_obj.get_id() or "")
    except Exception:
        pass

    return "public"


def sdr_is_admin():
    try:
        if session.get("admin_logged_in") or session.get("is_admin"):
            return True

        if str(session.get("user_role") or "").lower() == "admin":
            return True
    except Exception:
        pass

    try:
        user_obj = current_user() if callable(current_user) else current_user
        if isinstance(user_obj, dict):
            return str(user_obj.get("role") or "").lower() == "admin"
        return bool(getattr(user_obj, "is_admin", False))
    except Exception:
        return False


def sdr_admin_gate():
    if sdr_is_admin():
        return None
    return redirect("/admin/login")


def sdr_resource_table(resource_type):
    resource_type = (resource_type or "").strip().lower()

    mapping = {
        "music": "media_items",
        "music_release": "media_items",
        "video": "media_items",
        "profile": "dancer_profiles",
        "dancer": "dancer_profiles",
        "team": "teams",
        "battle": "battle_records",
        "event": "events",
        "award": "awards",
    }

    return mapping.get(resource_type)


def sdr_resource_title(row):
    if not row:
        return ""

    for col in [
        "title",
        "name",
        "dance_name",
        "real_name",
        "team_name",
        "event_name",
        "battle_name",
        "award_name",
        "artist_or_creator",
        "producer_name",
    ]:
        if row.get(col):
            return str(row.get(col))

    if row.get("id"):
        return f"Record #{row.get('id')}"

    return ""


def sdr_owner_user_id(row):
    if not row:
        return ""

    for col in [
        "owner_user_id",
        "user_id",
        "account_user_id",
        "created_by_user_id",
        "submitted_by_user_id",
        "claimed_by_user_id",
        "profile_owner_user_id",
    ]:
        if row.get(col):
            return str(row.get(col))

    return ""


def sdr_lookup_resource(resource_type, resource_id):
    table = sdr_resource_table(resource_type)

    if not table or not resource_id or not sdr_table_exists(table):
        return {"title": "", "owner_user_id": ""}

    cols = sdr_columns(table)

    if "id" not in cols:
        return {"title": "", "owner_user_id": ""}

    row = sdr_fetch_one(f"SELECT * FROM {table} WHERE id = :resource_id LIMIT 1", {"resource_id": resource_id})

    return {
        "title": sdr_resource_title(row),
        "owner_user_id": sdr_owner_user_id(row),
    }


def sdr_create_report(form_data):
    sdr_ensure_tables()

    resource_type = (form_data.get("resource_type") or form_data.get("type") or "unknown").strip().lower()
    resource_id = str(form_data.get("resource_id") or form_data.get("id") or "").strip()

    duplicate_resource_type = (
        form_data.get("duplicate_resource_type")
        or form_data.get("duplicate_type")
        or resource_type
    )
    duplicate_resource_type = str(duplicate_resource_type or "").strip().lower()

    duplicate_resource_id = str(
        form_data.get("duplicate_resource_id")
        or form_data.get("possible_duplicate_id")
        or ""
    ).strip()

    reporter_user_id = sdr_current_user_id()
    reporter_name = str(form_data.get("reporter_name") or "").strip()
    reporter_contact = str(form_data.get("reporter_contact") or "").strip()
    reporter_note = str(form_data.get("reporter_note") or form_data.get("note") or "").strip()

    if not resource_type or not resource_id:
        return None

    resource_info = sdr_lookup_resource(resource_type, resource_id)
    duplicate_info = sdr_lookup_resource(duplicate_resource_type, duplicate_resource_id)

    existing = sdr_fetch_one(
        """
        SELECT id
        FROM duplicate_reports
        WHERE resource_type = :resource_type
          AND resource_id = :resource_id
          AND COALESCE(duplicate_resource_type, '') = COALESCE(:duplicate_resource_type, '')
          AND COALESCE(duplicate_resource_id, '') = COALESCE(:duplicate_resource_id, '')
          AND COALESCE(reporter_user_id, '') = COALESCE(:reporter_user_id, '')
          AND status = 'open'
        LIMIT 1
        """,
        {
            "resource_type": resource_type,
            "resource_id": resource_id,
            "duplicate_resource_type": duplicate_resource_type,
            "duplicate_resource_id": duplicate_resource_id,
            "reporter_user_id": reporter_user_id,
        },
    )

    if existing:
        return existing.get("id")

    sdr_execute(
        """
        INSERT INTO duplicate_reports (
            resource_type,
            resource_id,
            resource_title,
            duplicate_resource_type,
            duplicate_resource_id,
            duplicate_title,
            reporter_user_id,
            reporter_name,
            reporter_contact,
            reporter_note,
            owner_user_id,
            status,
            created_at
        )
        VALUES (
            :resource_type,
            :resource_id,
            :resource_title,
            :duplicate_resource_type,
            :duplicate_resource_id,
            :duplicate_title,
            :reporter_user_id,
            :reporter_name,
            :reporter_contact,
            :reporter_note,
            :owner_user_id,
            'open',
            CURRENT_TIMESTAMP
        )
        """,
        {
            "resource_type": resource_type,
            "resource_id": resource_id,
            "resource_title": resource_info.get("title") or "",
            "duplicate_resource_type": duplicate_resource_type,
            "duplicate_resource_id": duplicate_resource_id,
            "duplicate_title": duplicate_info.get("title") or "",
            "reporter_user_id": reporter_user_id,
            "reporter_name": reporter_name,
            "reporter_contact": reporter_contact,
            "reporter_note": reporter_note,
            "owner_user_id": resource_info.get("owner_user_id") or "",
        },
    )

    inserted = sdr_fetch_one(
        """
        SELECT id
        FROM duplicate_reports
        WHERE resource_type = :resource_type
          AND resource_id = :resource_id
          AND COALESCE(reporter_user_id, '') = COALESCE(:reporter_user_id, '')
        ORDER BY id DESC
        LIMIT 1
        """,
        {
            "resource_type": resource_type,
            "resource_id": resource_id,
            "reporter_user_id": reporter_user_id,
        },
    )

    report_id = str(inserted.get("id")) if inserted else ""

    sdr_execute(
        """
        INSERT INTO duplicate_report_alerts (
            report_id,
            audience,
            owner_user_id,
            resource_type,
            resource_id,
            status,
            created_at
        )
        VALUES (
            :report_id,
            'admin',
            '',
            :resource_type,
            :resource_id,
            'unread',
            CURRENT_TIMESTAMP
        )
        """,
        {
            "report_id": report_id,
            "resource_type": resource_type,
            "resource_id": resource_id,
        },
    )

    if resource_info.get("owner_user_id"):
        sdr_execute(
            """
            INSERT INTO duplicate_report_alerts (
                report_id,
                audience,
                owner_user_id,
                resource_type,
                resource_id,
                status,
                created_at
            )
            VALUES (
                :report_id,
                'owner',
                :owner_user_id,
                :resource_type,
                :resource_id,
                'unread',
                CURRENT_TIMESTAMP
            )
            """,
            {
                "report_id": report_id,
                "owner_user_id": resource_info.get("owner_user_id"),
                "resource_type": resource_type,
                "resource_id": resource_id,
            },
        )

    return report_id


def sitewide_report_duplicate():
    sdr_create_report(request.form)
    return redirect(request.referrer or "/")


def admin_duplicate_reports():
    gate = sdr_admin_gate()
    if gate:
        return gate

    sdr_ensure_tables()

    if request.method == "POST":
        report_id = str(request.form.get("report_id") or "").strip()
        action = str(request.form.get("action") or "").strip().lower()
        resolution_note = str(request.form.get("resolution_note") or "").strip()

        status = {
            "resolve": "resolved",
            "not_duplicate": "not_duplicate",
            "dismiss": "dismissed",
            "reopen": "open",
        }.get(action)

        if report_id and status:
            sdr_execute(
                """
                UPDATE duplicate_reports
                SET status = :status,
                    reviewed_at = CURRENT_TIMESTAMP,
                    resolution_note = :resolution_note
                WHERE id = :report_id
                """,
                {
                    "status": status,
                    "resolution_note": resolution_note,
                    "report_id": report_id,
                },
            )

        return redirect("/admin/duplicate-reports")

    reports = sdr_fetch_all(
        """
        SELECT *
        FROM duplicate_reports
        ORDER BY
            CASE WHEN status = 'open' THEN 0 ELSE 1 END,
            created_at DESC,
            id DESC
        LIMIT 500
        """
    )

    open_count = sum(1 for row in reports if row.get("status") == "open")

    return render_template(
        "admin_duplicate_reports.html",
        reports=reports,
        open_count=open_count,
        total_count=len(reports),
    )


_original_music_duplicate_report = app.view_functions.get("litefeet_music_report_duplicate")


def sitewide_music_duplicate_report_bridge():
    media_item_id = str(request.form.get("media_item_id") or "").strip()
    possible_duplicate_id = str(request.form.get("possible_duplicate_id") or "").strip()

    data = {
        "resource_type": "music",
        "resource_id": media_item_id,
        "duplicate_resource_type": "music",
        "duplicate_resource_id": possible_duplicate_id,
        "reporter_note": request.form.get("reporter_note") or "Music duplicate reported from LiteFeet Music table.",
    }

    sdr_create_report(data)

    if callable(_original_music_duplicate_report):
        return _original_music_duplicate_report()

    return redirect(request.referrer or "/litefeet-music")


try:
    sdr_ensure_tables()

    if "sitewide_report_duplicate" not in app.view_functions:
        app.add_url_rule(
            "/report-duplicate",
            "sitewide_report_duplicate",
            sitewide_report_duplicate,
            methods=["POST"],
        )

    if "admin_duplicate_reports" not in app.view_functions:
        app.add_url_rule(
            "/admin/duplicate-reports",
            "admin_duplicate_reports",
            admin_duplicate_reports,
            methods=["GET", "POST"],
        )

    if "litefeet_music_report_duplicate" in app.view_functions:
        app.view_functions["litefeet_music_report_duplicate"] = sitewide_music_duplicate_report_bridge

    print("SITEWIDE DUPLICATE REPORTS active")
except Exception as exc:
    print(f"SITEWIDE DUPLICATE REPORTS setup failed: {type(exc).__name__}: {exc}")

# --- MUSIC SUBMIT LINK PREVIEW PROJECT PATCH ---
# Submit Music:
# - paste a music link
# - try to pull title/creator/platform from YouTube or SoundCloud oEmbed
# - user can edit fields before submit
# - supports single song or project with track links
# - project tracks are stored in music_project_tracks and also saved as music release rows when possible

import json as _ms_json
import re as _ms_re
from urllib.parse import urlencode as _ms_urlencode, urlparse as _ms_urlparse
from urllib.request import Request as _ms_Request, urlopen as _ms_urlopen

try:
    from flask import Response as _ms_Response
except Exception:
    _ms_Response = None

try:
    from sqlalchemy import text as _ms_text
except Exception:
    _ms_text = text


def ms_json_response(payload, status=200):
    body = _ms_json.dumps(payload)
    if _ms_Response:
        return _ms_Response(body, status=status, mimetype="application/json")
    return body, status, {"Content-Type": "application/json"}


def ms_execute(query, params=None):
    params = params or {}
    with engine.begin() as conn:
        conn.execute(_ms_text(query), params)


def ms_fetch_one(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return dict(conn.execute(_ms_text(query), params).mappings().first() or {})
    except Exception:
        return {}


def ms_fetch_all(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(_ms_text(query), params).mappings().all()]
    except Exception:
        return []


def ms_columns(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = ms_fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                """,
                {"table_name": table_name},
            )
            return {row.get("column_name") for row in rows}

        rows = ms_fetch_all(f"PRAGMA table_info({table_name})")
        return {row.get("name") for row in rows}
    except Exception:
        return set()


def ms_ensure_project_tracks_table():
    if engine.dialect.name.startswith("postgres"):
        ms_execute("""
            CREATE TABLE IF NOT EXISTS music_project_tracks (
                id SERIAL PRIMARY KEY,
                project_media_item_id TEXT,
                track_media_item_id TEXT,
                track_number INTEGER,
                title TEXT,
                url TEXT,
                platform TEXT,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
    else:
        ms_execute("""
            CREATE TABLE IF NOT EXISTS music_project_tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_media_item_id TEXT,
                track_media_item_id TEXT,
                track_number INTEGER,
                title TEXT,
                url TEXT,
                platform TEXT,
                notes TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)


def ms_insert_media_item(values):
    try:
        ensure_media_items_table()
    except Exception:
        pass

    cols = ms_columns("media_items")

    if not cols:
        raise RuntimeError("media_items table columns could not be read")

    clean = {}

    for key, value in values.items():
        if key in cols:
            clean[key] = value

    if "status" in cols and not clean.get("status"):
        clean["status"] = "Published"

    if "created_at" in cols and "created_at" not in clean:
        clean["created_at"] = None

    if not clean:
        raise RuntimeError("No matching media_items columns found")

    insert_cols = []
    value_bits = []
    params = {}

    for key, value in clean.items():
        insert_cols.append(key)

        if key == "created_at" and value is None:
            value_bits.append("CURRENT_TIMESTAMP")
        else:
            value_bits.append(f":{key}")
            params[key] = value

    query = f"""
        INSERT INTO media_items ({", ".join(insert_cols)})
        VALUES ({", ".join(value_bits)})
    """

    if engine.dialect.name.startswith("postgres") and "id" in cols:
        query += " RETURNING id"

    with engine.begin() as conn:
        if engine.dialect.name.startswith("postgres") and "id" in cols:
            row = conn.execute(_ms_text(query), params).mappings().first()
            return row.get("id") if row else None

        conn.execute(_ms_text(query), params)

        if "id" in cols:
            row = conn.execute(_ms_text("SELECT id FROM media_items ORDER BY id DESC LIMIT 1")).mappings().first()
            return row.get("id") if row else None

    return None


def ms_insert_project_track(values):
    ms_ensure_project_tracks_table()

    cols = ms_columns("music_project_tracks")
    clean = {key: value for key, value in values.items() if key in cols}

    if "created_at" in cols and "created_at" not in clean:
        clean["created_at"] = None

    insert_cols = []
    value_bits = []
    params = {}

    for key, value in clean.items():
        insert_cols.append(key)

        if key == "created_at" and value is None:
            value_bits.append("CURRENT_TIMESTAMP")
        else:
            value_bits.append(f":{key}")
            params[key] = value

    ms_execute(
        f"""
        INSERT INTO music_project_tracks ({", ".join(insert_cols)})
        VALUES ({", ".join(value_bits)})
        """,
        params,
    )


def ms_platform_from_url(url):
    lower = (url or "").lower()

    if "youtube.com" in lower or "youtu.be" in lower:
        return "YouTube"

    if "soundcloud.com" in lower:
        return "SoundCloud"

    if "spotify.com" in lower:
        return "Spotify"

    if "music.apple.com" in lower:
        return "Apple Music"

    if "audiomack.com" in lower:
        return "Audiomack"

    if "bandcamp.com" in lower:
        return "Bandcamp"

    return ""


def ms_title_from_url(url):
    try:
        parsed = _ms_urlparse(url if "://" in url else "https://" + url)
        slug = parsed.path.rstrip("/").split("/")[-1]
        slug = _ms_re.sub(r"[-_]+", " ", slug)
        slug = _ms_re.sub(r"\s+", " ", slug).strip()
        return slug.title()
    except Exception:
        return ""


def ms_oembed_lookup(url):
    platform = ms_platform_from_url(url)

    endpoints = []

    if platform == "YouTube":
        endpoints.append("https://www.youtube.com/oembed?" + _ms_urlencode({"url": url, "format": "json"}))

    if platform == "SoundCloud":
        endpoints.append("https://soundcloud.com/oembed?" + _ms_urlencode({"url": url, "format": "json"}))

    for endpoint in endpoints:
        try:
            request_obj = _ms_Request(endpoint, headers={"User-Agent": "LiteFeetLedger/1.0"})
            with _ms_urlopen(request_obj, timeout=6) as response:
                data = _ms_json.loads(response.read().decode("utf-8", errors="replace"))

            return {
                "ok": True,
                "title": data.get("title") or ms_title_from_url(url),
                "artist_or_creator": data.get("author_name") or "",
                "platform": platform,
                "thumbnail_url": data.get("thumbnail_url") or "",
                "source": "oembed",
            }
        except Exception:
            continue

    return {
        "ok": bool(url),
        "title": ms_title_from_url(url),
        "artist_or_creator": "",
        "platform": platform,
        "thumbnail_url": "",
        "source": "url",
    }


def litefeet_music_link_preview():
    url = (request.args.get("url") or "").strip()

    if not url:
        return ms_json_response({"ok": False, "error": "Paste a link first."}, 400)

    return ms_json_response(ms_oembed_lookup(url))


_original_submit_litefeet_music_dedicated = app.view_functions.get("submit_litefeet_music_dedicated")


def litefeet_music_submit_project_enabled():
    if request.method == "GET":
        return render_template("submit_music.html", error=None)

    submission_kind = (request.form.get("submission_kind") or "single").strip().lower()

    if submission_kind != "project":
        if callable(_original_submit_litefeet_music_dedicated):
            return _original_submit_litefeet_music_dedicated()

    title = (request.form.get("title") or "").strip()
    artist = (request.form.get("artist_or_creator") or "").strip()
    producer = (request.form.get("producer_name") or "").strip()
    platform = (request.form.get("platform") or "").strip()
    release_date = (request.form.get("release_date") or "").strip()
    release_stage = (request.form.get("release_stage") or "released").strip()
    url = (request.form.get("url") or "").strip()
    description = (request.form.get("description") or "").strip()
    submitter_name = (request.form.get("submitter_name") or "").strip()
    submitter_contact = (request.form.get("submitter_contact") or "").strip()

    track_titles = request.form.getlist("track_titles[]")
    track_urls = request.form.getlist("track_urls[]")
    track_platforms = request.form.getlist("track_platforms[]")
    track_notes = request.form.getlist("track_notes[]")

    if not title or not artist:
        return render_template("submit_music.html", error="Add a project title and artist/producer/creator.")

    try:
        project_id = ms_insert_media_item({
            "title": title,
            "artist_or_creator": artist,
            "artist": artist,
            "artist_name": artist,
            "producer_name": producer,
            "producer": producer,
            "platform": platform or ms_platform_from_url(url) or "Project",
            "release_date": release_date,
            "release_stage": release_stage,
            "url": url,
            "playable_url": url,
            "external_url": url,
            "description": description,
            "media_type": "music_project",
            "status": "Published",
            "submitter_name": submitter_name,
            "submitter_contact": submitter_contact,
        })

        saved_tracks = 0

        for index, track_url in enumerate(track_urls):
            track_url = (track_url or "").strip()
            track_title = (track_titles[index] if index < len(track_titles) else "").strip()
            track_platform = (track_platforms[index] if index < len(track_platforms) else "").strip()
            track_note = (track_notes[index] if index < len(track_notes) else "").strip()

            if not track_url and not track_title:
                continue

            track_number = saved_tracks + 1
            track_platform = track_platform or ms_platform_from_url(track_url)
            track_title = track_title or f"{title} - Track {track_number}"

            track_media_id = ms_insert_media_item({
                "title": track_title,
                "artist_or_creator": artist,
                "artist": artist,
                "artist_name": artist,
                "producer_name": producer,
                "producer": producer,
                "platform": track_platform,
                "release_date": release_date,
                "release_stage": release_stage,
                "url": track_url,
                "playable_url": track_url,
                "external_url": track_url,
                "description": f"Track {track_number} from project: {title}. {track_note}".strip(),
                "media_type": "music_release",
                "status": "Published",
                "project_id": project_id,
                "parent_project_id": project_id,
                "parent_media_item_id": project_id,
                "submitter_name": submitter_name,
                "submitter_contact": submitter_contact,
            })

            ms_insert_project_track({
                "project_media_item_id": str(project_id or ""),
                "track_media_item_id": str(track_media_id or ""),
                "track_number": track_number,
                "title": track_title,
                "url": track_url,
                "platform": track_platform,
                "notes": track_note,
            })

            saved_tracks += 1

        return redirect("/litefeet-music?submitted=1")

    except Exception as exc:
        print(f"MUSIC_PROJECT_SUBMIT_FAILED: {type(exc).__name__}: {exc}")
        return render_template("submit_music.html", error="The project could not be saved. Check the required fields and try again.")


try:
    if "litefeet_music_link_preview" not in app.view_functions:
        app.add_url_rule(
            "/litefeet-music/link-preview",
            "litefeet_music_link_preview",
            litefeet_music_link_preview,
            methods=["GET"],
        )

    if "submit_litefeet_music_dedicated" in app.view_functions:
        app.view_functions["submit_litefeet_music_dedicated"] = litefeet_music_submit_project_enabled

    print("MUSIC SUBMIT LINK PREVIEW PROJECT active")
except Exception as exc:
    print(f"MUSIC SUBMIT LINK PREVIEW PROJECT setup failed: {type(exc).__name__}: {exc}")

# --- HOMEPAGE PROMPT QUESTIONS PATCH ---
# Home page prompt feature:
# - seed/admin manage LiteFeet questions
# - show one question per visit/session
# - user can answer
# - after answer, show small "Answer more" button
# - admin can review recent answers

import html as _hp_html
import random as _hp_random
import re as _hp_re
from pathlib import Path as _hp_Path

try:
    from sqlalchemy import text as _hp_text
except Exception:
    _hp_text = text


def hp_execute(query, params=None):
    params = params or {}
    with engine.begin() as conn:
        conn.execute(_hp_text(query), params)


def hp_fetch_all(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(_hp_text(query), params).mappings().all()]
    except Exception as exc:
        print(f"HOMEPAGE_PROMPT_FETCH_FAILED: {type(exc).__name__}: {exc}")
        return []


def hp_fetch_one(query, params=None):
    rows = hp_fetch_all(query, params or {})
    return rows[0] if rows else None


def hp_is_admin():
    try:
        if session.get("admin_logged_in") or session.get("is_admin"):
            return True
        if str(session.get("user_role") or "").lower() == "admin":
            return True
    except Exception:
        pass

    try:
        user_obj = current_user() if callable(current_user) else current_user
        if isinstance(user_obj, dict):
            return str(user_obj.get("role") or "").lower() == "admin"
        return bool(getattr(user_obj, "is_admin", False))
    except Exception:
        return False


def hp_admin_gate():
    if hp_is_admin():
        return None
    return redirect("/admin/login")


def hp_current_user_id():
    try:
        value = session.get("user_id") or session.get("account_user_id") or session.get("admin_user_id")
        if value:
            return str(value)
    except Exception:
        pass

    try:
        user_obj = current_user() if callable(current_user) else current_user
        if isinstance(user_obj, dict):
            return str(user_obj.get("id") or "")
        if hasattr(user_obj, "get_id"):
            return str(user_obj.get_id() or "")
    except Exception:
        pass

    return ""


def hp_visitor_key():
    try:
        key = session.get("homepage_prompt_visitor_key")
        if not key:
            key = f"visitor-{_hp_random.randint(100000, 999999)}-{_hp_random.randint(100000, 999999)}"
            session["homepage_prompt_visitor_key"] = key
        return key
    except Exception:
        return "public"


def hp_ensure_tables():
    if engine.dialect.name.startswith("postgres"):
        hp_execute("""
            CREATE TABLE IF NOT EXISTS homepage_prompts (
                id SERIAL PRIMARY KEY,
                question TEXT NOT NULL,
                prompt_type TEXT DEFAULT 'question',
                is_active INTEGER DEFAULT 1,
                display_order INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                archived_at TEXT
            )
        """)

        hp_execute("""
            CREATE TABLE IF NOT EXISTS homepage_prompt_answers (
                id SERIAL PRIMARY KEY,
                prompt_id INTEGER,
                question TEXT,
                answer_text TEXT NOT NULL,
                visitor_key TEXT,
                user_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
    else:
        hp_execute("""
            CREATE TABLE IF NOT EXISTS homepage_prompts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                question TEXT NOT NULL,
                prompt_type TEXT DEFAULT 'question',
                is_active INTEGER DEFAULT 1,
                display_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                archived_at TEXT
            )
        """)

        hp_execute("""
            CREATE TABLE IF NOT EXISTS homepage_prompt_answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prompt_id INTEGER,
                question TEXT,
                answer_text TEXT NOT NULL,
                visitor_key TEXT,
                user_id TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

    hp_execute("CREATE INDEX IF NOT EXISTS idx_homepage_prompts_active ON homepage_prompts (is_active)")
    hp_execute("CREATE INDEX IF NOT EXISTS idx_homepage_prompt_answers_prompt ON homepage_prompt_answers (prompt_id)")


def hp_seed_prompts_from_file():
    """Sync the curated question bank without losing historical responses.

    Explicitly retired questions become inactive, never deleted. Any admin
    deactivations of other questions are preserved, as are archived records.
    """
    hp_ensure_tables()

    questions_file = _hp_Path("data/homepage_prompt_questions.txt")
    retired_file = _hp_Path("data/homepage_prompt_retired_questions.txt")
    if not questions_file.exists():
        return 0

    raw_questions = [
        line.strip()
        for line in questions_file.read_text(errors="replace").splitlines()
        if line.strip()
    ]
    retired_questions = [
        line.strip()
        for line in retired_file.read_text(errors="replace").splitlines()
        if line.strip()
    ] if retired_file.exists() else []

    # Deactivate only the explicitly retired questions. Their saved answers,
    # IDs, and history remain intact for admin review.
    for question in retired_questions:
        hp_execute(
            """
            UPDATE homepage_prompts
               SET is_active = 0
             WHERE lower(question) = lower(:question)
               AND is_active = 1
            """,
            {"question": question},
        )

    inserted = 0
    for index, question in enumerate(raw_questions, start=1):
        existing = hp_fetch_one(
            "SELECT id FROM homepage_prompts WHERE lower(question) = lower(:question) LIMIT 1",
            {"question": question},
        )
        if existing:
            continue
        hp_execute(
            """
            INSERT INTO homepage_prompts (
                question, prompt_type, is_active, display_order, created_at
            ) VALUES (
                :question, 'question', 1, :display_order, CURRENT_TIMESTAMP
            )
            """,
            {"question": question, "display_order": index},
        )
        inserted += 1

    return inserted


def hp_active_prompts():
    hp_ensure_tables()
    hp_seed_prompts_from_file()

    return hp_fetch_all(
        """
        SELECT *
        FROM homepage_prompts
        WHERE is_active = 1
          AND archived_at IS NULL
        ORDER BY display_order ASC, id ASC
        """
    )


def hp_pick_prompt():
    """Show each active prompt once per shuffled cycle before repeating."""
    import hashlib

    prompts = hp_active_prompts()
    if not prompts:
        return None
    fingerprint = hashlib.sha256(
        ",".join(str(prompt["id"]) for prompt in prompts).encode("utf-8")
    ).hexdigest()[:16]
    if session.get("homepage_prompt_cycle_fingerprint") != fingerprint:
        session["homepage_prompt_cycle_fingerprint"] = fingerprint
        session["homepage_prompt_cycle_seed"] = _hp_random.randrange(1, 2**31)
        session["homepage_prompt_cycle_index"] = 0
    index = int(session.get("homepage_prompt_cycle_index") or 0)
    if index >= len(prompts):
        session["homepage_prompt_cycle_seed"] = _hp_random.randrange(1, 2**31)
        index = 0
    shuffled = list(prompts)
    _hp_random.Random(session["homepage_prompt_cycle_seed"]).shuffle(shuffled)
    session["homepage_prompt_cycle_index"] = index + 1
    return shuffled[index]


def hp_escape(value):
    return _hp_html.escape(str(value or ""), quote=True)


def hp_home_widget():
    try:
        hp_ensure_tables()

        answered_recently = bool(session.pop("homepage_prompt_answered_once", False))
        session.pop("homepage_prompt_answer_more", None)

        prompt = hp_pick_prompt()

        if not prompt:
            return ""

        prompt_id = hp_escape(prompt.get("id"))
        question = hp_escape(prompt.get("question"))

        return f"""
        <section class="homepage-prompt-widget">
            <div class="homepage-prompt-inner">
                <div class="homepage-prompt-copy">
                    <p class="eyebrow">The LiteFeet Vault / Community Question</p>
                    <h2>{question}</h2>
                    <p>Share what you know. Your response will be saved for community archive review.</p>
                    {'<p role="status">Your answer was saved. Thank you.</p>' if answered_recently else ''}
                </div>

                <form method="post" action="/home-prompt/answer" class="homepage-prompt-form">
                    <input type="hidden" name="prompt_id" value="{prompt_id}">
                    <textarea name="answer_text" rows="4" placeholder="Type your answer here..." required></textarea>
                    <div class="homepage-prompt-actions">
                        <button class="button primary" type="submit">Submit answer</button>
                        <a class="button secondary homepage-answer-more-button" href="/home-prompt/more">Another question</a>
                    </div>
                </form>
            </div>
        </section>
        """ + hp_widget_css()
    except Exception as exc:
        print(f"HOMEPAGE_PROMPT_WIDGET_FAILED: {type(exc).__name__}: {exc}")
        return ""


def hp_widget_css():
    return """
    <style>
        .homepage-prompt-widget {
            max-width: 1120px;
            margin: 28px auto;
            padding: 0 20px;
        }

        .homepage-prompt-inner {
            border: 1px solid rgba(232, 198, 90, 0.26);
            background: radial-gradient(circle at top left, rgba(232, 198, 90, 0.12), rgba(255,255,255,0.035) 34%, rgba(0,0,0,0.22));
            border-radius: 20px;
            padding: 22px;
            display: grid;
            grid-template-columns: minmax(0, 0.95fr) minmax(0, 1.05fr);
            gap: 20px;
            align-items: start;
            box-shadow: 0 20px 55px rgba(0,0,0,0.22);
        }

        .homepage-prompt-thanks .homepage-prompt-inner {
            grid-template-columns: 1fr auto;
            align-items: center;
        }

        .homepage-prompt-copy h2,
        .homepage-prompt-inner h2 {
            margin: 4px 0 8px;
            color: var(--accent-color, #e8c65a);
            font-size: clamp(1.45rem, 3vw, 2.2rem);
            line-height: 1.08;
        }

        .homepage-prompt-copy p,
        .homepage-prompt-inner p {
            margin: 0;
            opacity: 0.82;
        }

        .homepage-prompt-form {
            display: grid;
            gap: 12px;
        }

        .homepage-prompt-form textarea {
            width: 100%;
            min-height: 128px;
            border-radius: 14px;
            border: 1px solid rgba(232, 198, 90, 0.32);
            background: rgba(0, 0, 0, 0.32);
            color: #fff;
            padding: 12px;
            font: inherit;
            resize: vertical;
        }

        .homepage-prompt-form textarea:focus {
            outline: none;
            border-color: var(--accent-color, #e8c65a);
            box-shadow: 0 0 0 3px rgba(232, 198, 90, 0.14);
        }

        .homepage-prompt-actions {
            display: flex;
            gap: 10px;
            flex-wrap: wrap;
            justify-content: flex-end;
        }

        .homepage-answer-more-button {
            white-space: nowrap;
        }

        @media (max-width: 800px) {
            .homepage-prompt-inner,
            .homepage-prompt-thanks .homepage-prompt-inner {
                grid-template-columns: 1fr;
            }

            .homepage-prompt-actions {
                justify-content: stretch;
            }

            .homepage-prompt-actions .button,
            .homepage-answer-more-button {
                width: 100%;
                justify-content: center;
            }
        }
    </style>
    """


@app.after_request
def hp_inject_homepage_prompt(response):
    try:
        if request.method != "GET":
            return response

        if request.path not in {"/", ""}:
            return response

        if response.status_code != 200:
            return response

        content_type = response.headers.get("Content-Type", "")
        if "text/html" not in content_type:
            return response

        html = response.get_data(as_text=True)

        if "homepage-prompt-widget" in html:
            return response

        widget = hp_home_widget()

        if not widget:
            return response

        main_match = _hp_re.search(r"<main[^>]*>", html, flags=_hp_re.IGNORECASE)
        if main_match:
            insert_at = main_match.end()
            html = html[:insert_at] + "\n" + widget + "\n" + html[insert_at:]
        elif "</body>" in html:
            html = html.replace("</body>", widget + "\n</body>", 1)
        else:
            html += widget

        response.set_data(html)
        response.headers["Content-Length"] = str(len(response.get_data()))
    except Exception as exc:
        print(f"HOMEPAGE_PROMPT_INJECT_FAILED: {type(exc).__name__}: {exc}")

    return response


def home_prompt_answer():
    hp_ensure_tables()

    prompt_id = str(request.form.get("prompt_id") or "").strip()
    answer_text = str(request.form.get("answer_text") or "").strip()

    if not prompt_id or not answer_text:
        return redirect(request.referrer or "/")

    prompt = hp_fetch_one(
        "SELECT * FROM homepage_prompts WHERE id = :prompt_id LIMIT 1",
        {"prompt_id": prompt_id},
    )

    question = prompt.get("question") if prompt else ""

    hp_execute(
        """
        INSERT INTO homepage_prompt_answers (
            prompt_id,
            question,
            answer_text,
            visitor_key,
            user_id,
            created_at
        )
        VALUES (
            :prompt_id,
            :question,
            :answer_text,
            :visitor_key,
            :user_id,
            CURRENT_TIMESTAMP
        )
        """,
        {
            "prompt_id": prompt_id,
            "question": question,
            "answer_text": answer_text,
            "visitor_key": hp_visitor_key(),
            "user_id": hp_current_user_id(),
        },
    )

    answered_ids = list(session.get("homepage_prompt_answered_ids", []))
    if prompt_id not in [str(value) for value in answered_ids]:
        answered_ids.append(prompt_id)

    session["homepage_prompt_answered_ids"] = answered_ids[-200:]
    session["homepage_prompt_answered_once"] = True
    session.pop("homepage_prompt_answer_more", None)

    return redirect("/")


def home_prompt_more():
    session["homepage_prompt_answer_more"] = True
    return redirect("/")


def admin_home_prompts():
    gate = hp_admin_gate()
    if gate:
        return gate

    hp_ensure_tables()

    if request.method == "POST":
        action = str(request.form.get("action") or "add").strip().lower()

        if action == "seed":
            hp_seed_prompts_from_file()

        elif action == "add":
            question = str(request.form.get("question") or "").strip()
            if question:
                existing = hp_fetch_one(
                    "SELECT id FROM homepage_prompts WHERE lower(question) = lower(:question) LIMIT 1",
                    {"question": question},
                )

                if not existing:
                    hp_execute(
                        """
                        INSERT INTO homepage_prompts (
                            question,
                            prompt_type,
                            is_active,
                            display_order,
                            created_at
                        )
                        VALUES (
                            :question,
                            'question',
                            1,
                            9999,
                            CURRENT_TIMESTAMP
                        )
                        """,
                        {"question": question},
                    )

        elif action in {"activate", "deactivate", "archive"}:
            prompt_id = str(request.form.get("prompt_id") or "").strip()

            if prompt_id:
                if action == "activate":
                    hp_execute(
                        "UPDATE homepage_prompts SET is_active = 1, archived_at = NULL WHERE id = :prompt_id",
                        {"prompt_id": prompt_id},
                    )

                elif action == "deactivate":
                    hp_execute(
                        "UPDATE homepage_prompts SET is_active = 0 WHERE id = :prompt_id",
                        {"prompt_id": prompt_id},
                    )

                elif action == "archive":
                    hp_execute(
                        "UPDATE homepage_prompts SET is_active = 0, archived_at = CURRENT_TIMESTAMP WHERE id = :prompt_id",
                        {"prompt_id": prompt_id},
                    )

        return redirect("/admin/home-prompts")

    hp_seed_prompts_from_file()

    prompts = hp_fetch_all(
        """
        SELECT p.*,
               COUNT(a.id) AS answer_count
        FROM homepage_prompts p
        LEFT JOIN homepage_prompt_answers a
          ON a.prompt_id = p.id
        WHERE p.archived_at IS NULL
        GROUP BY p.id, p.question, p.prompt_type, p.is_active, p.display_order, p.created_at, p.archived_at
        ORDER BY p.is_active DESC, p.display_order ASC, p.id ASC
        LIMIT 500
        """
    )

    answers = hp_fetch_all(
        """
        SELECT *
        FROM homepage_prompt_answers
        ORDER BY created_at DESC, id DESC
        LIMIT 100
        """
    )

    active_count = sum(1 for prompt in prompts if str(prompt.get("is_active")) in {"1", "true", "True"})

    return render_template(
        "admin_home_prompts.html",
        prompts=prompts,
        answers=answers,
        active_count=active_count,
        total_count=len(prompts),
    )


try:
    hp_ensure_tables()

    if "home_prompt_answer" not in app.view_functions:
        app.add_url_rule(
            "/home-prompt/answer",
            "home_prompt_answer",
            home_prompt_answer,
            methods=["POST"],
        )

    if "home_prompt_more" not in app.view_functions:
        app.add_url_rule(
            "/home-prompt/more",
            "home_prompt_more",
            home_prompt_more,
            methods=["GET"],
        )

    if "admin_home_prompts" not in app.view_functions:
        app.add_url_rule(
            "/admin/home-prompts",
            "admin_home_prompts",
            admin_home_prompts,
            methods=["GET", "POST"],
        )

    hp_seed_prompts_from_file()
    print("HOMEPAGE PROMPT QUESTIONS active")
except Exception as exc:
    print(f"HOMEPAGE PROMPT QUESTIONS setup failed: {type(exc).__name__}: {exc}")

# --- HOME PROMPT VIDEO NEXT7 LAYOUT PATCH ---
# Home cleanup:
# - prompt should appear near the top of the home page
# - old Calendar/Next Up/Add Missing block is hidden on home
# - top hero CTA buttons are hidden on home
# - Next 7 Days in LiteFeet table is injected near the bottom of main content
# - Calendar public page is pinned for rebuild

from datetime import datetime as _h7_datetime, timedelta as _h7_timedelta, timezone as _h7_timezone
import re as _h7_re
import html as _h7_html

try:
    from sqlalchemy import text as _h7_text
except Exception:
    _h7_text = text


def h7_fetch_all(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(_h7_text(query), params).mappings().all()]
    except Exception as exc:
        print(f"HOME_NEXT7_FETCH_FAILED: {type(exc).__name__}: {exc}")
        return []


def h7_table_exists(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = h7_fetch_all(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_name = :table_name
                LIMIT 1
                """,
                {"table_name": table_name},
            )
            return bool(rows)

        rows = h7_fetch_all(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=:table_name LIMIT 1",
            {"table_name": table_name},
        )
        return bool(rows)
    except Exception:
        return False


def h7_columns(table_name):
    try:
        if engine.dialect.name.startswith("postgres"):
            rows = h7_fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                """,
                {"table_name": table_name},
            )
            return {row.get("column_name") for row in rows}

        rows = h7_fetch_all(f"PRAGMA table_info({table_name})")
        return {row.get("name") for row in rows}
    except Exception:
        return set()


def h7_parse_date(value):
    if not value:
        return None

    raw = str(value).strip()

    for cleanup in [
        lambda item: item.replace("Z", "+00:00"),
        lambda item: item.replace(" ", "T", 1) if " " in item and "T" not in item else item,
    ]:
        raw = cleanup(raw)

    try:
        dt = _h7_datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_h7_timezone.utc)
        return dt.astimezone(_h7_timezone.utc)
    except Exception:
        pass

    for fmt in ["%Y-%m-%d", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %I:%M %p"]:
        try:
            return _h7_datetime.strptime(str(value).strip()[:19], fmt).replace(tzinfo=_h7_timezone.utc)
        except Exception:
            continue

    return None


def h7_pick(row, names):
    for name in names:
        if name in row and row.get(name):
            return row.get(name)
    return ""


def h7_event_url(source, row):
    item_id = row.get("id")

    if source in {"events", "calendar_items"} and item_id:
        return f"/events/{item_id}"

    if source in {"battles", "battle_records"} and item_id:
        return f"/battles/{item_id}"

    return ""


def h7_next_items():
    now = _h7_datetime.now(_h7_timezone.utc)
    end = now + _h7_timedelta(days=7)

    sources = [
        "events",
        "calendar_items",
        "battle_events",
        "battles",
        "battle_records",
    ]

    date_cols = [
        "start_time",
        "starts_at",
        "start_at",
        "event_date",
        "date",
        "scheduled_for",
        "battle_date",
        "created_at",
    ]

    title_cols = [
        "title",
        "event_name",
        "name",
        "battle_name",
        "headline",
    ]

    location_cols = [
        "location",
        "venue",
        "address",
        "borough",
        "scene",
    ]

    type_cols = [
        "event_type",
        "category",
        "type",
        "battle_type",
    ]

    items = []
    seen = set()

    for source in sources:
        if not h7_table_exists(source):
            continue

        cols = h7_columns(source)

        usable_date_cols = [col for col in date_cols if col in cols]

        if not usable_date_cols:
            continue

        try:
            rows = h7_fetch_all(f"SELECT * FROM {source} LIMIT 2000")
        except Exception:
            continue

        for row in rows:
            dt = None

            for col in usable_date_cols:
                dt = h7_parse_date(row.get(col))
                if dt:
                    break

            if not dt:
                continue

            if dt < now or dt > end:
                continue

            title = h7_pick(row, title_cols) or "Untitled LiteFeet item"
            location = h7_pick(row, location_cols)
            item_type = h7_pick(row, type_cols) or source.replace("_", " ").title()
            url = h7_event_url(source, row)

            key = (str(dt), str(title).lower(), str(location).lower())

            if key in seen:
                continue

            seen.add(key)

            items.append({
                "date": dt,
                "title": title,
                "location": location,
                "type": item_type,
                "url": url,
            })

    items.sort(key=lambda item: item["date"])
    return items[:12]


def h7_date_label(dt):
    try:
        return dt.strftime("%a %m/%d")
    except Exception:
        return "—"


def h7_time_label(dt):
    try:
        return dt.strftime("%-I:%M %p")
    except Exception:
        try:
            return dt.strftime("%I:%M %p").lstrip("0")
        except Exception:
            return ""


def h7_escape(value):
    return _h7_html.escape(str(value or ""), quote=True)


def h7_next7_section():
    items = h7_next_items()

    if items:
        rows = ""

        for item in items:
            title = h7_escape(item.get("title"))
            location = h7_escape(item.get("location") or "Location TBA")
            item_type = h7_escape(item.get("type") or "LiteFeet")
            date = h7_escape(h7_date_label(item.get("date")))
            time = h7_escape(h7_time_label(item.get("date")))
            url = item.get("url") or ""

            if url:
                title_html = f'<a href="{h7_escape(url)}">{title}</a>'
            else:
                title_html = title

            rows += f"""
                <tr>
                    <td><strong>{date}</strong><small>{time}</small></td>
                    <td>{title_html}</td>
                    <td>{item_type}</td>
                    <td>{location}</td>
                </tr>
            """
    else:
        rows = """
            <tr>
                <td colspan="4" class="home-next7-empty">
                    No scheduled LiteFeet items in the next 7 days yet.
                </td>
            </tr>
        """

    return f"""
    <section class="home-next7-section" data-home-next7>
        <div class="home-next7-heading">
            <div>
                <p class="eyebrow">Next 7 Days</p>
                <h2>Next 7 Days in LiteFeet</h2>
            </div>
            <p class="home-next7-note">Small public preview while the full Calendar + Events pages are pinned for rebuild.</p>
        </div>

        <div class="home-next7-table-wrap">
            <table class="home-next7-table">
                <thead>
                    <tr>
                        <th>Date</th>
                        <th>Item</th>
                        <th>Type</th>
                        <th>Location</th>
                    </tr>
                </thead>
                <tbody>
                    {rows}
                </tbody>
            </table>
        </div>
    </section>
    """


def h7_home_layout_css_js():
    return """
    <style>
        body[data-home-layout-cleanup="1"] main > section:first-of-type .hero-actions,
        body[data-home-layout-cleanup="1"] .page-hero .hero-actions {
            display: none !important;
        }

        body[data-home-layout-cleanup="1"] .homepage-prompt-widget {
            margin-top: 22px !important;
            margin-bottom: 26px !important;
        }

        body[data-home-layout-cleanup="1"] .home-next7-section {
            max-width: 1120px;
            margin: 30px auto 48px;
            padding: 0 20px;
        }

        body[data-home-layout-cleanup="1"] .home-next7-heading {
            display: flex;
            justify-content: space-between;
            gap: 18px;
            align-items: end;
            margin-bottom: 14px;
        }

        body[data-home-layout-cleanup="1"] .home-next7-heading h2 {
            margin: 4px 0 0;
            color: var(--accent-color, #e8c65a);
            font-size: clamp(1.65rem, 4vw, 3rem);
        }

        body[data-home-layout-cleanup="1"] .home-next7-note {
            max-width: 390px;
            margin: 0;
            opacity: 0.72;
            text-align: right;
        }

        body[data-home-layout-cleanup="1"] .home-next7-table-wrap {
            border: 1px solid rgba(232, 198, 90, 0.22);
            border-radius: 16px;
            overflow: auto;
            background: rgba(255, 255, 255, 0.032);
        }

        body[data-home-layout-cleanup="1"] .home-next7-table {
            width: 100%;
            border-collapse: separate;
            border-spacing: 0;
            font-size: 0.92rem;
        }

        body[data-home-layout-cleanup="1"] .home-next7-table th,
        body[data-home-layout-cleanup="1"] .home-next7-table td {
            padding: 12px 14px;
            border-bottom: 1px solid rgba(255,255,255,0.08);
            text-align: left;
            vertical-align: top;
        }

        body[data-home-layout-cleanup="1"] .home-next7-table th {
            color: var(--accent-color, #e8c65a);
            text-transform: uppercase;
            letter-spacing: 0.1em;
            font-size: 0.72rem;
            background: rgba(0,0,0,0.28);
        }

        body[data-home-layout-cleanup="1"] .home-next7-table td strong {
            color: var(--accent-color, #e8c65a);
        }

        body[data-home-layout-cleanup="1"] .home-next7-table td small {
            display: block;
            margin-top: 3px;
            opacity: 0.7;
        }

        body[data-home-layout-cleanup="1"] .home-next7-table a {
            color: var(--accent-color, #e8c65a);
            font-weight: 900;
            text-decoration: none;
        }

        body[data-home-layout-cleanup="1"] .home-next7-empty {
            text-align: center;
            opacity: 0.76;
            padding: 22px !important;
        }

        @media (max-width: 800px) {
            body[data-home-layout-cleanup="1"] .home-next7-heading {
                display: grid;
            }

            body[data-home-layout-cleanup="1"] .home-next7-note {
                text-align: left;
            }

            body[data-home-layout-cleanup="1"] .home-next7-table {
                min-width: 720px;
            }
        }
    </style>

    <script>
        document.addEventListener("DOMContentLoaded", function () {
            document.body.setAttribute("data-home-layout-cleanup", "1");

            document.querySelectorAll("main section, .content-section").forEach(function (section) {
                const text = (section.innerText || "").toLowerCase();

                const isOldCalendarBlock =
                    text.includes("calendar") &&
                    text.includes("next up") &&
                    (
                        text.includes("submit what is missing") ||
                        text.includes("add calendar item") ||
                        text.includes("open calendar")
                    );

                if (isOldCalendarBlock) {
                    section.remove();
                }
            });
        });
    </script>
    """


@app.after_request
def h7_inject_home_layout_cleanup(response):
    try:
        if request.method != "GET":
            return response

        if request.path not in {"/", ""}:
            return response

        if response.status_code != 200:
            return response

        content_type = response.headers.get("Content-Type", "")
        if "text/html" not in content_type:
            return response

        html = response.get_data(as_text=True)

        if "data-home-next7" not in html:
            next7 = h7_next7_section()
            if "</main>" in html:
                html = html.replace("</main>", next7 + "\n</main>", 1)
            elif "</body>" in html:
                html = html.replace("</body>", next7 + "\n</body>", 1)
            else:
                html += next7

        if "data-home-layout-cleanup" not in html:
            cleanup = h7_home_layout_css_js()
            if "</body>" in html:
                html = html.replace("</body>", cleanup + "\n</body>", 1)
            else:
                html += cleanup

        response.set_data(html)
        response.headers["Content-Length"] = str(len(response.get_data()))
    except Exception as exc:
        print(f"HOME_LAYOUT_CLEANUP_FAILED: {type(exc).__name__}: {exc}")

    return response


def h7_calendar_rebuild_pin():
    return redirect("/")


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) in {"/calendar", "/events/calendar"}:
            app.view_functions[rule.endpoint] = h7_calendar_rebuild_pin
            print(f"CALENDAR PAGE PINNED FOR REBUILD: {rule.rule} -> {rule.endpoint}")

    print("HOME PROMPT VIDEO NEXT7 LAYOUT active")
except Exception as exc:
    print(f"HOME PROMPT VIDEO NEXT7 LAYOUT setup failed: {type(exc).__name__}: {exc}")

# --- FIX HOME PROMPT REMOVE MISSING BLOCK PATCH ---
# Hard home page cleanup:
# - server-side removes old Calendar / Next Up / Submit what is missing block
# - server-side inserts homepage prompt directly after <main>
# - keeps the Next 7 Days in LiteFeet section
# - hides old hero CTA buttons

import re as _fh_re


def fh_remove_old_home_missing_sections(html):
    sections = _fh_re.findall(r"<section\b[^>]*>.*?</section>", html, flags=_fh_re.IGNORECASE | _fh_re.DOTALL)

    for section in sections:
        plain = _fh_re.sub(r"<[^>]+>", " ", section)
        plain = _fh_re.sub(r"\s+", " ", plain).strip().lower()

        old_calendar_missing_block = (
            "next up" in plain
            and (
                "submit what is missing" in plain
                or "add calendar item" in plain
                or "open calendar" in plain
                or "no upcoming calendar items yet" in plain
            )
        )

        if old_calendar_missing_block:
            html = html.replace(section, "", 1)

    return html


def fh_remove_first_home_hero_actions(html):
    # removes the home hero CTA buttons without touching nav links
    match = _fh_re.search(
        r'<div class="hero-actions">.*?</div>',
        html,
        flags=_fh_re.IGNORECASE | _fh_re.DOTALL,
    )

    if match:
        html = html[:match.start()] + "" + html[match.end():]

    return html


def fh_prompt_widget_once():
    try:
        return hp_home_widget()
    except Exception as exc:
        print(f"FIX_HOME_PROMPT_WIDGET_FAILED: {type(exc).__name__}: {exc}")
        return ""


@app.after_request
def fh_force_home_prompt_and_remove_missing(response):
    try:
        if request.method != "GET":
            return response

        if request.path not in {"/", ""}:
            return response

        if response.status_code != 200:
            return response

        if "text/html" not in response.headers.get("Content-Type", ""):
            return response

        html = response.get_data(as_text=True)

        html = fh_remove_old_home_missing_sections(html)
        html = fh_remove_first_home_hero_actions(html)

        if "homepage-prompt-widget" not in html:
            widget = fh_prompt_widget_once()

            if widget:
                main_match = _fh_re.search(r"<main[^>]*>", html, flags=_fh_re.IGNORECASE)

                if main_match:
                    insert_at = main_match.end()
                    html = html[:insert_at] + "\n" + widget + "\n" + html[insert_at:]
                elif "</body>" in html:
                    html = html.replace("</body>", widget + "\n</body>", 1)
                else:
                    html = widget + html

        if "data-home-next7" not in html:
            try:
                next7 = h7_next7_section()
            except Exception as exc:
                print(f"FIX_HOME_NEXT7_FAILED: {type(exc).__name__}: {exc}")
                next7 = ""

            if next7:
                if "</main>" in html:
                    html = html.replace("</main>", next7 + "\n</main>", 1)
                elif "</body>" in html:
                    html = html.replace("</body>", next7 + "\n</body>", 1)
                else:
                    html += next7

        hard_css = """
        <style>
            body main > section:first-of-type .hero-actions,
            body .page-hero .hero-actions {
                display: none !important;
            }
        </style>
        """

        if "body .page-hero .hero-actions" not in html:
            html = html.replace("</body>", hard_css + "\n</body>", 1) if "</body>" in html else html + hard_css

        response.set_data(html)
        response.headers["Content-Length"] = str(len(response.get_data()))
    except Exception as exc:
        print(f"FIX_HOME_PROMPT_REMOVE_MISSING_FAILED: {type(exc).__name__}: {exc}")

    return response

# --- FINAL HOME PROMPT MISSING CLEANUP PATCH ---
# Home page final cleanup:
# - force the question prompt onto the top of the home page
# - remove "Add what the archive is missing"
# - remove old calendar/next-up home block if present
# - keep video playlist before Next 7 Days

import re as _fhp_re
import html as _fhp_html
import random as _fhp_random

try:
    from sqlalchemy import text as _fhp_text
except Exception:
    _fhp_text = text


def fhp_execute(query, params=None):
    params = params or {}
    with engine.begin() as conn:
        conn.execute(_fhp_text(query), params)


def fhp_fetch_all(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(_fhp_text(query), params).mappings().all()]
    except Exception:
        return []


def fhp_fetch_one(query, params=None):
    rows = fhp_fetch_all(query, params or {})
    return rows[0] if rows else None


def fhp_ensure_prompt_tables():
    if engine.dialect.name.startswith("postgres"):
        fhp_execute("""
            CREATE TABLE IF NOT EXISTS homepage_prompts (
                id SERIAL PRIMARY KEY,
                question TEXT NOT NULL,
                prompt_type TEXT DEFAULT 'question',
                is_active INTEGER DEFAULT 1,
                display_order INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                archived_at TEXT
            )
        """)

        fhp_execute("""
            CREATE TABLE IF NOT EXISTS homepage_prompt_answers (
                id SERIAL PRIMARY KEY,
                prompt_id INTEGER,
                question TEXT,
                answer_text TEXT NOT NULL,
                visitor_key TEXT,
                user_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
    else:
        fhp_execute("""
            CREATE TABLE IF NOT EXISTS homepage_prompts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                question TEXT NOT NULL,
                prompt_type TEXT DEFAULT 'question',
                is_active INTEGER DEFAULT 1,
                display_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                archived_at TEXT
            )
        """)

        fhp_execute("""
            CREATE TABLE IF NOT EXISTS homepage_prompt_answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prompt_id INTEGER,
                question TEXT,
                answer_text TEXT NOT NULL,
                visitor_key TEXT,
                user_id TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)


def fhp_seed_minimum_prompt():
    fhp_ensure_prompt_tables()

    existing = fhp_fetch_one("SELECT id FROM homepage_prompts LIMIT 1")

    if existing:
        return

    starter_questions = [
        "What is LiteFeet?",
        "Where did LiteFeet come from?",
        "What makes LiteFeet different from other dance styles?",
        "What LiteFeet moment should every new dancer know?",
        "What is missing from LiteFeet history online?",
    ]

    for index, question in enumerate(starter_questions, start=1):
        fhp_execute(
            """
            INSERT INTO homepage_prompts (
                question,
                prompt_type,
                is_active,
                display_order,
                created_at
            )
            VALUES (
                :question,
                'question',
                1,
                :display_order,
                CURRENT_TIMESTAMP
            )
            """,
            {
                "question": question,
                "display_order": index,
            },
        )


def fhp_pick_prompt():
    fhp_seed_minimum_prompt()

    prompts = fhp_fetch_all(
        """
        SELECT *
        FROM homepage_prompts
        WHERE is_active = 1
          AND archived_at IS NULL
        ORDER BY display_order ASC, id ASC
        LIMIT 500
        """
    )

    if not prompts:
        return None

    answered = set(str(x) for x in session.get("homepage_prompt_answered_ids", []))
    available = [p for p in prompts if str(p.get("id")) not in answered]

    if not available:
        available = prompts

    return _fhp_random.choice(available)


def fhp_escape(value):
    return _fhp_html.escape(str(value or ""), quote=True)


def fhp_prompt_widget():
    try:
        if session.get("homepage_prompt_answered_once") and not session.get("homepage_prompt_answer_more"):
            return """
            <section class="homepage-prompt-widget final-home-prompt-widget">
                <div class="homepage-prompt-inner">
                    <div>
                        <p class="eyebrow">LiteFeet Ledger Question</p>
                        <h2>Thanks for adding your answer.</h2>
                        <p>Your response was saved for Ledger review.</p>
                    </div>
                    <a class="button secondary homepage-answer-more-button" href="/home-prompt/more">Answer more</a>
                </div>
            </section>
            """ + fhp_prompt_css()

        session.pop("homepage_prompt_answer_more", None)

        prompt = fhp_pick_prompt()

        if not prompt:
            return ""

        prompt_id = fhp_escape(prompt.get("id"))
        question = fhp_escape(prompt.get("question"))

        return f"""
        <section class="homepage-prompt-widget final-home-prompt-widget">
            <div class="homepage-prompt-inner">
                <div class="homepage-prompt-copy">
                    <p class="eyebrow">LiteFeet Ledger Question</p>
                    <h2>{question}</h2>
                    <p>Answer one community question. Your response helps build the Ledger with real LiteFeet knowledge.</p>
                </div>

                <form method="post" action="/home-prompt/answer" class="homepage-prompt-form">
                    <input type="hidden" name="prompt_id" value="{prompt_id}">
                    <textarea name="answer_text" rows="4" placeholder="Type your answer here..." required></textarea>
                    <div class="homepage-prompt-actions">
                        <button class="button primary" type="submit">Submit answer</button>
                        <a class="button secondary homepage-answer-more-button" href="/home-prompt/more">Answer more</a>
                    </div>
                </form>
            </div>
        </section>
        """ + fhp_prompt_css()
    except Exception as exc:
        print(f"FINAL_HOME_PROMPT_WIDGET_FAILED: {type(exc).__name__}: {exc}")
        return ""


def fhp_prompt_css():
    return """
    <style>
        .final-home-prompt-widget {
            max-width: 1120px;
            margin: 24px auto 34px;
            padding: 0 20px;
        }

        .final-home-prompt-widget .homepage-prompt-inner {
            border: 1px solid rgba(232, 198, 90, 0.28);
            background: radial-gradient(circle at top left, rgba(232, 198, 90, 0.14), rgba(255,255,255,0.035) 36%, rgba(0,0,0,0.22));
            border-radius: 20px;
            padding: 22px;
            display: grid;
            grid-template-columns: minmax(0, 0.9fr) minmax(0, 1.1fr);
            gap: 20px;
            align-items: start;
            box-shadow: 0 20px 55px rgba(0,0,0,0.22);
        }

        .final-home-prompt-widget h2 {
            margin: 4px 0 8px;
            color: var(--accent-color, #e8c65a);
            font-size: clamp(1.55rem, 3vw, 2.4rem);
            line-height: 1.08;
        }

        .final-home-prompt-widget p {
            margin: 0;
            opacity: 0.82;
        }

        .homepage-prompt-form {
            display: grid;
            gap: 12px;
        }

        .homepage-prompt-form textarea {
            width: 100%;
            min-height: 126px;
            border-radius: 14px;
            border: 1px solid rgba(232, 198, 90, 0.34);
            background: rgba(0, 0, 0, 0.32);
            color: #fff;
            padding: 12px;
            font: inherit;
            resize: vertical;
        }

        .homepage-prompt-actions {
            display: flex;
            gap: 10px;
            flex-wrap: wrap;
            justify-content: flex-end;
        }

        @media (max-width: 800px) {
            .final-home-prompt-widget .homepage-prompt-inner {
                grid-template-columns: 1fr;
            }

            .homepage-prompt-actions .button,
            .homepage-answer-more-button {
                width: 100%;
                justify-content: center;
            }
        }
    </style>
    """


def fhp_remove_containing_block(html, phrase):
    lowered = html.lower()
    phrase = phrase.lower()

    index = lowered.find(phrase)

    if index == -1:
        return html

    # Prefer removing the full section containing the phrase.
    section_start = lowered.rfind("<section", 0, index)
    section_end = lowered.find("</section>", index)

    if section_start != -1 and section_end != -1:
        return html[:section_start] + html[section_end + len("</section>"):]

    # Fallback: remove the nearest card/div block.
    div_start = lowered.rfind("<div", 0, index)
    div_end = lowered.find("</div>", index)

    if div_start != -1 and div_end != -1:
        return html[:div_start] + html[div_end + len("</div>"):]

    return html


def fhp_remove_old_home_blocks(html):
    phrases = [
        "add what the archive is missing",
        "submit what is missing",
        "add calendar item",
        "open calendar",
        "no upcoming calendar items yet",
    ]

    for phrase in phrases:
        while phrase in html.lower():
            new_html = fhp_remove_containing_block(html, phrase)

            if new_html == html:
                break

            html = new_html

    return html


def fhp_remove_duplicate_or_old_prompt(html):
    # Remove old broken prompt/widget duplicates, then we insert one clean prompt.
    blocks = _fhp_re.findall(
        r"<section\b[^>]*(?:homepage-prompt-widget|final-home-prompt-widget)[^>]*>.*?</section>",
        html,
        flags=_fhp_re.IGNORECASE | _fhp_re.DOTALL,
    )

    for block in blocks:
        html = html.replace(block, "", 1)

    return html


def fhp_insert_prompt_before_first_real_section(html):
    widget = fhp_prompt_widget()

    if not widget:
        return html

    main_match = _fhp_re.search(r"<main[^>]*>", html, flags=_fhp_re.IGNORECASE)

    if main_match:
        insert_at = main_match.end()
        return html[:insert_at] + "\n" + widget + "\n" + html[insert_at:]

    body_match = _fhp_re.search(r"<body[^>]*>", html, flags=_fhp_re.IGNORECASE)

    if body_match:
        insert_at = body_match.end()
        return html[:insert_at] + "\n" + widget + "\n" + html[insert_at:]

    return widget + html


@app.after_request
def fhp_final_home_prompt_cleanup(response):
    try:
        if request.method != "GET":
            return response

        if request.path not in {"/", ""}:
            return response

        if response.status_code != 200:
            return response

        if "text/html" not in response.headers.get("Content-Type", ""):
            return response

        html = response.get_data(as_text=True)

        html = fhp_remove_old_home_blocks(html)
        html = fhp_remove_duplicate_or_old_prompt(html)
        html = fhp_insert_prompt_before_first_real_section(html)

        response.set_data(html)
        response.headers["Content-Length"] = str(len(response.get_data()))
    except Exception as exc:
        print(f"FINAL_HOME_PROMPT_CLEANUP_FAILED: {type(exc).__name__}: {exc}")

    return response


try:
    fhp_seed_minimum_prompt()
    print("FINAL HOME PROMPT MISSING CLEANUP active")
except Exception as exc:
    print(f"FINAL HOME PROMPT MISSING CLEANUP setup failed: {type(exc).__name__}: {exc}")

# --- CLEAN HOME SOURCE ORDER PATCH ---
# Home source order:
# - disable old stacked home after_request handlers
# - remove old prompt/next7 duplicates from rendered home
# - order home as:
#   1. A living archive
#   2. Prompt
#   3. Next 7 Days in LiteFeet
#   4. Ledger Video Playlist

import re as _cho_re


def cho_disable_old_home_after_request_handlers():
    old_names = {
        "hp_inject_homepage_prompt",
        "h7_inject_home_layout_cleanup",
        "fh_force_home_prompt_and_remove_missing",
        "fhp_final_home_prompt_cleanup",
    }

    try:
        funcs = app.after_request_funcs.get(None, [])
        kept = []

        for func in funcs:
            if getattr(func, "__name__", "") not in old_names:
                kept.append(func)

        app.after_request_funcs[None] = kept
        print("Clean home order disabled old home after_request handlers.")
    except Exception as exc:
        print(f"CLEAN_HOME_DISABLE_OLD_HANDLERS_FAILED: {type(exc).__name__}: {exc}")


cho_disable_old_home_after_request_handlers()


def cho_strip_sections_by_class_or_text(html):
    sections = _cho_re.findall(
        r"<section\b[^>]*>.*?</section>",
        html,
        flags=_cho_re.IGNORECASE | _cho_re.DOTALL,
    )

    remove_phrases = [
        "litefeet ledger question",
        "next 7 days in litefeet",
        "add what the archive is missing",
        "submit what is missing",
        "no upcoming calendar items yet",
        "add calendar item",
        "open calendar",
    ]

    remove_classes = [
        "homepage-prompt-widget",
        "final-home-prompt-widget",
        "home-next7-section",
        "home-calendar-preview",
    ]

    for section in sections:
        lower = section.lower()

        should_remove = any(item in lower for item in remove_classes)
        should_remove = should_remove or any(item in lower for item in remove_phrases)

        if should_remove:
            html = html.replace(section, "", 1)

    return html


def cho_prompt_widget():
    try:
        return fhp_prompt_widget()
    except Exception:
        try:
            return hp_home_widget()
        except Exception as exc:
            print(f"CLEAN_HOME_PROMPT_WIDGET_FAILED: {type(exc).__name__}: {exc}")
            return ""


def cho_next7_widget():
    try:
        section = h7_next7_section()
    except Exception as exc:
        print(f"CLEAN_HOME_NEXT7_WIDGET_FAILED: {type(exc).__name__}: {exc}")
        return ""

    return section + """
    <style>
        .home-next7-section {
            max-width: 1120px;
            margin: 26px auto 42px;
            padding: 0 20px;
        }

        .home-next7-heading {
            display: flex;
            justify-content: space-between;
            gap: 18px;
            align-items: end;
            margin-bottom: 14px;
        }

        .home-next7-heading h2 {
            margin: 4px 0 0;
            color: var(--accent-color, #e8c65a);
            font-size: clamp(1.65rem, 4vw, 3rem);
        }

        .home-next7-note {
            max-width: 390px;
            margin: 0;
            opacity: 0.72;
            text-align: right;
        }

        .home-next7-table-wrap {
            border: 1px solid rgba(232, 198, 90, 0.22);
            border-radius: 16px;
            overflow: auto;
            background: rgba(255, 255, 255, 0.032);
        }

        .home-next7-table {
            width: 100%;
            border-collapse: separate;
            border-spacing: 0;
            font-size: 0.92rem;
        }

        .home-next7-table th,
        .home-next7-table td {
            padding: 12px 14px;
            border-bottom: 1px solid rgba(255,255,255,0.08);
            text-align: left;
            vertical-align: top;
        }

        .home-next7-table th {
            color: var(--accent-color, #e8c65a);
            text-transform: uppercase;
            letter-spacing: 0.1em;
            font-size: 0.72rem;
            background: rgba(0,0,0,0.28);
        }

        .home-next7-table td strong {
            color: var(--accent-color, #e8c65a);
        }

        .home-next7-table td small {
            display: block;
            margin-top: 3px;
            opacity: 0.7;
        }

        .home-next7-table a {
            color: var(--accent-color, #e8c65a);
            font-weight: 900;
            text-decoration: none;
        }

        .home-next7-empty {
            text-align: center;
            opacity: 0.76;
            padding: 22px !important;
        }

        @media (max-width: 800px) {
            .home-next7-heading {
                display: grid;
            }

            .home-next7-note {
                text-align: left;
            }

            .home-next7-table {
                min-width: 720px;
            }
        }
    </style>
    """


def cho_find_hero_section(html):
    sections = _cho_re.findall(
        r"<section\b[^>]*>.*?</section>",
        html,
        flags=_cho_re.IGNORECASE | _cho_re.DOTALL,
    )

    for section in sections:
        plain = _cho_re.sub(r"<[^>]+>", " ", section)
        plain = _cho_re.sub(r"\s+", " ", plain).strip().lower()

        if "a living archive for litefeet history" in plain:
            return section

    return ""


@app.after_request
def cho_clean_home_order(response):
    try:
        if request.method != "GET":
            return response

        if request.path not in {"/", ""}:
            return response

        if response.status_code != 200:
            return response

        if "text/html" not in response.headers.get("Content-Type", ""):
            return response

        html = response.get_data(as_text=True)

        html = cho_strip_sections_by_class_or_text(html)

        # Remove the first hero-actions block from home only.
        html = _cho_re.sub(
            r'\s*<div class="hero-actions">.*?</div>\s*',
            "\n",
            html,
            count=1,
            flags=_cho_re.IGNORECASE | _cho_re.DOTALL,
        )

        hero = cho_find_hero_section(html)
        insert = "\n" + cho_prompt_widget() + "\n" + cho_next7_widget() + "\n"

        if hero:
            html = html.replace(hero, hero + insert, 1)
        else:
            main_match = _cho_re.search(r"<main[^>]*>", html, flags=_cho_re.IGNORECASE)

            if main_match:
                at = main_match.end()
                html = html[:at] + insert + html[at:]
            else:
                html = insert + html

        response.set_data(html)
        response.headers["Content-Length"] = str(len(response.get_data()))
    except Exception as exc:
        print(f"CLEAN_HOME_ORDER_FAILED: {type(exc).__name__}: {exc}")

    return response


print("CLEAN HOME SOURCE ORDER active")

# --- DANCERS CHOICE AUGUST 2023 OFFICIAL AWARDS PATCH ---
# Dancer’s Choice Awards — August 2023:
# - uses official PDF certificate winners only
# - does not import raw votes
# - does not display vote totals
# - Best Team Video is stored as co-winners: Bombsquad + 2Crafty
# - replaces previous August 2023 Dancer's Choice records with official PDF records

import json as _dca_json
from pathlib import Path as _dca_Path

try:
    from sqlalchemy import text as _dca_text
except Exception:
    _dca_text = text


DCA_IMPORT_PATH = _dca_Path("data/imports/dancers_choice_august_2023_official_results.json")
DCA_AWARD_SHOW = "Dancer’s Choice Awards — August 2023"
DCA_AWARD_YEAR = "2023"
DCA_ORGANIZER = "Dancer’s Choice Awards"
DCA_SOURCE = "Dancer’s Choice August 2023 Results.pdf"


def dca_execute(query, params=None):
    params = params or {}
    with engine.begin() as conn:
        conn.execute(_dca_text(query), params)


def dca_fetch_all(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(_dca_text(query), params).mappings().all()]
    except Exception as exc:
        print(f"DCA_FETCH_FAILED: {type(exc).__name__}: {exc}")
        return []


def dca_fetch_one(query, params=None):
    rows = dca_fetch_all(query, params or {})
    return rows[0] if rows else None


def dca_is_admin():
    try:
        if session.get("admin_logged_in") or session.get("is_admin"):
            return True
        if str(session.get("user_role") or "").lower() == "admin":
            return True
    except Exception:
        pass

    try:
        user_obj = current_user() if callable(current_user) else current_user
        if isinstance(user_obj, dict):
            return str(user_obj.get("role") or "").lower() == "admin"
        return bool(getattr(user_obj, "is_admin", False))
    except Exception:
        return False


def dca_admin_gate():
    if dca_is_admin():
        return None
    return redirect("/admin/login")


def dca_ensure_award_records():
    dca_execute("""
        CREATE TABLE IF NOT EXISTS award_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            award_year TEXT,
            organizer TEXT,
            award_show TEXT,
            category TEXT,
            nominee_name TEXT,
            winner_name TEXT,
            result_status TEXT,
            source_url TEXT,
            notes TEXT,
            review_status TEXT,
            submitter_name TEXT,
            submitter_contact TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT
        )
    """)


def dca_official_results():
    if not DCA_IMPORT_PATH.exists():
        return []

    rows = _dca_json.loads(DCA_IMPORT_PATH.read_text(errors="replace"))

    for row in rows:
        row.setdefault("result_status", "official_winner")
        row.setdefault("affiliation", "")
        row.setdefault("location", "")

    return rows


def dca_existing_rows():
    dca_ensure_award_records()

    return dca_fetch_all(
        """
        SELECT *
        FROM award_records
        WHERE award_year = :award_year
          AND (
                lower(award_show) LIKE '%dancer%choice%'
             OR lower(organizer) LIKE '%dancer%choice%'
          )
        ORDER BY category ASC, winner_name ASC, id ASC
        """,
        {"award_year": DCA_AWARD_YEAR},
    )


def dca_replace_official_records():
    dca_ensure_award_records()

    results = dca_official_results()

    dca_execute(
        """
        DELETE FROM award_records
        WHERE award_year = :award_year
          AND (
                lower(award_show) LIKE '%dancer%choice%'
             OR lower(organizer) LIKE '%dancer%choice%'
             OR lower(notes) LIKE '%dancer’s choice august 2023%'
             OR lower(notes) LIKE '%dancer''s choice august 2023%'
          )
        """,
        {"award_year": DCA_AWARD_YEAR},
    )

    for row in results:
        notes_bits = [
            "Official PDF certificate result.",
            f"Source: {DCA_SOURCE}, page {row.get('page')}.",
            "Raw nomination/vote spreadsheet data intentionally not used for official Ledger result.",
        ]

        if row.get("category") == "Best Team Video":
            notes_bits.append("Official co-winner category.")

        if row.get("affiliation"):
            notes_bits.append(f"Affiliation/team: {row.get('affiliation')}.")

        if row.get("location"):
            notes_bits.append(f"Location: {row.get('location')}.")

        dca_execute(
            """
            INSERT INTO award_records (
                award_year,
                organizer,
                award_show,
                category,
                nominee_name,
                winner_name,
                result_status,
                source_url,
                notes,
                review_status,
                submitter_name,
                submitter_contact,
                created_at,
                updated_at
            )
            VALUES (
                :award_year,
                :organizer,
                :award_show,
                :category,
                :nominee_name,
                :winner_name,
                :result_status,
                :source_url,
                :notes,
                'approved',
                'Admin import',
                '',
                CURRENT_TIMESTAMP,
                CURRENT_TIMESTAMP
            )
            """,
            {
                "award_year": DCA_AWARD_YEAR,
                "organizer": DCA_ORGANIZER,
                "award_show": DCA_AWARD_SHOW,
                "category": row.get("category"),
                "nominee_name": row.get("winner"),
                "winner_name": row.get("winner"),
                "result_status": row.get("result_status") or "official_winner",
                "source_url": f"{DCA_SOURCE}#page={row.get('page')}",
                "notes": " ".join(notes_bits),
            },
        )

    return len(results)


def admin_dancers_choice_2023_import():
    gate = dca_admin_gate()
    if gate:
        return gate

    if request.method == "POST":
        action = str(request.form.get("action") or "").strip().lower()

        if action == "replace_seed":
            dca_replace_official_records()

        return redirect("/admin/imports/dancers-choice-2023")

    official_results = dca_official_results()
    existing = dca_existing_rows()

    official_count = len(official_results)
    existing_count = len(existing)
    categories = sorted({row.get("category") for row in official_results if row.get("category")})
    co_winners = [row for row in official_results if row.get("result_status") == "official_co_winner"]

    return render_template(
        "admin_dancers_choice_2023_import.html",
        official_results=official_results,
        existing_records=existing,
        official_count=official_count,
        existing_count=existing_count,
        category_count=len(categories),
        co_winners=co_winners,
        award_show=DCA_AWARD_SHOW,
        award_year=DCA_AWARD_YEAR,
        source_name=DCA_SOURCE,
    )


try:
    dca_ensure_award_records()

    if "admin_dancers_choice_2023_import" not in app.view_functions:
        app.add_url_rule(
            "/admin/imports/dancers-choice-2023",
            "admin_dancers_choice_2023_import",
            admin_dancers_choice_2023_import,
            methods=["GET", "POST"],
        )

    print("DANCERS CHOICE AUGUST 2023 OFFICIAL AWARDS active")
except Exception as exc:
    print(f"DANCERS CHOICE AUGUST 2023 OFFICIAL AWARDS setup failed: {type(exc).__name__}: {exc}")

# --- AWARDS SUBNAV LITEFEET DCA PATCH ---
# Public Awards structure:
# - /awards defaults to LiteFeet Awards
# - /awards/litefeet
# - /awards/dancers-choice
# - Dancer's Choice records stay separated from LiteFeet Awards

def award_subnav_is_dancers_choice(row):
    text = " ".join([
        str(row.get("award_show") or ""),
        str(row.get("organizer") or ""),
        str(row.get("notes") or ""),
    ]).lower()

    return "dancer" in text and "choice" in text


def award_subnav_fetch_records():
    records = []

    try:
        records = phase8_fetch_award_records()
    except Exception:
        records = []

    if not records:
        try:
            records = fetch_all(
                """
                SELECT *
                FROM award_records
                ORDER BY
                    award_year DESC,
                    award_show ASC,
                    category ASC,
                    winner_name ASC,
                    id DESC
                """
            )
        except Exception as exc:
            print(f"AWARDS_SUBNAV_FETCH_FAILED: {type(exc).__name__}: {exc}")
            records = []

    return [dict(row) for row in records]


def award_subnav_filter_records(records, scope):
    scope = (scope or "litefeet").strip().lower()

    if scope == "dancers-choice":
        return [row for row in records if award_subnav_is_dancers_choice(row)]

    if scope == "litefeet":
        return [row for row in records if not award_subnav_is_dancers_choice(row)]

    return records


def award_subnav_search(records, query):
    query = (query or "").strip().lower()

    if not query:
        return records

    filtered = []

    for row in records:
        text = " ".join([
            str(row.get("award_year") or ""),
            str(row.get("organizer") or ""),
            str(row.get("award_show") or ""),
            str(row.get("category") or ""),
            str(row.get("nominee_name") or ""),
            str(row.get("winner_name") or ""),
            str(row.get("result_status") or ""),
            str(row.get("review_status") or ""),
        ]).lower()

        if query in text:
            filtered.append(row)

    return filtered


def awards_subnav_page(scope="litefeet"):
    all_records = award_subnav_fetch_records()
    scoped_records = award_subnav_filter_records(all_records, scope)
    scoped_records = award_subnav_search(scoped_records, request.args.get("q", ""))

    dancers_choice_count = len(award_subnav_filter_records(all_records, "dancers-choice"))
    litefeet_count = len(award_subnav_filter_records(all_records, "litefeet"))

    return ledger_try_render(
        "awards.html",
        page_title="Awards",
        award_records=scoped_records,
        awards=scoped_records,
        records=scoped_records,
        award_scope=scope,
        active_award_tab=scope,
        selected_query=request.args.get("q", ""),
        selected_view=request.args.get("view", "cards"),
        dancers_choice_count=dancers_choice_count,
        litefeet_count=litefeet_count,
        total_award_count=len(all_records),
        error=None,
    )


def awards_public_litefeet():
    return awards_subnav_page("litefeet")


def awards_public_dancers_choice():
    return awards_subnav_page("dancers-choice")


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/awards":
            app.view_functions[rule.endpoint] = awards_public_litefeet
            print(f"AWARDS SUBNAV active: /awards -> {rule.endpoint}")

    if "awards_public_litefeet" not in app.view_functions:
        app.add_url_rule(
            "/awards/litefeet",
            "awards_public_litefeet",
            awards_public_litefeet,
            methods=["GET"],
        )

    if "awards_public_dancers_choice" not in app.view_functions:
        app.add_url_rule(
            "/awards/dancers-choice",
            "awards_public_dancers_choice",
            awards_public_dancers_choice,
            methods=["GET"],
        )

    print("AWARDS SUBNAV LITEFEET DCA active")
except Exception as exc:
    print(f"AWARDS SUBNAV LITEFEET DCA setup failed: {type(exc).__name__}: {exc}")

# --- DCA NOMINEE PUBLIC VOTE COUNTS PATCH ---
# Dancer’s Choice Awards public nominee vote display:
# - seeds public nominee vote counts from CSV
# - shows DCA categories under /awards/dancers-choice
# - shows every nominee and vote count
# - does not show raw/fixed/adjusted/audit/PDF page language publicly

import csv as _dnav_csv
from pathlib import Path as _dnav_Path

try:
    from sqlalchemy import text as _dnav_text
except Exception:
    _dnav_text = text


DCA_NOMINEE_CSV = _dnav_Path("data/imports/dancers_choice_august_2023_all_nominee_fixed_votes.csv")
DCA_NOMINEE_AWARD_SHOW = "Dancer’s Choice Awards — August 2023"
DCA_NOMINEE_YEAR = "2023"


def dnav_execute(query, params=None):
    params = params or {}
    with engine.begin() as conn:
        conn.execute(_dnav_text(query), params)


def dnav_fetch_all(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(_dnav_text(query), params).mappings().all()]
    except Exception as exc:
        print(f"DCA_NOMINEE_FETCH_FAILED: {type(exc).__name__}: {exc}")
        return []


def dnav_fetch_one(query, params=None):
    rows = dnav_fetch_all(query, params or {})
    return rows[0] if rows else None


def dnav_ensure_table():
    if engine.dialect.name.startswith("postgres"):
        dnav_execute("""
            CREATE TABLE IF NOT EXISTS award_nominee_votes (
                id SERIAL PRIMARY KEY,
                award_year TEXT,
                award_show TEXT,
                category TEXT,
                rank INTEGER,
                nominee_name TEXT,
                public_vote_count INTEGER,
                result_status TEXT,
                public_status TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
    else:
        dnav_execute("""
            CREATE TABLE IF NOT EXISTS award_nominee_votes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                award_year TEXT,
                award_show TEXT,
                category TEXT,
                rank INTEGER,
                nominee_name TEXT,
                public_vote_count INTEGER,
                result_status TEXT,
                public_status TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

    dnav_execute("CREATE INDEX IF NOT EXISTS idx_award_nominee_votes_show ON award_nominee_votes (award_show)")
    dnav_execute("CREATE INDEX IF NOT EXISTS idx_award_nominee_votes_category ON award_nominee_votes (category)")
    dnav_execute("CREATE INDEX IF NOT EXISTS idx_award_nominee_votes_status ON award_nominee_votes (result_status)")


def dnav_int(value, default=0):
    try:
        if value in [None, ""]:
            return default
        return int(float(value))
    except Exception:
        return default


def dnav_seed_from_csv(replace=True):
    dnav_ensure_table()

    if not DCA_NOMINEE_CSV.exists():
        print(f"DCA nominee CSV missing: {DCA_NOMINEE_CSV}")
        return 0

    if replace:
        dnav_execute(
            """
            DELETE FROM award_nominee_votes
            WHERE award_year = :award_year
              AND lower(award_show) LIKE '%dancer%choice%'
            """,
            {"award_year": DCA_NOMINEE_YEAR},
        )

    inserted = 0

    with DCA_NOMINEE_CSV.open(newline="", encoding="utf-8-sig") as handle:
        reader = _dnav_csv.DictReader(handle)

        for row in reader:
            award_show = row.get("Award Show") or DCA_NOMINEE_AWARD_SHOW
            category = row.get("Category") or ""
            nominee = row.get("Nominee") or ""

            if not category or not nominee:
                continue

            dnav_execute(
                """
                INSERT INTO award_nominee_votes (
                    award_year,
                    award_show,
                    category,
                    rank,
                    nominee_name,
                    public_vote_count,
                    result_status,
                    public_status,
                    created_at,
                    updated_at
                )
                VALUES (
                    :award_year,
                    :award_show,
                    :category,
                    :rank,
                    :nominee_name,
                    :public_vote_count,
                    :result_status,
                    :public_status,
                    CURRENT_TIMESTAMP,
                    CURRENT_TIMESTAMP
                )
                """,
                {
                    "award_year": DCA_NOMINEE_YEAR,
                    "award_show": award_show,
                    "category": category,
                    "rank": dnav_int(row.get("Rank")),
                    "nominee_name": nominee,
                    "public_vote_count": dnav_int(row.get("Fixed Public Votes")),
                    "result_status": row.get("Official Result") or "nominee",
                    "public_status": row.get("Public Status") or "official_pdf_category",
                },
            )

            inserted += 1

    return inserted


def dnav_count_rows():
    dnav_ensure_table()

    row = dnav_fetch_one(
        """
        SELECT COUNT(*) AS count
        FROM award_nominee_votes
        WHERE award_year = :award_year
          AND lower(award_show) LIKE '%dancer%choice%'
        """,
        {"award_year": DCA_NOMINEE_YEAR},
    )

    return dnav_int(row.get("count") if row else 0)


def dnav_seed_if_empty():
    try:
        if dnav_count_rows() == 0 and DCA_NOMINEE_CSV.exists():
            count = dnav_seed_from_csv(replace=True)
            print(f"DCA nominee vote counts seeded: {count}")
    except Exception as exc:
        print(f"DCA_NOMINEE_SEED_IF_EMPTY_FAILED: {type(exc).__name__}: {exc}")


def dnav_vote_groups():
    dnav_ensure_table()
    dnav_seed_if_empty()

    rows = dnav_fetch_all(
        """
        SELECT *
        FROM award_nominee_votes
        WHERE award_year = :award_year
          AND lower(award_show) LIKE '%dancer%choice%'
        ORDER BY
            category ASC,
            rank ASC,
            public_vote_count DESC,
            nominee_name ASC
        """,
        {"award_year": DCA_NOMINEE_YEAR},
    )

    groups_by_category = {}

    for row in rows:
        category = row.get("category") or "Uncategorized"
        groups_by_category.setdefault(category, [])
        groups_by_category[category].append(row)

    groups = []

    for category, nominees in groups_by_category.items():
        winners = [
            nominee for nominee in nominees
            if str(nominee.get("result_status") or "").lower() in {"official_winner", "official_co_winner"}
        ]

        groups.append({
            "category": category,
            "nominees": nominees,
            "winners": winners,
            "is_co_winner": len(winners) > 1 or any(str(w.get("result_status") or "").lower() == "official_co_winner" for w in winners),
        })

    return groups


def dnav_public_dca_awards():
    groups = dnav_vote_groups()

    return ledger_try_render(
        "awards.html",
        page_title="Dancer’s Choice Awards",
        award_records=[],
        awards=[],
        records=[],
        dca_vote_groups=groups,
        award_scope="dancers-choice",
        active_award_tab="dancers-choice",
        selected_query=request.args.get("q", ""),
        selected_view=request.args.get("view", "cards"),
        dancers_choice_count=len(groups),
        litefeet_count=0,
        total_award_count=len(groups),
        error=None,
    )


def dnav_public_litefeet_awards():
    records = []

    try:
        records = award_subnav_filter_records(award_subnav_fetch_records(), "litefeet")
    except Exception:
        try:
            records = phase8_fetch_award_records()
        except Exception:
            records = []

    dca_count = len(dnav_vote_groups())

    return ledger_try_render(
        "awards.html",
        page_title="LiteFeet Awards",
        award_records=records,
        awards=records,
        records=records,
        dca_vote_groups=[],
        award_scope="litefeet",
        active_award_tab="litefeet",
        selected_query=request.args.get("q", ""),
        selected_view=request.args.get("view", "cards"),
        dancers_choice_count=dca_count,
        litefeet_count=len(records),
        total_award_count=len(records) + dca_count,
        error=None,
    )


def dnav_admin_seed_votes():
    try:
        if not (session.get("admin_logged_in") or session.get("is_admin") or str(session.get("user_role") or "").lower() == "admin"):
            return redirect("/admin/login")
    except Exception:
        return redirect("/admin/login")

    count = dnav_seed_from_csv(replace=True)
    return f"Seeded {count} Dancer’s Choice nominee vote rows. <a href='/awards/dancers-choice'>View Dancer’s Choice Awards</a>"


try:
    dnav_ensure_table()
    dnav_seed_if_empty()

    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/awards":
            app.view_functions[rule.endpoint] = dnav_public_litefeet_awards
            print(f"DCA nominee votes active: /awards -> {rule.endpoint}")

        if str(rule.rule) == "/awards/litefeet":
            app.view_functions[rule.endpoint] = dnav_public_litefeet_awards
            print(f"DCA nominee votes active: /awards/litefeet -> {rule.endpoint}")

        if str(rule.rule) == "/awards/dancers-choice":
            app.view_functions[rule.endpoint] = dnav_public_dca_awards
            print(f"DCA nominee votes active: /awards/dancers-choice -> {rule.endpoint}")

    if "dnav_admin_seed_votes" not in app.view_functions:
        app.add_url_rule(
            "/admin/imports/dancers-choice-votes-2023",
            "dnav_admin_seed_votes",
            dnav_admin_seed_votes,
            methods=["GET", "POST"],
        )

    print("DCA NOMINEE PUBLIC VOTE COUNTS active")
except Exception as exc:
    print(f"DCA NOMINEE PUBLIC VOTE COUNTS setup failed: {type(exc).__name__}: {exc}")

# --- DCA NOMINEE VOTES PUBLIC PATCH ---
# Dancer’s Choice Awards:
# - reads public nominee vote counts from CSV
# - shows all nominees + vote counts under /awards/dancers-choice
# - keeps LiteFeet Awards separate
# - public page does not show raw/fixed/adjusted/audit language

import csv as _dcav_csv
from collections import OrderedDict as _dcav_OrderedDict
from pathlib import Path as _dcav_Path

DCA_PUBLIC_VOTES_CSV = _dcav_Path("data/imports/dancers_choice_august_2023_all_nominee_fixed_votes.csv")


def dcav_int(value, default=0):
    try:
        if value in [None, ""]:
            return default
        return int(float(value))
    except Exception:
        return default


def dcav_load_vote_rows():
    if not DCA_PUBLIC_VOTES_CSV.exists():
        return []

    rows = []

    with DCA_PUBLIC_VOTES_CSV.open(newline="", encoding="utf-8-sig") as handle:
        reader = _dcav_csv.DictReader(handle)

        for row in reader:
            category = (row.get("Category") or "").strip()
            nominee = (row.get("Nominee") or "").strip()

            if not category or not nominee:
                continue

            rows.append({
                "award_show": (row.get("Award Show") or "Dancer’s Choice Awards — August 2023").strip(),
                "category": category,
                "rank": dcav_int(row.get("Rank")),
                "nominee_name": nominee,
                "votes": dcav_int(row.get("Fixed Public Votes")),
                "result_status": (row.get("Official Result") or "nominee").strip(),
                "public_status": (row.get("Public Status") or "").strip(),
            })

    return rows


def dcav_vote_groups(query=""):
    query = (query or "").strip().lower()
    rows = dcav_load_vote_rows()
    grouped = _dcav_OrderedDict()

    for row in rows:
        text = " ".join([
            row.get("category", ""),
            row.get("nominee_name", ""),
            row.get("award_show", ""),
        ]).lower()

        if query and query not in text:
            continue

        grouped.setdefault(row["category"], [])
        grouped[row["category"]].append(row)

    groups = []

    for category, nominees in grouped.items():
        nominees.sort(key=lambda item: (dcav_int(item.get("rank")), -dcav_int(item.get("votes")), item.get("nominee_name", "")))

        winners = [
            nominee for nominee in nominees
            if str(nominee.get("result_status") or "").lower() in {"official_winner", "official_co_winner"}
        ]

        groups.append({
            "category": category,
            "nominees": nominees,
            "winners": winners,
            "is_co_winner": len(winners) > 1 or any(str(w.get("result_status") or "").lower() == "official_co_winner" for w in winners),
        })

    return groups


def dcav_fetch_litefeet_awards():
    try:
        records = award_subnav_fetch_records()
        return award_subnav_filter_records(records, "litefeet")
    except Exception:
        pass

    try:
        return phase8_fetch_award_records()
    except Exception:
        return []


def dcav_public_dancers_choice_awards():
    groups = dcav_vote_groups(request.args.get("q", ""))

    return ledger_try_render(
        "awards.html",
        page_title="Dancer’s Choice Awards",
        award_records=[],
        awards=[],
        records=[],
        dca_vote_groups=groups,
        active_award_tab="dancers-choice",
        award_scope="dancers-choice",
        selected_query=request.args.get("q", ""),
        selected_view=request.args.get("view", "cards"),
        dancers_choice_count=len(dcav_vote_groups("")),
        litefeet_count=len(dcav_fetch_litefeet_awards()),
        total_award_count=len(dcav_vote_groups("")) + len(dcav_fetch_litefeet_awards()),
        error=None,
    )


def dcav_public_litefeet_awards():
    records = dcav_fetch_litefeet_awards()

    return ledger_try_render(
        "awards.html",
        page_title="LiteFeet Awards",
        award_records=records,
        awards=records,
        records=records,
        dca_vote_groups=[],
        active_award_tab="litefeet",
        award_scope="litefeet",
        selected_query=request.args.get("q", ""),
        selected_view=request.args.get("view", "cards"),
        dancers_choice_count=len(dcav_vote_groups("")),
        litefeet_count=len(records),
        total_award_count=len(dcav_vote_groups("")) + len(records),
        error=None,
    )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/awards":
            app.view_functions[rule.endpoint] = dcav_public_litefeet_awards
            print(f"DCA nominee votes active: /awards -> {rule.endpoint}")

        if str(rule.rule) == "/awards/litefeet":
            app.view_functions[rule.endpoint] = dcav_public_litefeet_awards
            print(f"DCA nominee votes active: /awards/litefeet -> {rule.endpoint}")

        if str(rule.rule) == "/awards/dancers-choice":
            app.view_functions[rule.endpoint] = dcav_public_dancers_choice_awards
            print(f"DCA nominee votes active: /awards/dancers-choice -> {rule.endpoint}")

    print("DCA NOMINEE VOTES PUBLIC active")
except Exception as exc:
    print(f"DCA NOMINEE VOTES PUBLIC setup failed: {type(exc).__name__}: {exc}")

# --- AWARDS LANDING AND DCA SECTIONS PATCH ---
# Awards page:
# - /awards is now a landing page only
# - no counts in award system nav
# - no submit/general submission buttons on public awards pages
# - /awards/dancers-choice groups categories into readable sections

def awx_litefeet_records():
    try:
        return dcav_fetch_litefeet_awards()
    except Exception:
        pass

    try:
        records = award_subnav_fetch_records()
        return award_subnav_filter_records(records, "litefeet")
    except Exception:
        pass

    try:
        return phase8_fetch_award_records()
    except Exception:
        return []


def awx_dca_groups(query=""):
    try:
        return dcav_vote_groups(query)
    except Exception as exc:
        print(f"AWARDS_DCA_GROUPS_FAILED: {type(exc).__name__}: {exc}")
        return []


def awx_category_section(category):
    text = str(category or "").lower()

    if any(term in text for term in ["trick", "hat", "shoe", "footwork", "ankle", "balance", "combo"]):
        return "tricks"

    if any(term in text for term in ["battle", "tag team", "collab", "entertainer", "musicality", "fearless", "versatile"]):
        return "battle_performance"

    if any(term in text for term in ["team video", "content creator", "content"]):
        return "media_content"

    if any(term in text for term in ["producer", "song", "music", "track"]):
        return "music_producers"

    if any(term in text for term in ["passionate", "involved", "consistent", "improved", "life of the party"]):
        return "community_recognition"

    if any(term in text for term in ["event", "out of state", "big man", "junior", "youngest"]):
        return "special_honors"

    return "other"


def awx_dca_sections(query=""):
    groups = awx_dca_groups(query)

    section_meta = {
        "tricks": {
            "title": "Tricks, Footwork & Technical Style",
            "description": "Categories focused on the movement vocabulary, technical control, tricks, footwork, balance, and signature LiteFeet skill.",
        },
        "battle_performance": {
            "title": "Battles, Performance & Presence",
            "description": "Categories centered on rounds, stage presence, battle moments, musicality, teamwork, and performance impact.",
        },
        "media_content": {
            "title": "Teams, Videos & Content",
            "description": "Categories recognizing team work, video moments, creators, and the content that helped LiteFeet stay visible.",
        },
        "music_producers": {
            "title": "Music & Producers",
            "description": "Categories for producers, songs, and tracks that shaped the sound of LiteFeet battles, content, and sessions.",
        },
        "community_recognition": {
            "title": "Community Recognition & Growth",
            "description": "Categories recognizing consistency, improvement, passion, involvement, and the people helping push the culture forward.",
        },
        "special_honors": {
            "title": "Events & Special Honors",
            "description": "Categories for major events, younger dancers, out-of-state impact, and special community recognitions.",
        },
        "other": {
            "title": "Other Dancer’s Choice Categories",
            "description": "Additional Dancer’s Choice categories and community-selected honors.",
        },
    }

    order = [
        "tricks",
        "battle_performance",
        "media_content",
        "music_producers",
        "community_recognition",
        "special_honors",
        "other",
    ]

    buckets = {key: [] for key in order}

    for group in groups:
        key = awx_category_section(group.get("category"))
        group["section_key"] = key
        buckets.setdefault(key, [])
        buckets[key].append(group)

    sections = []

    for key in order:
        if buckets.get(key):
            sections.append({
                "key": key,
                "title": section_meta[key]["title"],
                "description": section_meta[key]["description"],
                "groups": buckets[key],
                "count": len(buckets[key]),
            })

    return sections


def awx_awards_landing():
    dca_sections = awx_dca_sections("")
    litefeet_records = awx_litefeet_records()

    return ledger_try_render(
        "awards.html",
        page_title="Awards",
        award_landing=True,
        active_award_tab="landing",
        award_records=[],
        awards=[],
        records=[],
        dca_vote_groups=[],
        dca_sections=[],
        dancers_choice_count=len(dca_sections),
        litefeet_count=len(litefeet_records),
        selected_query="",
        selected_view="cards",
        error=None,
    )


def awx_awards_litefeet():
    records = awx_litefeet_records()

    return ledger_try_render(
        "awards.html",
        page_title="LiteFeet Awards",
        award_landing=False,
        active_award_tab="litefeet",
        award_records=records,
        awards=records,
        records=records,
        dca_vote_groups=[],
        dca_sections=[],
        selected_query=request.args.get("q", ""),
        selected_view=request.args.get("view", "cards"),
        dancers_choice_count=len(awx_dca_sections("")),
        litefeet_count=len(records),
        error=None,
    )


def awx_awards_dancers_choice():
    query = request.args.get("q", "")

    return ledger_try_render(
        "awards.html",
        page_title="Dancer’s Choice Awards",
        award_landing=False,
        active_award_tab="dancers-choice",
        award_records=[],
        awards=[],
        records=[],
        dca_vote_groups=awx_dca_groups(query),
        dca_sections=awx_dca_sections(query),
        selected_query=query,
        selected_view=request.args.get("view", "cards"),
        dancers_choice_count=len(awx_dca_sections("")),
        litefeet_count=len(awx_litefeet_records()),
        error=None,
    )


try:
    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/awards":
            app.view_functions[rule.endpoint] = awx_awards_landing
            print(f"AWARDS LANDING active: /awards -> {rule.endpoint}")

        if str(rule.rule) == "/awards/litefeet":
            app.view_functions[rule.endpoint] = awx_awards_litefeet
            print(f"AWARDS LANDING active: /awards/litefeet -> {rule.endpoint}")

        if str(rule.rule) == "/awards/dancers-choice":
            app.view_functions[rule.endpoint] = awx_awards_dancers_choice
            print(f"AWARDS LANDING active: /awards/dancers-choice -> {rule.endpoint}")

    if "awx_awards_litefeet" not in app.view_functions:
        app.add_url_rule("/awards/litefeet", "awx_awards_litefeet", awx_awards_litefeet, methods=["GET"])

    if "awx_awards_dancers_choice" not in app.view_functions:
        app.add_url_rule("/awards/dancers-choice", "awx_awards_dancers_choice", awx_awards_dancers_choice, methods=["GET"])

    print("AWARDS LANDING AND DCA SECTIONS active")
except Exception as exc:
    print(f"AWARDS LANDING AND DCA SECTIONS setup failed: {type(exc).__name__}: {exc}")

# --- DCA CATEGORY VOTING ROUND PATCH ---
# Dancer's Choice Awards current-year category voting round:
# - required valid email format
# - one submission per 24 hours
# - lock checks email hash, IP hash, and browser/session visitor key
# - category count average shown publicly
# - returning 2023 categories ranked publicly
# - unlimited new category suggestions ranked publicly

import hashlib as _dcar_hashlib
import json as _dcar_json
import os as _dcar_os
import re as _dcar_re
from collections import Counter as _dcar_Counter, defaultdict as _dcar_defaultdict
from datetime import datetime as _dcar_datetime, timedelta as _dcar_timedelta, timezone as _dcar_timezone

try:
    from sqlalchemy import text as _dcar_text
except Exception:
    _dcar_text = text


DCA_ROUND_YEAR = str(_dcar_datetime.now().year)
DCA_ROUND_COOLDOWN_HOURS = 24
DCA_ROUND_PRIOR_MAX = 5

DCA_FIRST_CATEGORY_TOTAL = 36
DCA_FIRST_NOMINATION_PARTICIPANTS = 70
DCA_FIRST_VOTING_PARTICIPANTS = 79
DCA_FIRST_NOMINEE_ENTRIES = 206


def dcar_now():
    return _dcar_datetime.now(_dcar_timezone.utc)


def dcar_salt():
    try:
        return str(app.config.get("SECRET_KEY") or _dcar_os.environ.get("SECRET_KEY") or "litefeet-ledger")
    except Exception:
        return str(_dcar_os.environ.get("SECRET_KEY") or "litefeet-ledger")


def dcar_hash(value):
    value = str(value or "").strip().lower()
    if not value:
        return ""
    payload = f"{dcar_salt()}::{value}".encode("utf-8", errors="ignore")
    return _dcar_hashlib.sha256(payload).hexdigest()


def dcar_valid_email(email):
    email = str(email or "").strip().lower()
    if len(email) > 254:
        return False
    return bool(_dcar_re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email))


def dcar_normalize_category(value):
    value = str(value or "").strip().lower()
    value = value.replace("&", "and")
    value = _dcar_re.sub(r"[^a-z0-9]+", " ", value)
    value = _dcar_re.sub(r"\s+", " ", value).strip()
    return value


def dcar_execute(query, params=None):
    params = params or {}
    with engine.begin() as conn:
        conn.execute(_dcar_text(query), params)


def dcar_fetch_all(query, params=None):
    params = params or {}
    try:
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(_dcar_text(query), params).mappings().all()]
    except Exception as exc:
        print(f"DCA_ROUND_FETCH_FAILED: {type(exc).__name__}: {exc}")
        return []


def dcar_ensure_tables():
    if engine.dialect.name.startswith("postgres"):
        dcar_execute("""
            CREATE TABLE IF NOT EXISTS dca_category_round_submissions (
                id SERIAL PRIMARY KEY,
                award_year TEXT,
                email TEXT,
                email_hash TEXT,
                ip_hash TEXT,
                visitor_key TEXT,
                suggested_category_count INTEGER,
                selected_prior_categories TEXT,
                user_agent TEXT,
                status TEXT DEFAULT 'submitted',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        dcar_execute("""
            CREATE TABLE IF NOT EXISTS dca_category_suggestion_items (
                id SERIAL PRIMARY KEY,
                submission_id INTEGER,
                award_year TEXT,
                category_name TEXT,
                normalized_category_name TEXT,
                category_description TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
    else:
        dcar_execute("""
            CREATE TABLE IF NOT EXISTS dca_category_round_submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                award_year TEXT,
                email TEXT,
                email_hash TEXT,
                ip_hash TEXT,
                visitor_key TEXT,
                suggested_category_count INTEGER,
                selected_prior_categories TEXT,
                user_agent TEXT,
                status TEXT DEFAULT 'submitted',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        dcar_execute("""
            CREATE TABLE IF NOT EXISTS dca_category_suggestion_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                submission_id INTEGER,
                award_year TEXT,
                category_name TEXT,
                normalized_category_name TEXT,
                category_description TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

    dcar_execute("CREATE INDEX IF NOT EXISTS idx_dca_round_year ON dca_category_round_submissions (award_year)")
    dcar_execute("CREATE INDEX IF NOT EXISTS idx_dca_round_email_hash ON dca_category_round_submissions (email_hash)")
    dcar_execute("CREATE INDEX IF NOT EXISTS idx_dca_round_ip_hash ON dca_category_round_submissions (ip_hash)")
    dcar_execute("CREATE INDEX IF NOT EXISTS idx_dca_round_visitor_key ON dca_category_round_submissions (visitor_key)")
    dcar_execute("CREATE INDEX IF NOT EXISTS idx_dca_suggestion_year ON dca_category_suggestion_items (award_year)")
    dcar_execute("CREATE INDEX IF NOT EXISTS idx_dca_suggestion_normalized ON dca_category_suggestion_items (normalized_category_name)")


def dcar_request_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or ""


def dcar_visitor_key():
    try:
        key = session.get("dca_round_visitor_key")
        if not key:
            raw = f"{dcar_now().isoformat()}::{dcar_request_ip()}::{request.headers.get('User-Agent', '')}"
            key = "dcar-" + _dcar_hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:32]
            session["dca_round_visitor_key"] = key
        return key
    except Exception:
        return ""


def dcar_parse_datetime(value):
    if not value:
        return None

    if isinstance(value, _dcar_datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=_dcar_timezone.utc)
        return value.astimezone(_dcar_timezone.utc)

    text_value = str(value).strip()

    for fmt in ("%Y-%m-%d %H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = _dcar_datetime.strptime(text_value, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dcar_timezone.utc)
            return dt.astimezone(_dcar_timezone.utc)
        except Exception:
            pass

    try:
        dt = _dcar_datetime.fromisoformat(text_value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dcar_timezone.utc)
        return dt.astimezone(_dcar_timezone.utc)
    except Exception:
        return None


def dcar_latest_lock_row(email_hash="", ip_hash="", visitor_key=""):
    clauses = []
    params = {"award_year": DCA_ROUND_YEAR}

    if email_hash:
        clauses.append("email_hash = :email_hash")
        params["email_hash"] = email_hash

    if ip_hash:
        clauses.append("ip_hash = :ip_hash")
        params["ip_hash"] = ip_hash

    if visitor_key:
        clauses.append("visitor_key = :visitor_key")
        params["visitor_key"] = visitor_key

    if not clauses:
        return None

    rows = dcar_fetch_all(
        f"""
        SELECT *
        FROM dca_category_round_submissions
        WHERE award_year = :award_year
          AND ({' OR '.join(clauses)})
        ORDER BY created_at DESC
        LIMIT 20
        """,
        params,
    )

    latest = None

    for row in rows:
        created = dcar_parse_datetime(row.get("created_at"))
        if not created:
            continue
        if latest is None or created > latest:
            latest = created

    if latest is None:
        return None

    next_time = latest + _dcar_timedelta(hours=DCA_ROUND_COOLDOWN_HOURS)
    seconds_left = int((next_time - dcar_now()).total_seconds())

    if seconds_left > 0:
        return {
            "locked": True,
            "created_at": latest.isoformat(),
            "next_at": next_time.isoformat(),
            "seconds_left": seconds_left,
        }

    return None


def dcar_current_lock(email=""):
    email_hash = dcar_hash(email) if email else ""
    ip_hash = dcar_hash(dcar_request_ip())
    visitor_key = dcar_visitor_key()

    lock = dcar_latest_lock_row(email_hash=email_hash, ip_hash=ip_hash, visitor_key=visitor_key)

    if lock:
        return lock

    return {
        "locked": False,
        "created_at": "",
        "next_at": "",
        "seconds_left": 0,
    }


def dcar_prior_categories():
    categories = []

    try:
        groups = dcav_vote_groups("")
        for group in groups:
            category = str(group.get("category") or "").strip()
            if category == "Best Event 2023":
                category = f"Best Event {DCA_ROUND_YEAR}"
            if category and category not in categories:
                categories.append(category)
    except Exception:
        pass

    if not categories:
        categories = [
            "Best Trickster",
            "Best Hat Tricker",
            "Best Shoe Tricker",
            "Best Footwork",
            "Best Battle Moment",
            "Best Tag Team",
            "Best Collab",
            "Best Entertainer",
            "Best Ankle Bender",
            "Life of the Party",
            "Best LiteFeet Energy",
            "Best Team Video",
            "Most Passionate",
            "Most Versatile",
            "Most Involved",
            "Most Fearless",
            "Most Improved",
            "Most Improved Producer",
            "Most Consistent Producer",
            "Most Consistent Dancer",
            "Battle Song of the Year",
            "Content Song of the Year",
            "Best Content Creator",
            "Best Combo Dancer",
            "Best Balance",
            "Best Musicality",
            "Best Out of State Dancer",
            f"Best Event {DCA_ROUND_YEAR}",
            "Best Big Man",
            "Best Junior Dancer",
            "Youngest in Charge",
        ]

    return categories


def dcar_round_stats():
    submissions = dcar_fetch_all(
        """
        SELECT *
        FROM dca_category_round_submissions
        WHERE award_year = :award_year
        ORDER BY created_at DESC
        """,
        {"award_year": DCA_ROUND_YEAR},
    )

    suggestion_items = dcar_fetch_all(
        """
        SELECT *
        FROM dca_category_suggestion_items
        WHERE award_year = :award_year
        ORDER BY created_at DESC
        """,
        {"award_year": DCA_ROUND_YEAR},
    )

    category_counts = []
    prior_counter = _dcar_Counter()

    for row in submissions:
        try:
            count_value = int(row.get("suggested_category_count") or 0)
            if count_value > 0:
                category_counts.append(count_value)
        except Exception:
            pass

        try:
            prior_list = _dcar_json.loads(row.get("selected_prior_categories") or "[]")
        except Exception:
            prior_list = []

        for category in prior_list:
            category = str(category or "").strip()
            if category:
                prior_counter[category] += 1

    avg_count = None
    if category_counts:
        avg_count = round(sum(category_counts) / len(category_counts), 1)

    grouped = {}

    for item in suggestion_items:
        normalized = str(item.get("normalized_category_name") or "").strip()
        if not normalized:
            continue

        if normalized not in grouped:
            grouped[normalized] = {
                "category_name": item.get("category_name") or normalized.title(),
                "normalized_category_name": normalized,
                "support": 0,
                "description": item.get("category_description") or "",
                "latest_created_at": item.get("created_at"),
            }

        grouped[normalized]["support"] += 1

        desc = str(item.get("category_description") or "").strip()
        if desc and len(desc) > len(str(grouped[normalized].get("description") or "")):
            grouped[normalized]["description"] = desc

    top_new = sorted(
        grouped.values(),
        key=lambda item: (-int(item.get("support") or 0), str(item.get("category_name") or "").lower()),
    )

    top_prior = [
        {"category": category, "votes": votes}
        for category, votes in prior_counter.most_common()
    ]

    combined_category_results = []

    for item in top_prior:
        combined_category_results.append({
            "category": item.get("category"),
            "category_type": "Returning",
            "votes": int(item.get("votes") or 0),
        })

    for item in top_new:
        combined_category_results.append({
            "category": item.get("category_name"),
            "category_type": "New",
            "votes": int(item.get("support") or 0),
        })

    combined_category_results = sorted(
        combined_category_results,
        key=lambda item: (
            -int(item.get("votes") or 0),
            0 if item.get("category_type") == "Returning" else 1,
            str(item.get("category") or "").lower(),
        ),
    )

    return {
        "average_category_count": avg_count,
        "category_count_responses": len(category_counts),
        "total_submissions": len(submissions),
        "top_prior_categories": top_prior[:30],
        "top_new_categories": top_new[:30],
        "combined_category_results": combined_category_results[:80],
        "total_new_suggestions": len(suggestion_items),
    }


def dcar_save_round_submission():
    dcar_ensure_tables()

    email = (request.form.get("email") or "").strip().lower()

    if not dcar_valid_email(email):
        return redirect("/awards/dancers-choice?dca_round_error=invalid_email")

    lock = dcar_current_lock(email=email)
    if lock.get("locked"):
        return redirect("/awards/dancers-choice?dca_round_error=locked")

    try:
        suggested_count = int(request.form.get("suggested_category_count") or 0)
    except Exception:
        suggested_count = 0

    if suggested_count <= 0:
        return redirect("/awards/dancers-choice?dca_round_error=missing_count")

    if suggested_count > 100:
        return redirect("/awards/dancers-choice?dca_round_error=count_too_high")

    selected_prior = [
        value.strip()
        for value in request.form.getlist("prior_categories")
        if value.strip()
    ]

    if len(selected_prior) > DCA_ROUND_PRIOR_MAX:
        return redirect("/awards/dancers-choice?dca_round_error=too_many_prior")

    names = request.form.getlist("new_category_name")
    descriptions = request.form.getlist("new_category_description")

    new_items = []

    for index, name in enumerate(names):
        category_name = str(name or "").strip()
        category_description = str(descriptions[index] if index < len(descriptions) else "").strip()

        if not category_name and not category_description:
            continue

        if not category_name or not category_description:
            return redirect("/awards/dancers-choice?dca_round_error=incomplete_new_category")

        normalized = dcar_normalize_category(category_name)

        if not normalized:
            return redirect("/awards/dancers-choice?dca_round_error=incomplete_new_category")

        new_items.append({
            "category_name": category_name,
            "normalized_category_name": normalized,
            "category_description": category_description,
        })

    email_hash = dcar_hash(email)
    ip_hash = dcar_hash(dcar_request_ip())
    visitor_key = dcar_visitor_key()

    with engine.begin() as conn:
        result = conn.execute(
            _dcar_text("""
                INSERT INTO dca_category_round_submissions (
                    award_year,
                    email,
                    email_hash,
                    ip_hash,
                    visitor_key,
                    suggested_category_count,
                    selected_prior_categories,
                    user_agent,
                    status,
                    created_at
                )
                VALUES (
                    :award_year,
                    :email,
                    :email_hash,
                    :ip_hash,
                    :visitor_key,
                    :suggested_category_count,
                    :selected_prior_categories,
                    :user_agent,
                    'submitted',
                    CURRENT_TIMESTAMP
                )
            """),
            {
                "award_year": DCA_ROUND_YEAR,
                "email": email,
                "email_hash": email_hash,
                "ip_hash": ip_hash,
                "visitor_key": visitor_key,
                "suggested_category_count": suggested_count,
                "selected_prior_categories": _dcar_json.dumps(selected_prior),
                "user_agent": str(request.headers.get("User-Agent", ""))[:500],
            },
        )

        submission_id = None

        try:
            submission_id = result.inserted_primary_key[0]
        except Exception:
            pass

        if submission_id is None:
            lookup = conn.execute(
                _dcar_text("""
                    SELECT id
                    FROM dca_category_round_submissions
                    WHERE award_year = :award_year
                      AND email_hash = :email_hash
                      AND visitor_key = :visitor_key
                    ORDER BY created_at DESC
                    LIMIT 1
                """),
                {
                    "award_year": DCA_ROUND_YEAR,
                    "email_hash": email_hash,
                    "visitor_key": visitor_key,
                },
            ).mappings().first()

            if lookup:
                submission_id = lookup.get("id")

        for item in new_items:
            conn.execute(
                _dcar_text("""
                    INSERT INTO dca_category_suggestion_items (
                        submission_id,
                        award_year,
                        category_name,
                        normalized_category_name,
                        category_description,
                        created_at
                    )
                    VALUES (
                        :submission_id,
                        :award_year,
                        :category_name,
                        :normalized_category_name,
                        :category_description,
                        CURRENT_TIMESTAMP
                    )
                """),
                {
                    "submission_id": submission_id,
                    "award_year": DCA_ROUND_YEAR,
                    "category_name": item["category_name"],
                    "normalized_category_name": item["normalized_category_name"],
                    "category_description": item["category_description"],
                },
            )

    return redirect("/awards/dancers-choice?dca_round_saved=1")


def dcar_awards_dancers_choice():
    query = request.args.get("q", "")

    try:
        sections = awx_dca_sections(query)
    except Exception:
        sections = []

    try:
        groups = awx_dca_groups(query)
    except Exception:
        try:
            groups = dcav_vote_groups(query)
        except Exception:
            groups = []

    try:
        litefeet_records = awx_litefeet_records()
    except Exception:
        litefeet_records = []

    return ledger_try_render(
        "awards.html",
        page_title="Dancer’s Choice Awards",
        award_landing=False,
        active_award_tab="dancers-choice",
        award_records=[],
        awards=[],
        records=[],
        dca_vote_groups=groups,
        dca_sections=sections,
        dca_prior_categories=dcar_prior_categories(),
        dca_round_year=DCA_ROUND_YEAR,
        dca_round_prior_max=DCA_ROUND_PRIOR_MAX,
        dca_round_stats=dcar_round_stats(),
        dca_round_lock=dcar_current_lock(),
        dca_round_saved=(request.args.get("dca_round_saved") == "1"),
        dca_round_error=request.args.get("dca_round_error", ""),
        dca_first_category_total=DCA_FIRST_CATEGORY_TOTAL,
        dca_first_nomination_participants=DCA_FIRST_NOMINATION_PARTICIPANTS,
        dca_first_voting_participants=DCA_FIRST_VOTING_PARTICIPANTS,
        dca_first_nominee_entries=DCA_FIRST_NOMINEE_ENTRIES,
        selected_query=query,
        selected_view=request.args.get("view", "cards"),
        dancers_choice_count=len(sections),
        litefeet_count=len(litefeet_records),
        error=None,
    )


try:
    dcar_ensure_tables()

    if "dcar_save_round_submission" not in app.view_functions:
        app.add_url_rule(
            "/awards/dancers-choice/category-round",
            "dcar_save_round_submission",
            dcar_save_round_submission,
            methods=["POST"],
        )

    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/awards/dancers-choice":
            app.view_functions[rule.endpoint] = dcar_awards_dancers_choice
            print(f"DCA CATEGORY VOTING ROUND active: /awards/dancers-choice -> {rule.endpoint}")

    print("DCA CATEGORY VOTING ROUND active")
except Exception as exc:
    print(f"DCA CATEGORY VOTING ROUND setup failed: {type(exc).__name__}: {exc}")


# --- MUSIC RELEASE DETAIL UX + EDIT ROUTING PATCH ---
# Behind the Music improvements:
# - producer names split by comma and link to profile/search
# - play area is compact, not a large card
# - stats render as stat cards
# - public "Edit" route sends admins/producers to direct edit, everyone else to suggest edits
# - admin edit preserves public status so releases do not disappear from the music table after editing

from urllib.parse import quote as _bm_quote
from datetime import datetime as _bm_datetime

def bm_music_split_people(value):
    raw = str(value or "").strip()
    if not raw:
        return []

    parts = [part.strip() for part in raw.split(",")]
    return [part for part in parts if part]


def bm_normalize_name(value):
    return " ".join(str(value or "").strip().lower().split())


def bm_profile_search_url(name):
    return "/people/dancers?q=" + _bm_quote(str(name or "").strip())


def bm_profile_url_for_name(name):
    clean = str(name or "").strip()

    if not clean:
        return ""

    normalized = bm_normalize_name(clean)

    lookup_attempts = [
        ("dancer_profiles", ["name", "display_name", "stage_name", "profile_name"]),
        ("people_profiles", ["name", "display_name", "stage_name", "profile_name"]),
        ("profile_cards", ["name", "display_name", "stage_name", "profile_name"]),
        ("dancers", ["name", "display_name", "stage_name", "profile_name"]),
    ]

    for table, columns in lookup_attempts:
        for column in columns:
            try:
                rows = fetch_all(
                    f"""
                    SELECT id
                    FROM {table}
                    WHERE lower(trim({column})) = :name
                    LIMIT 1
                    """,
                    {"name": normalized},
                )

                if rows:
                    try:
                        return url_for("dancer_profile_detail_by_id", dancer_id=rows[0]["id"])
                    except Exception:
                        return f"/people/dancers/{rows[0]['id']}"
            except Exception:
                pass

    return bm_profile_search_url(clean)


def bm_music_release_producer_links(value):
    people = []

    for name in bm_music_split_people(value):
        people.append({
            "name": name,
            "url": bm_profile_url_for_name(name),
        })

    return people


def bm_fetch_music_release(item_id):
    try:
        ensure_music_release_status_columns()
    except Exception:
        pass

    attempts = [
        """
        SELECT *
        FROM media_items
        WHERE id = :id
          AND COALESCE(media_type, '') = 'music_release'
        LIMIT 1
        """,
        """
        SELECT *
        FROM media_items
        WHERE id = :id
        LIMIT 1
        """,
    ]

    for sql in attempts:
        try:
            rows = fetch_all(sql, {"id": item_id})
            if rows:
                return rows[0]
        except Exception:
            pass

    return None


def bm_current_user_lookup_values():
    values = []

    for key in [
        "user_email",
        "account_email",
        "email",
        "username",
        "display_name",
        "nickname",
        "name",
        "account_name",
        "user_name",
    ]:
        try:
            value = session.get(key)
            if value:
                values.append(str(value))
        except Exception:
            pass

    try:
        account_id = session.get("account_id") or session.get("user_id") or session.get("account_user_id")
    except Exception:
        account_id = None

    if account_id:
        account_tables = [
            ("accounts", ["email", "username", "display_name", "nickname", "name"]),
            ("users", ["email", "username", "display_name", "nickname", "name"]),
            ("user_accounts", ["email", "username", "display_name", "nickname", "name"]),
        ]

        for table, columns in account_tables:
            for column in columns:
                try:
                    rows = fetch_all(
                        f"SELECT {column} AS value FROM {table} WHERE id = :id LIMIT 1",
                        {"id": account_id},
                    )

                    if rows and rows[0].get("value"):
                        values.append(str(rows[0]["value"]))
                except Exception:
                    pass

    cleaned = []

    for value in values:
        norm = bm_normalize_name(value)
        if norm and norm not in cleaned:
            cleaned.append(norm)

    return cleaned


def bm_user_can_direct_edit_music_release(item):
    if session.get("admin_logged_in"):
        return True

    producer_names = [bm_normalize_name(name) for name in bm_music_split_people(item.get("artist_or_creator") or "")]
    user_values = bm_current_user_lookup_values()

    if not producer_names or not user_values:
        return False

    for producer in producer_names:
        if producer in user_values:
            return True

    return False


def bm_ensure_music_edit_suggestion_table():
    if engine.dialect.name.startswith("postgres"):
        ddl = """
            CREATE TABLE IF NOT EXISTS music_release_edit_suggestions (
                id SERIAL PRIMARY KEY,
                release_id INTEGER,
                suggested_title TEXT,
                suggested_artist_or_creator TEXT,
                suggested_url TEXT,
                suggested_playable_url TEXT,
                suggested_platform TEXT,
                suggested_release_date TEXT,
                suggested_description TEXT,
                submitter_name TEXT,
                submitter_contact TEXT,
                status TEXT DEFAULT 'new',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
    else:
        ddl = """
            CREATE TABLE IF NOT EXISTS music_release_edit_suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                release_id INTEGER,
                suggested_title TEXT,
                suggested_artist_or_creator TEXT,
                suggested_url TEXT,
                suggested_playable_url TEXT,
                suggested_platform TEXT,
                suggested_release_date TEXT,
                suggested_description TEXT,
                submitter_name TEXT,
                submitter_contact TEXT,
                status TEXT DEFAULT 'new',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """

    try:
        with engine.begin() as conn:
            conn.execute(text(ddl))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_music_release_edit_suggestions_release ON music_release_edit_suggestions (release_id)"))
    except Exception as exc:
        print(f"MUSIC_EDIT_SUGGESTION_TABLE_FAILED: {type(exc).__name__}: {exc}")


def bm_music_release_detail(item_id):
    item = bm_fetch_music_release(item_id)

    if not item:
        abort(404)

    return render_template(
        "music_release_detail.html",
        item=item,
        producer_links=bm_music_release_producer_links(item.get("artist_or_creator")),
        can_direct_edit_music_release=bm_user_can_direct_edit_music_release(item),
    )


def bm_music_release_edit_router(item_id):
    item = bm_fetch_music_release(item_id)

    if not item:
        abort(404)

    if bm_user_can_direct_edit_music_release(item):
        return redirect(url_for("admin_music_release_edit", item_id=item_id))

    return redirect(url_for("bm_music_release_suggest_edit", item_id=item_id))


def bm_music_release_suggest_edit(item_id):
    item = bm_fetch_music_release(item_id)

    if not item:
        abort(404)

    bm_ensure_music_edit_suggestion_table()

    if request.method == "POST":
        try:
            with engine.begin() as conn:
                conn.execute(
                    text("""
                        INSERT INTO music_release_edit_suggestions (
                            release_id,
                            suggested_title,
                            suggested_artist_or_creator,
                            suggested_url,
                            suggested_playable_url,
                            suggested_platform,
                            suggested_release_date,
                            suggested_description,
                            submitter_name,
                            submitter_contact,
                            status,
                            created_at
                        )
                        VALUES (
                            :release_id,
                            :suggested_title,
                            :suggested_artist_or_creator,
                            :suggested_url,
                            :suggested_playable_url,
                            :suggested_platform,
                            :suggested_release_date,
                            :suggested_description,
                            :submitter_name,
                            :submitter_contact,
                            'new',
                            CURRENT_TIMESTAMP
                        )
                    """),
                    {
                        "release_id": item_id,
                        "suggested_title": request.form.get("title", "").strip(),
                        "suggested_artist_or_creator": request.form.get("artist_or_creator", "").strip(),
                        "suggested_url": request.form.get("url", "").strip(),
                        "suggested_playable_url": request.form.get("playable_url", "").strip(),
                        "suggested_platform": request.form.get("platform", "").strip(),
                        "suggested_release_date": request.form.get("release_date", "").strip(),
                        "suggested_description": request.form.get("description", "").strip(),
                        "submitter_name": request.form.get("submitter_name", "").strip(),
                        "submitter_contact": request.form.get("submitter_contact", "").strip(),
                    },
                )

            flash("Edit suggestion submitted for review.", "success")
            return redirect(url_for("music_release_detail", item_id=item_id))
        except Exception as exc:
            print(f"MUSIC_RELEASE_EDIT_SUGGESTION_FAILED: {type(exc).__name__}: {exc}")
            flash("That edit suggestion could not be saved yet.", "error")

    return render_template("music_release_suggest_edit.html", item=item)


def bm_admin_music_release_edit_safe(item_id):
    item = bm_fetch_music_release(item_id)

    if not item:
        abort(404)

    if request.method == "POST":
        current_status = (item.get("status") or "Published").strip() or "Published"
        requested_status = (request.form.get("status") or current_status).strip() or current_status

        if requested_status not in {"Published", "Ledgerd", "Draft"}:
            requested_status = current_status

        try:
            with engine.begin() as conn:
                conn.execute(
                    text("""
                        UPDATE media_items
                        SET title = :title,
                            artist_or_creator = :artist_or_creator,
                            url = :url,
                            playable_url = :playable_url,
                            platform = :platform,
                            release_date = :release_date,
                            event_name = :event_name,
                            track_number = :track_number,
                            status = :status,
                            description = :description
                        WHERE id = :id
                    """),
                    {
                        "id": item_id,
                        "title": request.form.get("title", "").strip(),
                        "artist_or_creator": request.form.get("artist_or_creator", "").strip(),
                        "url": request.form.get("url", "").strip(),
                        "playable_url": request.form.get("playable_url", "").strip(),
                        "platform": request.form.get("platform", "").strip(),
                        "release_date": request.form.get("release_date", "").strip(),
                        "event_name": request.form.get("event_name", "").strip(),
                        "track_number": request.form.get("track_number") or None,
                        "status": requested_status,
                        "description": request.form.get("description", "").strip(),
                    },
                )

            flash("Release information saved.", "success")
            return redirect(url_for("music_release_detail", item_id=item_id))
        except Exception as exc:
            print(f"SAFE_MUSIC_RELEASE_EDIT_FAILED: {type(exc).__name__}: {exc}")
            flash("Release could not be saved.", "error")

    item = bm_fetch_music_release(item_id) or item
    return render_template("admin_music_release_edit.html", item=item)


try:
    app.jinja_env.globals["music_release_producer_links"] = bm_music_release_producer_links
    app.jinja_env.globals["music_split_people"] = bm_music_split_people

    bm_ensure_music_edit_suggestion_table()

    if "bm_music_release_edit_router" not in app.view_functions:
        app.add_url_rule(
            "/litefeet-music/release/<int:item_id>/edit",
            "bm_music_release_edit_router",
            bm_music_release_edit_router,
            methods=["GET"],
        )

    if "bm_music_release_suggest_edit" not in app.view_functions:
        app.add_url_rule(
            "/litefeet-music/release/<int:item_id>/suggest-edit",
            "bm_music_release_suggest_edit",
            bm_music_release_suggest_edit,
            methods=["GET", "POST"],
        )

    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music/release/<int:item_id>":
            app.view_functions[rule.endpoint] = bm_music_release_detail
            print(f"Behind Music detail override active: {rule.endpoint}")

        if str(rule.rule) == "/admin/music/release/<int:item_id>/edit":
            app.view_functions[rule.endpoint] = bm_admin_music_release_edit_safe
            print(f"Safe music release edit override active: {rule.endpoint}")

    print("MUSIC RELEASE DETAIL UX + EDIT ROUTING active")
except Exception as exc:
    print(f"MUSIC RELEASE DETAIL UX + EDIT ROUTING setup failed: {type(exc).__name__}: {exc}")


# --- CLEAN MUSIC PROJECT SAVE FIX ---
# Fixes /litefeet-music/submit for project submissions.
# Saves:
# 1. project metadata into music_projects
# 2. track rows into music_project_tracks
# 3. project + tracks into media_items so they show in the music table

from datetime import datetime as _project_save_datetime

_project_save_original_submit = None
_project_save_endpoint = None

for _rule in list(app.url_map.iter_rules()):
    if str(_rule.rule) == "/litefeet-music/submit":
        _project_save_endpoint = _rule.endpoint
        _project_save_original_submit = app.view_functions.get(_rule.endpoint)
        break


def project_save_now():
    return _project_save_datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def project_save_is_postgres():
    return engine.dialect.name.startswith("postgres")


def project_save_columns(table_name):
    try:
        if project_save_is_postgres():
            rows = fetch_all(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = :table_name
                """,
                {"table_name": table_name},
            )
            return {row["column_name"] for row in rows}

        with engine.connect() as conn:
            rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
            return {row[1] for row in rows}
    except Exception:
        return set()


def project_save_add_column(table_name, column_name, column_sql):
    if column_name in project_save_columns(table_name):
        return

    try:
        with engine.begin() as conn:
            if project_save_is_postgres():
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_sql}"))
            else:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"))
    except Exception as exc:
        print(f"PROJECT_SAVE_ADD_COLUMN_FAILED {table_name}.{column_name}: {type(exc).__name__}: {exc}")


def project_save_ensure_tables():
    if project_save_is_postgres():
        projects_sql = """
            CREATE TABLE IF NOT EXISTS music_projects (
                id SERIAL PRIMARY KEY,
                title TEXT,
                artist_or_creator TEXT,
                url TEXT,
                platform TEXT,
                release_date TEXT,
                description TEXT,
                status TEXT DEFAULT 'Published',
                track_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """

        tracks_sql = """
            CREATE TABLE IF NOT EXISTS music_project_tracks (
                id SERIAL PRIMARY KEY,
                music_project_id INTEGER,
                media_item_id INTEGER,
                track_number INTEGER,
                title TEXT,
                track_title TEXT,
                url TEXT,
                platform TEXT,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
    else:
        projects_sql = """
            CREATE TABLE IF NOT EXISTS music_projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                artist_or_creator TEXT,
                url TEXT,
                platform TEXT,
                release_date TEXT,
                description TEXT,
                status TEXT DEFAULT 'Published',
                track_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """

        tracks_sql = """
            CREATE TABLE IF NOT EXISTS music_project_tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                music_project_id INTEGER,
                media_item_id INTEGER,
                track_number INTEGER,
                title TEXT,
                track_title TEXT,
                url TEXT,
                platform TEXT,
                notes TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """

    with engine.begin() as conn:
        conn.execute(text(projects_sql))
        conn.execute(text(tracks_sql))

    for column_name, column_sql in {
        "title": "TEXT",
        "artist_or_creator": "TEXT",
        "url": "TEXT",
        "platform": "TEXT",
        "release_date": "TEXT",
        "description": "TEXT",
        "status": "TEXT",
        "track_count": "INTEGER DEFAULT 0",
        "created_at": "TEXT",
    }.items():
        project_save_add_column("music_projects", column_name, column_sql)

    for column_name, column_sql in {
        "music_project_id": "INTEGER",
        "media_item_id": "INTEGER",
        "track_number": "INTEGER",
        "title": "TEXT",
        "track_title": "TEXT",
        "url": "TEXT",
        "platform": "TEXT",
        "notes": "TEXT",
        "created_at": "TEXT",
    }.items():
        project_save_add_column("music_project_tracks", column_name, column_sql)

    for column_name, column_sql in {
        "music_project_id": "INTEGER",
        "project_id": "INTEGER",
        "track_number": "INTEGER",
        "release_type": "TEXT",
        "playable_url": "TEXT",
        "artist_name": "TEXT",
        "producer_name": "TEXT",
        "review_status": "TEXT",
        "release_stage": "TEXT",
        "play_count": "INTEGER DEFAULT 0",
        "last_played_at": "TEXT",
    }.items():
        project_save_add_column("media_items", column_name, column_sql)


def project_save_insert(conn, table_name, values):
    columns = project_save_columns(table_name)
    clean_values = {key: value for key, value in values.items() if key in columns}

    if not clean_values:
        raise RuntimeError(f"No matching columns for {table_name}")

    field_names = list(clean_values.keys())
    params = {f"v_{name}": clean_values[name] for name in field_names}

    field_sql = ", ".join(field_names)
    value_sql = ", ".join(f":v_{name}" for name in field_names)

    if project_save_is_postgres():
        row = conn.execute(
            text(f"INSERT INTO {table_name} ({field_sql}) VALUES ({value_sql}) RETURNING id"),
            params,
        ).mappings().first()
        return row["id"] if row else None

    conn.execute(
        text(f"INSERT INTO {table_name} ({field_sql}) VALUES ({value_sql})"),
        params,
    )

    return conn.execute(text("SELECT last_insert_rowid() AS id")).mappings().first()["id"]


def project_save_platform_from_url(url_value):
    url_value = str(url_value or "").lower()

    if "soundcloud.com" in url_value:
        return "SoundCloud"
    if "youtube.com" in url_value or "youtu.be" in url_value:
        return "YouTube"
    if "spotify.com" in url_value:
        return "Spotify"
    if "music.apple.com" in url_value:
        return "Apple Music"
    if "bandcamp.com" in url_value:
        return "Bandcamp"
    if "audiomack.com" in url_value:
        return "Audiomack"

    return "Other"


def project_save_form_list(*names):
    values = []

    for name in names:
        for item in request.form.getlist(name):
            values.append((item or "").strip())

    return values


def project_save_submit_music():
    project_save_ensure_tables()

    if request.method == "GET":
        return render_template("submit_music.html", error=request.args.get("error"))

    submission_kind = (request.form.get("submission_kind") or "single").strip().lower()

    if submission_kind != "project":
        if callable(_project_save_original_submit) and _project_save_original_submit is not project_save_submit_music:
            return _project_save_original_submit()

        return render_template("submit_music.html", error="Single submission route is unavailable.")

    project_title = (
        request.form.get("project_name")
        or request.form.get("title")
        or ""
    ).strip()

    project_artist = (
        request.form.get("project_producers")
        or request.form.get("artist_or_creator")
        or request.form.get("producer")
        or ""
    ).strip()

    project_url = (
        request.form.get("main_music_link")
        or request.form.get("url")
        or ""
    ).strip()

    project_date = (
        request.form.get("project_release_date")
        or request.form.get("release_date")
        or ""
    ).strip()

    project_description = (
        request.form.get("project_description")
        or request.form.get("description")
        or ""
    ).strip()

    if not project_title or not project_artist:
        return render_template("submit_music.html", error="Add a project name and producer(s).")

    track_titles = project_save_form_list("track_title", "track_titles[]")
    track_urls = project_save_form_list("track_url", "track_urls[]")
    track_platforms = project_save_form_list("track_platform", "track_platforms[]")
    track_notes = project_save_form_list("track_notes", "track_notes[]")

    row_count = max(len(track_titles), len(track_urls), len(track_platforms), len(track_notes))
    tracks = []

    for index in range(row_count):
        title_value = track_titles[index] if index < len(track_titles) else ""
        url_value = track_urls[index] if index < len(track_urls) else ""
        platform_value = track_platforms[index] if index < len(track_platforms) else ""
        notes_value = track_notes[index] if index < len(track_notes) else ""

        if not title_value and not url_value:
            continue

        track_number = len(tracks) + 1

        tracks.append({
            "track_number": track_number,
            "title": title_value or f"{project_title} - Track {track_number}",
            "url": url_value,
            "platform": platform_value or project_save_platform_from_url(url_value or project_url),
            "notes": notes_value,
        })

    try:
        manual_track_count = int(request.form.get("project_track_count") or 0)
    except Exception:
        manual_track_count = 0

    track_count = len(tracks) or manual_track_count

    with engine.begin() as conn:
        project_id = project_save_insert(conn, "music_projects", {
            "title": project_title,
            "artist_or_creator": project_artist,
            "url": project_url,
            "platform": project_save_platform_from_url(project_url) if project_url else "Project",
            "release_date": project_date,
            "description": project_description,
            "status": "Published",
            "track_count": track_count,
            "created_at": project_save_now(),
        })

        project_media_id = project_save_insert(conn, "media_items", {
            "media_type": "music_project",
            "title": project_title,
            "artist_or_creator": project_artist,
            "artist_name": project_artist,
            "producer_name": project_artist,
            "url": project_url,
            "playable_url": "",
            "platform": "Project",
            "release_date": project_date,
            "event_name": project_title,
            "description": project_description,
            "status": "Published",
            "review_status": "Community Submitted",
            "release_stage": "released",
            "music_project_id": project_id,
            "project_id": project_id,
            "release_type": "project",
            "play_count": 0,
            "created_at": project_save_now(),
        })

        for track in tracks:
            media_item_id = project_save_insert(conn, "media_items", {
                "media_type": "music_release",
                "title": track["title"],
                "artist_or_creator": project_artist,
                "artist_name": project_artist,
                "producer_name": project_artist,
                "url": track["url"],
                "playable_url": track["url"],
                "platform": track["platform"],
                "release_date": project_date,
                "event_name": project_title,
                "description": track["notes"] or project_description,
                "status": "Published",
                "review_status": "Community Submitted",
                "release_stage": "released",
                "music_project_id": project_id,
                "project_id": project_id,
                "release_type": "project_track",
                "track_number": track["track_number"],
                "play_count": 0,
                "created_at": project_save_now(),
            })

            project_save_insert(conn, "music_project_tracks", {
                "music_project_id": project_id,
                "media_item_id": media_item_id,
                "track_number": track["track_number"],
                "title": track["title"],
                "track_title": track["title"],
                "url": track["url"],
                "platform": track["platform"],
                "notes": track["notes"],
                "created_at": project_save_now(),
            })

    try:
        return redirect(url_for("music_project_detail_phase6e", project_id=project_id))
    except Exception:
        return redirect(url_for("litefeet_music", submitted=1, period="all"))


try:
    project_save_ensure_tables()

    if _project_save_endpoint:
        app.view_functions[_project_save_endpoint] = project_save_submit_music
        print(f"CLEAN MUSIC PROJECT SAVE FIX active on endpoint: {_project_save_endpoint}")
    else:
        print("CLEAN MUSIC PROJECT SAVE FIX could not find /litefeet-music/submit endpoint.")
except Exception as exc:
    print(f"CLEAN MUSIC PROJECT SAVE FIX failed: {type(exc).__name__}: {exc}")


# --- MUSIC PROJECT PULL INFO FIX ---
# Makes Pull Info detect SoundCloud sets/playlists when possible and return editable track metadata.
# The endpoint returns:
# {
#   ok, kind, platform, title, artist_or_creator, description, tracks: [{title, url, platform, notes}]
# }

import json as _pull_json
import re as _pull_re
import html as _pull_html
from urllib.parse import urlencode as _pull_urlencode, urlparse as _pull_urlparse
from urllib.request import Request as _pull_Request, urlopen as _pull_urlopen


def pull_music_remote_get(url, timeout=10):
    req = _pull_Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 LiteFeetLedger/1.0",
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        },
    )

    with _pull_urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def pull_music_platform_from_url(value):
    value = str(value or "").lower()

    if "soundcloud.com" in value:
        return "SoundCloud"
    if "youtube.com" in value or "youtu.be" in value:
        return "YouTube"
    if "spotify.com" in value:
        return "Spotify"
    if "music.apple.com" in value:
        return "Apple Music"
    if "bandcamp.com" in value:
        return "Bandcamp"
    if "audiomack.com" in value:
        return "Audiomack"

    return "Other"


def pull_music_clean_text(value, limit=220):
    value = _pull_html.unescape(str(value or ""))
    value = value.replace("\\/", "/")
    value = value.replace('\\"', '"')
    value = _pull_re.sub(r"\s+", " ", value)
    value = value.strip(" -–—|•\n\t ")

    if len(value) > limit:
        value = value[:limit].strip()

    return value


def pull_music_meta(html_text, key):
    patterns = [
        rf'<meta[^>]+property=["\']{_pull_re.escape(key)}["\'][^>]+content=["\']([^"\']+)["\']',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']{_pull_re.escape(key)}["\']',
        rf'<meta[^>]+name=["\']{_pull_re.escape(key)}["\'][^>]+content=["\']([^"\']+)["\']',
    ]

    for pattern in patterns:
        match = _pull_re.search(pattern, html_text, flags=_pull_re.I | _pull_re.S)
        if match:
            return pull_music_clean_text(match.group(1))

    return ""


def pull_music_is_project_url(source_url):
    parsed = _pull_urlparse(str(source_url or ""))
    path = parsed.path.lower()

    return (
        "/sets/" in path
        or "/playlists/" in path
        or "playlist" in path
        or "album" in path
        or "sets" in path
    )


def pull_music_track_from_soundcloud_dict(track):
    if not isinstance(track, dict):
        return None

    title = pull_music_clean_text(track.get("title") or track.get("track_title") or "")
    url = pull_music_clean_text(track.get("permalink_url") or track.get("uri") or track.get("url") or "")

    if not title:
        return None

    blocked = [
        "soundcloud",
        "cookie",
        "javascript",
        "followers",
        "following",
        "repost",
        "likes",
        "comments",
        "playlist",
        "privacy",
    ]

    if any(word in title.lower() for word in blocked):
        return None

    return {
        "title": title,
        "url": url if url.startswith("http") else "",
        "platform": "SoundCloud",
        "notes": "",
    }


def pull_music_walk_for_tracks(obj, tracks):
    if len(tracks) >= 100:
        return

    if isinstance(obj, dict):
        # Most useful SoundCloud playlist hydration shape.
        if isinstance(obj.get("tracks"), list):
            for item in obj.get("tracks") or []:
                track = pull_music_track_from_soundcloud_dict(item)
                if track:
                    tracks.append(track)

        # Some SoundCloud structures keep the playlist under data.
        for value in obj.values():
            pull_music_walk_for_tracks(value, tracks)

    elif isinstance(obj, list):
        for value in obj:
            pull_music_walk_for_tracks(value, tracks)


def pull_music_soundcloud_hydration_tracks(html_text):
    tracks = []

    # Modern SoundCloud page hydration.
    hydration_match = _pull_re.search(
        r"window\.__sc_hydration\s*=\s*(\[.*?\]);",
        html_text,
        flags=_pull_re.S,
    )

    if hydration_match:
        try:
            data = _pull_json.loads(hydration_match.group(1))
            pull_music_walk_for_tracks(data, tracks)
        except Exception as exc:
            print(f"SOUNDCLOUD_HYDRATION_PARSE_FAILED: {type(exc).__name__}: {exc}")

    # Fallback: title keys in embedded JSON.
    if not tracks:
        seen = set()

        for match in _pull_re.finditer(r'"title"\s*:\s*"([^"]{2,180})"', html_text):
            title = pull_music_clean_text(match.group(1))

            if not title:
                continue

            lowered = title.lower()

            if lowered in seen:
                continue

            if any(word in lowered for word in ["soundcloud", "playlist", "cookie", "javascript", "followers", "likes", "comments"]):
                continue

            seen.add(lowered)
            tracks.append({
                "title": title,
                "url": "",
                "platform": "SoundCloud",
                "notes": "",
            })

            if len(tracks) >= 80:
                break

    # Dedupe while keeping order.
    deduped = []
    seen_titles = set()

    for track in tracks:
        key = pull_music_clean_text(track.get("title")).lower()

        if not key or key in seen_titles:
            continue

        seen_titles.add(key)
        deduped.append(track)

    return deduped


def pull_music_soundcloud_oembed(source_url):
    payload = {}

    try:
        oembed_url = "https://soundcloud.com/oembed?" + _pull_urlencode({
            "format": "json",
            "url": source_url,
        })

        payload = _pull_json.loads(pull_music_remote_get(oembed_url, timeout=10))
    except Exception as exc:
        print(f"SOUNDCLOUD_OEMBED_FAILED: {type(exc).__name__}: {exc}")

    title = pull_music_clean_text(payload.get("title") or "")
    author = pull_music_clean_text(payload.get("author_name") or "")
    description = pull_music_clean_text(payload.get("description") or "", limit=600)

    return title, author, description


def pull_music_preview_payload(source_url):
    source_url = str(source_url or "").strip()

    if not source_url:
        return {
            "ok": False,
            "error": "Paste a music link first.",
        }

    platform = pull_music_platform_from_url(source_url)
    is_project = pull_music_is_project_url(source_url)

    result = {
        "ok": True,
        "url": source_url,
        "kind": "project" if is_project else "single",
        "platform": platform,
        "title": "",
        "artist_or_creator": "",
        "description": "",
        "tracks": [],
    }

    if platform == "SoundCloud":
        title, author, description = pull_music_soundcloud_oembed(source_url)

        result["title"] = title
        result["artist_or_creator"] = author
        result["description"] = description

    try:
        html_text = pull_music_remote_get(source_url, timeout=10)

        result["title"] = result["title"] or pull_music_meta(html_text, "og:title")
        result["description"] = result["description"] or pull_music_meta(html_text, "og:description")

        if platform == "SoundCloud":
            tracks = pull_music_soundcloud_hydration_tracks(html_text)

            # Remove project title from track list if SoundCloud repeats it.
            project_title_key = pull_music_clean_text(result["title"]).lower()
            tracks = [
                track for track in tracks
                if pull_music_clean_text(track.get("title")).lower() != project_title_key
            ]

            if tracks:
                result["tracks"] = tracks
                result["kind"] = "project" if len(tracks) > 1 or is_project else result["kind"]

    except Exception as exc:
        print(f"PULL_MUSIC_HTML_FAILED: {type(exc).__name__}: {exc}")

    if result["tracks"]:
        result["kind"] = "project"

    return result


def pull_music_link_preview_route():
    try:
        if request.is_json:
            source_url = (request.get_json(silent=True) or {}).get("url", "")
        else:
            source_url = (
                request.form.get("url")
                or request.form.get("main_music_link")
                or request.args.get("url")
                or ""
            )

        return jsonify(pull_music_preview_payload(source_url))
    except Exception as exc:
        print(f"PULL_MUSIC_PREVIEW_FAILED: {type(exc).__name__}: {exc}")
        return jsonify({"ok": False, "error": "Pull info failed. You can still enter it manually."}), 500


try:
    found_preview_route = False

    for rule in list(app.url_map.iter_rules()):
        if str(rule.rule) == "/litefeet-music/link-preview":
            app.view_functions[rule.endpoint] = pull_music_link_preview_route
            found_preview_route = True
            print(f"MUSIC PROJECT PULL INFO override active: {rule.endpoint}")

    if not found_preview_route:
        app.add_url_rule(
            "/litefeet-music/link-preview",
            "pull_music_link_preview_route",
            pull_music_link_preview_route,
            methods=["GET", "POST"],
        )
        print("MUSIC PROJECT PULL INFO route added.")

    print("MUSIC PROJECT PULL INFO FIX active")
except Exception as exc:
    print(f"MUSIC PROJECT PULL INFO setup failed: {type(exc).__name__}: {exc}")



# Community opinion for unjudged / tied / YouTube Decide battles.
# Registered last to keep historical result fields unchanged.
try:
    from battle_polls import register_battle_polls
    register_battle_polls(app, engine, current_user, current_user_is_admin)
    print("CULTURES_CALL polls active")
except Exception as exc:
    print(f"CULTURES_CALL_SETUP_FAILED: {type(exc).__name__}: {exc}")

# Unified administration workspace (registered after legacy handlers).
from admin_workspace import register_admin_workspace
register_admin_workspace(app, engine, current_user_is_admin)
