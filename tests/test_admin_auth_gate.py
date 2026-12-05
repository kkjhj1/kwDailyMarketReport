"""Admin entry password gate (L2): session cookie, global /api/* guard, login rate limit, UI gate."""
from __future__ import annotations

import re
import secrets
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

import admin_server
from admin_server import create_admin_app
from market_brief.admin_ui import ADMIN_DASHBOARD_HTML

AUTH_ENV_KEYS = (
    "ADMIN_PASSWORD",
    "ADMIN_API_TOKEN",
    "ADMIN_SESSION_SECRET",
    "ADMIN_COOKIE_SECURE",
    "ADMIN_ALLOWED_ORIGINS",
    "ADMIN_TRUSTED_PROXIES",
)
PUBLIC_API = {"/api/login", "/api/logout", "/api/auth/status", "/api/chungyak/calendar", "/api/chungyak/listings",
              "/api/status"}


@pytest.fixture(autouse=True)
def _clean_auth_env(monkeypatch):
    for key in AUTH_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    admin_server._LOGIN_FAILURES.clear()
    yield
    admin_server._LOGIN_FAILURES.clear()


def _make_client(tmp_path: Path) -> TestClient:
    app = create_admin_app(db_path=str(tmp_path / "auth.sqlite3"), env_path=tmp_path / "missing.env")
    return TestClient(app)


@pytest.fixture
def password(monkeypatch) -> str:
    value = secrets.token_urlsafe(18)
    monkeypatch.setenv("ADMIN_PASSWORD", value)
    return value


def _concrete_api_routes(app) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for route in app.routes:
        if not isinstance(route, Route) or not route.path.startswith("/api/"):
            continue
        if route.path in PUBLIC_API:
            continue
        path = re.sub(r"\{[^}]+\}", "1", route.path)
        for method in sorted(route.methods or {"GET"}):
            if method in {"HEAD", "OPTIONS"}:
                continue
            out.append((method, path))
    return out


def _login(client: TestClient, pw: str, remember: bool = True):
    return client.post("/api/login", json={"password": pw, "remember": remember})


# ---------------------------------------------------------------------------
# Dev / test mode (no secrets configured)
# ---------------------------------------------------------------------------
def test_dev_mode_is_open_and_backward_compatible(tmp_path):
    client = _make_client(tmp_path)
    st = client.get("/api/auth/status").json()
    assert st == {"auth_required": False, "authenticated": True}
    html = client.get("/").text
    assert 'data-auth-required="false"' in html
    assert 'data-authenticated="true"' in html
    for path in ("/api/platform/bots", "/api/history", "/api/settings", "/api/status"):
        assert client.get(path).status_code == 200, path
    # PII / strict routes still fail closed with 503 when nothing is configured.
    assert client.get("/api/kids/catalog").status_code == 503
    assert _login(client, "anything").json()["auth_required"] is False


# ---------------------------------------------------------------------------
# Password mode
# ---------------------------------------------------------------------------
def test_root_injects_unauthenticated_state(tmp_path, password):
    client = _make_client(tmp_path)
    res = client.get("/")
    assert res.status_code == 200
    assert 'data-auth-required="true"' in res.text
    assert 'data-authenticated="false"' in res.text
    assert password not in res.text
    assert client.get("/api/auth/status").json() == {"auth_required": True, "authenticated": False}


def test_every_non_public_api_route_requires_login(tmp_path, password):
    client = _make_client(tmp_path)
    routes = _concrete_api_routes(client.app)
    assert len(routes) > 40
    failures = []
    for method, path in routes:
        res = client.request(method, path, json={})
        if res.status_code != 401:
            failures.append((method, path, res.status_code))
    assert not failures, failures


def test_public_allowlist_not_blocked(tmp_path, password):
    client = _make_client(tmp_path)
    for path in ("/healthz", "/api/auth/status", "/api/chungyak/calendar", "/api/chungyak/listings",
                 "/kids/guide/unknown-content", "/chungyak", "/"):
        assert client.get(path).status_code != 401, path
    # /api/status is a public non-PII health endpoint used by telegram_bot_runner.
    assert client.get("/api/status").status_code == 200


def test_public_allowlist_matches_server_constant():
    assert admin_server.ADMIN_PUBLIC_API_PATHS == frozenset(PUBLIC_API)


