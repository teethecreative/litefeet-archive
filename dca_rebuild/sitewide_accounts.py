"""Sitewide accounts use the existing verified DCA mailbox identity."""
from datetime import datetime, timedelta
import os
import re
import secrets
import time
from urllib.parse import urlsplit, unquote

from flask import (abort, flash, jsonify, redirect, render_template,
                   request, session, url_for)
from sqlalchemy import Column, DateTime, Integer, String
from werkzeug.security import check_password_hash, generate_password_hash

from dca_rebuild.models import Base
from dca_rebuild.nomination_service import insert_for
from dca_rebuild.email_verification import (
    SESSION_VERIFIED, SESSION_VERIFIED_AT, SESSION_REMEMBER_UNTIL,
    SESSION_CODE_AUTH_AT, REMEMBER_SECONDS, SESSION_CSRF,
    _normalize, start_site_session, verified_nominator_hash,
)


class VaultPublicCredential(Base):
    __tablename__ = "vault_public_credentials"
    identity = Column(String(64), primary_key=True)
    password_hash = Column(String(512), nullable=False)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class VaultAccountAttempt(Base):
    __tablename__ = "vault_public_account_attempts"
    key = Column(String(96), primary_key=True)
    bucket = Column(Integer, nullable=False, index=True)
    count = Column(Integer, nullable=False, default=1)


def safe_return(value):
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 1500:
        return "/"
    decoded = unquote(value)
    if decoded.startswith("//") or chr(92) in decoded or any(ord(c) < 32 for c in decoded):
        return "/"
    try:
        parts = urlsplit(decoded)
    except ValueError:
        return "/"
    if parts.netloc or parts.scheme or parts.path.startswith(("/account", "/admin", "/hosts/", "/awards/dancers-choice/verify-email")):
        return "/"
    return value


def _csrf():
    return session.setdefault(SESSION_CSRF, secrets.token_urlsafe(32))


def _validate_csrf():
    if not secrets.compare_digest(_csrf(), request.form.get("csrf_token", "")):
        abort(400, "Refresh this page and try again.")


def _remember(enabled):
    enabled = bool(enabled and request.cookies.get("lfv_shared_browser") != "1"
                   and request.form.get("shared_browser") != "1"
                   and not session.get("ledger_admin_authenticated")
                   and not session.get("vault_host_account_id"))
    session.permanent = enabled
    if enabled:
        session[SESSION_REMEMBER_UNTIL] = int(time.time()) + REMEMBER_SECONDS
    else:
        session.pop(SESSION_REMEMBER_UNTIL, None)


def finish_email_verification(factory, who, destination):
    session[SESSION_CODE_AUTH_AT] = int(time.time())
    remember = session.pop("lfv_remember_requested", False)
    if request.form.get("remember_present") == "1":
        remember = request.form.get("remember") == "1"
    _remember(remember)
    destination = safe_return(destination)
    session["lfv_account_return"] = destination
    with factory() as db:
        exists = db.get(VaultPublicCredential, who) is not None
    reset = session.pop("lfv_reset_requested", False)
    if not exists or reset:
        return redirect(url_for("vault_account_setup"), code=303)
    session.pop("lfv_account_return", None)
    return redirect(destination, code=303)


def _rate_allowed(factory, private_hash, who):
    bucket = int(time.time()) // 900
    network = private_hash("vault-login-network:" + (request.remote_addr or "unknown"))
    allowed = True
    with factory.begin() as db:
        db.query(VaultAccountAttempt).filter(VaultAccountAttempt.bucket < bucket - 96).delete(synchronize_session=False)
        for key, limit in sorted(((who, 8), (network, 80))):
            stmt = insert_for(db, VaultAccountAttempt).values(
                key=key + ":" + str(bucket), bucket=bucket, count=1)
            stmt = stmt.on_conflict_do_update(index_elements=["key"],
                set_={"count": VaultAccountAttempt.count + 1}).returning(VaultAccountAttempt.count)
            count = db.execute(stmt).scalar_one()
            allowed = allowed and count <= limit
    return allowed


