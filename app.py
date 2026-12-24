Warning: truncated output (original token count: 226614)
Total output lines: 28941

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

    total_accounts = fetch_all("SELECT COUNT(*) AS count FROM archive_users", {})[0]["count"…196614 tokens truncated…ve")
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