def test_login_wrong_password_then_rate_limited(tmp_path, password):
    client = _make_client(tmp_path)
    for _ in range(admin_server.ADMIN_LOGIN_MAX_FAILURES):
        assert _login(client, "wrong-" + secrets.token_hex(4)).status_code == 401
    locked = _login(client, password)
    assert locked.status_code == 429
    assert int(locked.headers["Retry-After"]) > 0
    assert "admin_session" not in locked.headers.get("set-cookie", "")


def test_successful_login_resets_failures(tmp_path, password):
    client = _make_client(tmp_path)
    for _ in range(admin_server.ADMIN_LOGIN_MAX_FAILURES - 1):
        assert _login(client, "nope").status_code == 401
    assert _login(client, password).status_code == 200
    assert not admin_server._LOGIN_FAILURES


def test_login_sets_httponly_lax_cookie_without_secure_by_default(tmp_path, password):
    client = _make_client(tmp_path)
    res = _login(client, password)
    assert res.status_code == 200
    body = res.json()
    assert body["success"] is True and body["authenticated"] is True
    assert password not in res.text
    cookie = res.headers["set-cookie"]
    assert cookie.startswith("admin_session=")
    assert "HttpOnly" in cookie
    assert re.search(r"SameSite=lax", cookie, re.IGNORECASE)
    assert "Max-Age=7776000" in cookie
    assert "Secure" not in cookie


def test_login_without_remember_sets_session_cookie(tmp_path, password):
    client = _make_client(tmp_path)
    cookie = _login(client, password, remember=False).headers["set-cookie"]
    assert "Max-Age" not in cookie


def test_login_secure_cookie_when_configured(tmp_path, password, monkeypatch):
    monkeypatch.setenv("ADMIN_COOKIE_SECURE", "true")
    client = _make_client(tmp_path)
    cookie = _login(client, password).headers["set-cookie"]
    assert "Secure" in cookie


def test_session_cookie_unlocks_protected_routes(tmp_path, password):
    client = _make_client(tmp_path)
    assert _login(client, password).status_code == 200
    html = client.get("/").text
    assert 'data-auth-required="true"' in html
    assert 'data-authenticated="true"' in html
    assert client.get("/api/auth/status").json() == {"auth_required": True, "authenticated": True}
    for path in ("/api/platform/bots", "/api/history", "/api/settings", "/api/kids/catalog"):
        assert client.get(path).status_code == 200, path
    if admin_server._HAS_ADMISSION_MODULE:
        assert client.get("/api/admission/status").status_code == 200


def test_tampered_expired_malformed_cookies_rejected(tmp_path, password):
    client = _make_client(tmp_path)
    valid = admin_server._create_session_cookie_value()
    payload, sig = valid.rsplit(".", 1)
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    expired = admin_server._create_session_cookie_value(ttl_sec=-10)
    forged_exp = f"{int(time.time()) + 999999999}:admin.{sig}"
    bad_values = [f"{payload}.{flipped}", expired, forged_exp, "garbage", "123:admin", "x:admin.abc", ""]
    for bad in bad_values:
        client.cookies.clear()
        client.cookies.set("admin_session", bad)
        assert client.get("/api/platform/bots").status_code == 401, bad
    client.cookies.clear()
    client.cookies.set("admin_session", valid)
    assert client.get("/api/platform/bots").status_code == 200


def test_cookie_invalid_after_secret_rotation(tmp_path, password, monkeypatch):
    client = _make_client(tmp_path)
    assert _login(client, password).status_code == 200
    monkeypatch.setenv("ADMIN_PASSWORD", secrets.token_urlsafe(18))
    assert client.get("/api/platform/bots").status_code == 401


def test_logout_clears_cookie(tmp_path, password):
    client = _make_client(tmp_path)
    assert _login(client, password).status_code == 200
    assert client.get("/api/platform/bots").status_code == 200
    res = client.post("/api/logout")
    assert res.status_code == 200
    cookie = res.headers["set-cookie"]
    assert cookie.startswith("admin_session=")
    assert "Max-Age=0" in cookie
    assert client.get("/api/platform/bots").status_code == 401


def test_password_header_accepted_but_password_query_rejected(tmp_path, password):
    client = _make_client(tmp_path)
    assert client.get("/api/platform/bots", headers={"X-Admin-Token": password}).status_code == 200
    assert client.get("/api/platform/bots", params={"admin_token": password}).status_code == 401