def _exempt(path, endpoint):
    # Privileged auth, privacy controls, analytics, and read-only share tools
    # are independent of public participation.
    if path.startswith(("/admin/", "/hosts/", "/account/", "/social/", "/analytics/", "/static/")):
        return True
    if path.startswith("/editorial-share/") and path.endswith("/comment"):
        # The private preview token and form CSRF protect reviewer feedback.
        return True
    return path in {"/admin", "/privacy/analytics", "/beta/enter", "/beta/exit",
                    "/awards/dancers-choice/verify-email"} or endpoint == "dca_round1_check_email"


def install_sitewide_accounts(app, factory, private_hash):
    app.config.update(VAULT_SITEWIDE_ACCOUNTS=True,
                      PERMANENT_SESSION_LIFETIME=timedelta(days=14),
                      SESSION_REFRESH_EACH_REQUEST=False,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
    if os.environ.get("RENDER") == "true":
        app.config["SESSION_COOKIE_SECURE"] = True
    Base.metadata.create_all(bind=factory.kw["bind"],
        tables=[VaultPublicCredential.__table__, VaultAccountAttempt.__table__], checkfirst=True)
    dummy_hash = generate_password_hash(secrets.token_urlsafe(32))

    @app.context_processor
    def admin_login_token():
        return {"admin_login_csrf": _csrf() if request.endpoint == "admin_login" else ""}

    @app.before_request
    def protect_admin_login():
        if request.endpoint == "admin_login" and request.method == "POST":
            _validate_csrf()
            network = request.remote_addr or "unknown"
            who = private_hash("vault-admin-login:" + network)
            if not _rate_allowed(factory, private_hash, who):
                abort(429, "Too many login attempts. Try again in 15 minutes.")

    @app.get("/account")
    def vault_account():
        if session.get("ledger_admin_authenticated"):
            return redirect(url_for("admin_dashboard"), code=303)
        if verified_nominator_hash():
            return render_template("vault_account.html", mode="account", csrf_token=_csrf(), next_path="/")
        return redirect(url_for("vault_account_login"), code=303)

    @app.route("/account/login", methods=["GET", "POST"])
    def vault_account_login():
        target = safe_return(request.values.get("next") or session.get("lfv_account_return") or "/")
        if request.method == "POST":
            _validate_csrf()
            email = _normalize(request.form.get("email"))
            who = private_hash("dca-nomination:" + email)
            password = request.form.get("password", "")
            if not _rate_allowed(factory, private_hash, who):
                flash("Too many attempts. Try again in 15 minutes or use an email code.", "account")
                return render_template("vault_account.html", mode="login", csrf_token=_csrf(), next_path=target), 429
            with factory() as db:
                credential = db.get(VaultPublicCredential, who)
                stored = credential.password_hash if credential else dummy_hash
            valid = 0 < len(password) <= 128 and check_password_hash(stored, password)
            if valid and credential:
                session.clear()
                session[SESSION_VERIFIED] = who
                session[SESSION_VERIFIED_AT] = int(time.time())
                session["lf9e_recent_hash"] = who
                session["lf9e_reminder_hash"] = who
                start_site_session(request.form.get("timezone"))
                _remember(request.form.get("remember") == "1" and request.form.get("shared_browser") != "1")
                return redirect(target, code=303)
            flash("Email or password is incorrect. You can also sign in with an email code.", "account")
        return render_template("vault_account.html", mode="login", csrf_token=_csrf(), next_path=target)

    @app.route("/account/setup", methods=["GET", "POST"])
    def vault_account_setup():
        who = verified_nominator_hash()
        code_at = session.get(SESSION_CODE_AUTH_AT)
        if not who or not isinstance(code_at, int) or not 0 <= int(time.time()) - code_at <= 600:
            return redirect(url_for("dca_verify_email", next=safe_return(session.get("lfv_account_return"))), code=303)
        target = safe_return(session.get("lfv_account_return"))
        if request.method == "POST":
            _validate_csrf()
            if request.form.get("action") != "skip":
                password = request.form.get("password", "")
                if not 12 <= len(password) <= 128 or password != request.form.get("confirm_password"):
                    flash("Use 12–128 characters and enter the same password twice.", "account")
                    return render_template("vault_account.html", mode="setup", csrf_token=_csrf(), next_path=target), 400
                hashed = generate_password_hash(password)
                with factory.begin() as db:
                    stmt = insert_for(db, VaultPublicCredential).values(
                        identity=who, password_hash=hashed, updated_at=datetime.utcnow())
                    db.execute(stmt.on_conflict_do_update(index_elements=["identity"],
                        set_={"password_hash": hashed, "updated_at": datetime.utcnow()}))
            session.pop(SESSION_CODE_AUTH_AT, None)
            session.pop("lfv_account_return", None)
            return redirect(target, code=303)
        return render_template("vault_account.html", mode="setup", csrf_token=_csrf(), next_path=target)

    @app.post("/account/reset")
    def vault_account_reset():
        _validate_csrf()
        session["lfv_reset_requested"] = True
        return redirect(url_for("dca_verify_email", next=safe_return(request.form.get("next"))), code=303)

    @app.post("/account/logout")
    def vault_account_logout():
        _validate_csrf()
        session.clear()
        return redirect("/", code=303)

    @app.before_request
    def vault_require_verified_participation():
        if request.method not in ("POST", "PUT", "PATCH", "DELETE") or not request.endpoint:
            return None
        if _exempt(request.path, request.endpoint):
            return None
        if request.path == "/awards/dancers-choice/nominations" and request.form.get("action") == "identify":
            return None
        if verified_nominator_hash() or session.get("ledger_admin_authenticated"):
            return None
        ref = urlsplit(request.referrer or "")
        target = safe_return(ref.path + (("?" + ref.query) if ref.query else "")) if ref.netloc == request.host else "/"
        verify_url = url_for("dca_verify_email", next=target)
        if request.is_json or request.accept_mimetypes.best == "application/json":
            return jsonify(ok=False, message="Verify your email to participate.", verification_url=verify_url), 403
        return redirect(verify_url, code=303)

    @app.after_request
    def vault_modal_auth_response(response):
        # Preserve the existing verified-email, CSRF and password logic.
        # Modal clients consume local redirects as data instead of navigating.
        auth_paths = {"/account", "/account/login", "/account/setup",
                      "/account/reset", "/account/logout",
                      "/awards/dancers-choice/verify-email"}
        if request.headers.get("X-Vault-Modal") != "1" or request.path not in auth_paths:
            return response
        if 300 <= response.status_code < 400 and response.headers.get("Location"):
            destination = response.headers["Location"]
            parsed = urlsplit(destination)
            if parsed.scheme or parsed.netloc or not destination.startswith("/") or destination.startswith("//"):
                result = jsonify(error="Unable to continue. Please try again.")
                result.status_code = 400
            else:
                result = jsonify(next=destination, complete=parsed.path not in auth_paths,
                                 verified=bool(verified_nominator_hash()))
            result.headers["Cache-Control"] = "private, no-store"
            result.headers["X-Robots-Tag"] = "noindex, nofollow"
            return result
        return response

    @app.after_request
    def shared_browser_preferences(response):
        if request.method == "POST" and request.path in ("/account/login", "/awards/dancers-choice/verify-email") and request.form.get("shared_browser") == "1":
            response.set_cookie("lfv_shared_browser", "1", max_age=365*86400,
                secure=request.is_secure, httponly=True, samesite="Lax", path="/")
            for name in ("lf_ledger_visitor", "lf_visitor_id", "lfv_engagement_consent", "lfv_engagement_token"):
                response.delete_cookie(name, path="/")
            session.pop("ledger_analytics_visitor_id", None)
            session.pop("lfv_engagement_token", None)
        return response

    @app.after_request
    def vault_account_prompt(response):
        if request.path.startswith("/account") or request.path in ("/admin/login", "/awards/dancers-choice/verify-email"):
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
            return response
        if (request.method != "GET" or response.status_code != 200 or response.direct_passthrough
                or "text/html" not in response.content_type.lower() or _exempt(request.path, request.endpoint)
                or request.path == "/admin"):
            return response
        html = response.get_data(as_text=True)
        if "</body>" not in html.lower():
            return response
        target = safe_return(request.full_path.rstrip("?"))
        verified = bool(verified_nominator_hash() or session.get("ledger_admin_authenticated"))
        fragment = render_template("_vault_account_prompt.html", account_verified=verified,
                                   account_csrf=_csrf(), account_next=target)
        html = re.sub(r"</body\s*>", lambda match: fragment + match.group(0), html, count=1, flags=re.I)
        response.set_data(html)
        response.headers["Cache-Control"] = "private, no-store"
        return response
