"""Smoke-test the deployed application implementation using disposable data."""
import os
from contextlib import contextmanager
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PUBLIC_ROUTES = (
    "/", "/people", "/calendar", "/music", "/awards",
    "/awards/dancers-choice/2026", "/awards/dancers-choice/2023",
    "/awards/litefeet-awards", "/awards/hypeitup", "/admin/login",
)
PRIVATE_ROUTES = ("/admin", "/admin/lfa/submissions")


@contextmanager
def isolated_app():
    """Set the database before importing any application or seed modules."""
    if any(name in sys.modules for name in ("dca_rebuild.app", "dca_rebuild.config")):
        raise RuntimeError("Run this diagnostic in a fresh Python process")
    original = os.environ.get("DATABASE_URL")
    with TemporaryDirectory(prefix="vault-diagnostics-") as root:
        os.environ["DATABASE_URL"] = f"sqlite:///{Path(root) / 'audit.db'}"
        try:
            from dca_rebuild import app as module
            from dca_rebuild.seed_awards import seed
            if module.engine.url.get_backend_name() != "sqlite":
                raise RuntimeError("Refusing non-SQLite diagnostics")
            seed()
            module.app.testing = True
            yield module
        finally:
            if "dca_rebuild.app" in sys.modules:
                sys.modules["dca_rebuild.app"].engine.dispose()
            if original is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = original


def check_routes(client):
    failures = []
    for path in PUBLIC_ROUTES + PRIVATE_ROUTES:
        response = client.get(path, follow_redirects=False)
        allowed = {301, 302, 303, 307, 308, 401, 403} if path in PRIVATE_ROUTES else {200, 301, 302, 303, 307, 308}
        print(f"{response.status_code:3} {path} -> {response.headers.get('Location', '')}")
        if response.status_code not in allowed:
            failures.append((path, response.status_code))
    return failures


def main():
    with isolated_app() as module:
        with module.app.test_client() as client:
            failures = check_routes(client)
    print("Failures:", failures)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