# ---------------------------------------------------------------------------
# Legacy ADMIN_API_TOKEN compatibility
# ---------------------------------------------------------------------------
def test_api_token_header_and_query_compat(tmp_path, monkeypatch):
    token = secrets.token_urlsafe(18)
    monkeypatch.setenv("ADMIN_API_TOKEN", token)
    client = _make_client(tmp_path)
    assert client.get("/api/platform/bots").status_code == 401
    assert client.get("/api/platform/bots", headers={"X-Admin-Token": token}).status_code == 200
    assert client.get("/api/platform/bots", params={"admin_token": token}).status_code == 200
    assert client.get("/api/platform/bots", headers={"X-Admin-Token": "bad"}).status_code == 401
    # Strict kids route: header only, never query.
    assert client.get("/api/kids/catalog", headers={"X-Admin-Token": token}).status_code == 200
    # Login falls back to the API token when ADMIN_PASSWORD is unset.
    assert _login(client, token).status_code == 200
    assert client.get("/api/kids/catalog").status_code == 200


def test_password_takes_precedence_over_token_for_login(tmp_path, password, monkeypatch):
    token = secrets.token_urlsafe(18)
    monkeypatch.setenv("ADMIN_API_TOKEN", token)
    client = _make_client(tmp_path)
    assert _login(client, token).status_code == 401
    assert _login(client, password).status_code == 200
    # With a token configured, the password is not accepted as X-Admin-Token.
    client.cookies.clear()
    assert client.get("/api/platform/bots", headers={"X-Admin-Token": password}).status_code == 401
    assert client.get("/api/platform/bots", headers={"X-Admin-Token": token}).status_code == 200


def test_cors_restricted_when_auth_configured(tmp_path, password):
    client = _make_client(tmp_path)
    evil = client.options("/api/auth/status", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"})
    assert evil.headers.get("access-control-allow-origin") != "http://evil.example"
    ok = client.options("/api/auth/status", headers={"Origin": "http://127.0.0.1:8002", "Access-Control-Request-Method": "GET"})
    assert ok.headers.get("access-control-allow-origin") == "http://127.0.0.1:8002"


def test_env_loader_respects_os_precedence(tmp_path, monkeypatch):
    env_file = tmp_path / "x.env"
    file_pw = secrets.token_hex(8)
    os_tok = secrets.token_hex(8)
    env_file.write_text(f"ADMIN_PASSWORD={file_pw}\nADMIN_API_TOKEN=from-file\nOTHER_KEY=ignored\n", encoding="utf-8")
    monkeypatch.setenv("ADMIN_API_TOKEN", os_tok)
    monkeypatch.delenv("OTHER_KEY", raising=False)
    admin_server._load_env_vars_from_file(env_file)
    import os
    try:
        assert os.environ["ADMIN_PASSWORD"] == file_pw
        assert os.environ["ADMIN_API_TOKEN"] == os_tok
        assert "OTHER_KEY" not in os.environ
    finally:
        os.environ.pop("ADMIN_PASSWORD", None)
    admin_server._load_env_vars_from_file(tmp_path / "nope.env")  # missing file is a no-op


# ---------------------------------------------------------------------------
# UI static checks
# ---------------------------------------------------------------------------
def test_ui_gate_markup_present():
    html = ADMIN_DASHBOARD_HTML
    for marker in ('id="adminLoginGate"', 'id="loginPasswordInput"', 'id="loginRememberCheck"',
                   'id="btnAdminLogout"', 'id="loginSubmitBtn"', 'id="loginErrorMsg"', 'data-auth-action="logout"',
                   'autocomplete="current-password"'):
        assert marker in html, marker
    assert html.index('id="adminLoginGate"') < html.index('<header class="header">')
    gate_start = html.index('id="adminLoginGate"')
    gate = html[gate_start:html.index("</form>", gate_start)]
    assert "min-height:44px" in gate
    assert "onclick" not in gate
    assert 'body[data-auth-required="true"][data-authenticated="false"] #adminLoginGate' in html
    assert 'body[data-auth-required="true"][data-authenticated="false"] main.container' in html
    assert "max-width: 400px" in html
    assert "bootAdminConsole();" in html
    assert "/api/auth/status" in html and "/api/login" in html and "/api/logout" in html


def test_ui_inline_script_parses_in_node(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    html = ADMIN_DASHBOARD_HTML
    js = html[html.index("<script>") + len("<script>"):html.rindex("</script>")]
    path = tmp_path / "admin.js"
    path.write_text(js, encoding="utf-8")
    proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr
