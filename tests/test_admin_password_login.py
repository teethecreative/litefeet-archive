from pathlib import Path
import hashlib
import re

from flask import Flask, render_template_string, request


def test_admin_password_login_without_email(database, monkeypatch):
    from dca_rebuild.sitewide_accounts import install_sitewide_accounts
    from dca_rebuild import app as module

    root = Path(module.__file__).parent
    app = Flask("admin-login-test", template_folder=str(root / "templates"))
    app.secret_key = "test-admin-secret"
    app.testing = True
    monkeypatch.setenv("ADMIN_USERNAME", "owner-test")
    monkeypatch.setenv("ADMIN_PASSWORD", "password-test")

    # Exercise the real admin handler with a minimal login form.
    @app.route("/admin/login", methods=["GET", "POST"])
    def admin_login():
        if request.method == "POST":
            return module.admin_login()
        return render_template_string('<form><input name="csrf_token" value="{{ admin_login_csrf }}"></form>')

    @app.get("/admin")
    def admin_dashboard():
        return "Admin"

    @app.get("/awards/dancers-choice/verify-email")
    def dca_verify_email():
        return "Verify"

    install_sitewide_accounts(app, database[1], lambda value: hashlib.sha256(value.encode()).hexdigest())
    client = app.test_client()
    login = client.get("/admin/login")
    assert "no-store" in login.headers["Cache-Control"]
    token = re.search(r'name="csrf_token" value="([^"]+)"', login.get_data(as_text=True)).group(1)
    assert client.post("/admin/login", data={"username": "owner-test", "password": "password-test"}).status_code == 400
    result = client.post("/admin/login", data={"username": "owner-test", "password": "password-test", "csrf_token": token})
    assert result.status_code in (302, 303)
    with client.session_transaction() as state:
        assert state.get("ledger_admin_authenticated") is True
    assert client.get("/account").headers["Location"].endswith("/admin")
