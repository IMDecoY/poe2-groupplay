from __future__ import annotations

import dataclasses
import hashlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp import auth, db
from poe2gp.app import create_app
from poe2gp.config import Settings

PASSWORD = "correct-horse-battery"


def _conn(settings: Settings):
    return db.connect(settings.db_path)


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "no csrf field in page"
    return m.group(1)


def _login(c: TestClient, username: str, password: str, next_: str = ""):
    page = c.get("/login")
    return c.post(
        "/login",
        data={
            "username": username,
            "password": password,
            "next": next_,
            "csrf_token": _csrf_from(page.text),
        },
        follow_redirects=False,
    )


@pytest.fixture
def user_in_db(client: TestClient, settings: Settings) -> str:
    conn = _conn(settings)
    try:
        auth.create_user(conn, "alice", PASSWORD)
    finally:
        conn.close()
    return "alice"


@pytest.mark.parametrize("path", ["/", "/l/anything/", "/admin/users", "/admin/leagues"])
def test_redirect_to_login(client: TestClient, path: str) -> None:
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login")


def test_redirect_includes_next(client: TestClient) -> None:
    resp = client.get("/admin/users", follow_redirects=False)
    assert resp.headers["location"] == "/login?next=%2Fadmin%2Fusers"


def test_public_paths(client: TestClient) -> None:
    assert client.get("/healthz").status_code == 200
    assert client.get("/login").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/invite/doesnotexist").status_code == 400
    assert client.get("/reset/doesnotexist").status_code == 400  # public (generic page)


def test_login_sets_cookie_hash_only(
    client: TestClient, settings: Settings, user_in_db: str
) -> None:
    resp = _login(client, user_in_db, PASSWORD)
    assert resp.status_code == 303
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith("poe2gp_session=")
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie or "SameSite=Lax" in cookie
    assert "Secure" not in cookie  # public_url is http in tests
    token = client.cookies.get("poe2gp_session")
    assert token and len(token) >= 40
    conn = _conn(settings)
    try:
        rows = conn.execute("SELECT token_hash FROM sessions").fetchall()
    finally:
        conn.close()
    assert [r[0] for r in rows] == [hashlib.sha256(token.encode()).hexdigest()]
    assert token not in rows[0][0]


def test_secure_cookie_when_https(tmp_path: Path, settings: Settings) -> None:
    s = dataclasses.replace(settings, public_url="https://poe.example.com")
    with TestClient(create_app(s)) as c:
        conn = _conn(s)
        try:
            auth.create_user(conn, "alice", PASSWORD)
        finally:
            conn.close()
        resp = _login(c, "alice", PASSWORD)
    assert "Secure" in resp.headers["set-cookie"]


def test_login_wrong_password(client: TestClient, user_in_db: str) -> None:
    resp = _login(client, user_in_db, "wrong-password-here")
    assert resp.status_code == 401
    assert "Invalid username or password" in resp.text
    assert "poe2gp_session" not in client.cookies


def test_login_then_access(client: TestClient, user_in_db: str) -> None:
    resp = _login(client, user_in_db, PASSWORD, "/admin/leagues")
    assert resp.headers["location"] == "/admin/leagues"
    # logged in: members are allowed past login (admin pages say 403, not redirect)
    assert client.get("/admin/leagues", follow_redirects=False).status_code == 403


def test_rate_limit(client: TestClient, user_in_db: str) -> None:
    for _ in range(5):
        assert _login(client, user_in_db, "nope-nope-nope").status_code == 401
    resp = _login(client, user_in_db, PASSWORD)  # correct password now still blocked
    assert resp.status_code == 429


def test_rate_limit_per_ip(client: TestClient, user_in_db: str) -> None:
    for i in range(5):
        assert _login(client, f"ghost{i}", "nope-nope-nope").status_code == 401
    assert _login(client, user_in_db, PASSWORD).status_code == 429


def test_rate_limit_ip_header_needs_trust_proxy(settings: Settings) -> None:
    def hit(c: TestClient, ip: str, name: str):
        page = c.get("/login")
        return c.post(
            "/login",
            data={"username": name, "password": "x" * 12, "csrf_token": _csrf_from(page.text)},
            headers={"CF-Connecting-IP": ip},
        )

    with TestClient(create_app(settings)) as c:  # header ignored: all share the socket IP
        for i in range(5):
            hit(c, f"10.0.0.{i}", f"u{i}")
        assert hit(c, "10.9.9.9", "other").status_code == 429

    proxied = dataclasses.replace(settings, trust_proxy=True)
    with TestClient(create_app(proxied)) as c:  # header honoured: separate IPs
        for _ in range(5):
            hit(c, "10.1.1.1", "x" + str(_))
        assert hit(c, "10.1.1.1", "another").status_code == 429
        assert hit(c, "10.2.2.2", "another").status_code == 401


def test_csrf_required(admin_client: TestClient) -> None:
    resp = admin_client.post("/admin/users/invite")
    assert resp.status_code == 403
    resp = admin_client.post("/admin/users/invite", data={"csrf_token": "wrong"})
    assert resp.status_code == 403
    resp = admin_client.post("/logout", data={})
    assert resp.status_code == 403
    ok = admin_client.post("/admin/users/invite", data={"csrf_token": admin_client.csrf_token})  # type: ignore[attr-defined]
    assert ok.status_code == 200
    via_header = admin_client.post(
        "/admin/users/invite",
        headers={"X-CSRF-Token": admin_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert via_header.status_code == 200


def test_csrf_required_on_login(client: TestClient, user_in_db: str) -> None:
    resp = client.post("/login", data={"username": user_in_db, "password": PASSWORD})
    assert resp.status_code == 403


def test_invite_flow(admin_client: TestClient, settings: Settings) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    resp = admin_client.post("/admin/users/invite", data={"csrf_token": csrf})
    m = re.search(r"http://testserver/invite/([A-Za-z0-9_-]+)", resp.text)
    assert m
    code = m.group(1)
    conn = _conn(settings)
    try:
        stored = conn.execute("SELECT code_hash FROM invites").fetchone()[0]
    finally:
        conn.close()
    assert stored == hashlib.sha256(code.encode()).hexdigest() != code

    with TestClient(create_app(settings)) as newbie:
        page = newbie.get(f"/invite/{code}")
        assert page.status_code == 200
        token = _csrf_from(page.text)
        short = newbie.post(
            f"/invite/{code}",
            data={
                "username": "newbie",
                "password": "short",
                "confirm": "short",
                "csrf_token": token,
            },
        )
        assert short.status_code == 400
        badname = newbie.post(
            f"/invite/{code}",
            data={
                "username": "a b",
                "password": PASSWORD,
                "confirm": PASSWORD,
                "csrf_token": token,
            },
        )
        assert badname.status_code == 400
        ok = newbie.post(
            f"/invite/{code}",
            data={
                "username": "newbie",
                "password": PASSWORD,
                "confirm": PASSWORD,
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert "poe2gp_session" in newbie.cookies

    with TestClient(create_app(settings)) as late:  # reuse -> 400 (page and POST)
        assert late.get(f"/invite/{code}").status_code == 400
        reuse = late.post(
            f"/invite/{code}",
            data={
                "username": "other",
                "password": PASSWORD,
                "confirm": PASSWORD,
                "csrf_token": _csrf_from(late.get("/login").text),
            },
        )
        assert reuse.status_code == 400

    conn = _conn(settings)
    try:
        row = conn.execute("SELECT * FROM users WHERE username = 'newbie'").fetchone()
        used = conn.execute("SELECT used_by, used_at FROM invites").fetchone()
    finally:
        conn.close()
    assert row["is_admin"] == 0
    assert used["used_by"] == row["id"] and used["used_at"]


def test_invite_expired(admin_client: TestClient, settings: Settings) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    resp = admin_client.post("/admin/users/invite", data={"csrf_token": csrf})
    code = re.search(r"/invite/([A-Za-z0-9_-]+)", resp.text).group(1)  # type: ignore[union-attr]
    conn = _conn(settings)
    try:
        conn.execute("UPDATE invites SET expires_at = '2000-01-01T00:00:00Z'")
    finally:
        conn.close()
    with TestClient(create_app(settings)) as c:
        page = c.get(f"/invite/{code}")
        assert page.status_code == 400
        post = c.post(
            f"/invite/{code}",
            data={
                "username": "late",
                "password": PASSWORD,
                "confirm": PASSWORD,
                "csrf_token": "x" * 30,
            },
        )
        assert post.status_code == 403  # csrf cookie missing: rejected before anything else


def test_invite_expired_register_rejected(admin_client: TestClient, settings: Settings) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    resp = admin_client.post("/admin/users/invite", data={"csrf_token": csrf})
    code = re.search(r"/invite/([A-Za-z0-9_-]+)", resp.text).group(1)  # type: ignore[union-attr]
    with TestClient(create_app(settings)) as c:
        token = _csrf_from(c.get(f"/invite/{code}").text)
        conn = _conn(settings)
        try:
            conn.execute("UPDATE invites SET expires_at = '2000-01-01T00:00:00Z'")
        finally:
            conn.close()
        post = c.post(
            f"/invite/{code}",
            data={
                "username": "late",
                "password": PASSWORD,
                "confirm": PASSWORD,
                "csrf_token": token,
            },
        )
    assert post.status_code == 400
    conn = _conn(settings)
    try:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE username='late'").fetchone()[0] == 0
    finally:
        conn.close()


def test_admin_only(member_client: TestClient) -> None:
    csrf = member_client.csrf_token  # type: ignore[attr-defined]
    assert member_client.get("/admin/users").status_code == 403
    assert member_client.get("/admin/leagues").status_code == 403
    assert member_client.post("/admin/users/invite", data={"csrf_token": csrf}).status_code == 403
    assert (
        member_client.post("/admin/users/1/disable", data={"csrf_token": csrf}).status_code == 403
    )


def test_admin_seed(tmp_path: Path, settings: Settings) -> None:
    s = dataclasses.replace(settings, admin_user="root", admin_password="a-very-long-secret")
    with TestClient(create_app(s)):
        pass
    with TestClient(create_app(s)):  # second start must not duplicate / reset
        pass
    conn = _conn(s)
    try:
        rows = conn.execute("SELECT username, is_admin, pw_hash FROM users").fetchall()
        assert [(r["username"], r["is_admin"]) for r in rows] == [("root", 1)]
        assert auth.verify_password("a-very-long-secret", rows[0]["pw_hash"])
        conn.execute("DELETE FROM users")
        auth.create_user(conn, "someone", PASSWORD)
    finally:
        conn.close()
    with TestClient(create_app(s)):  # users exist -> no seeding
        pass
    conn = _conn(s)
    try:
        assert [r[0] for r in conn.execute("SELECT username FROM users")] == ["someone"]
    finally:
        conn.close()


def test_logout(admin_client: TestClient, settings: Settings) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    token = admin_client.cookies.get("poe2gp_session")
    resp = admin_client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/login"
    conn = _conn(settings)
    try:
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    finally:
        conn.close()
    admin_client.cookies.set("poe2gp_session", token)  # stale cookie no longer works
    assert admin_client.get("/admin/users", follow_redirects=False).status_code == 303


@pytest.mark.parametrize(
    "value,expected",
    [
        ("/l/foo/builds", "/l/foo/builds"),
        ("/admin/users?x=1", "/admin/users?x=1"),
        ("//evil.com", "/"),
        ("https://evil.com/", "/"),
        ("/\\evil.com", "/"),
        ("javascript:alert(1)", "/"),
        ("evil", "/"),
        ("", "/"),
        ("/ok\r\nSet-Cookie: x=1", "/"),
    ],
)
def test_next_param_local_only(value: str, expected: str) -> None:
    assert auth.safe_next(value) == expected


def test_next_param_login_redirect(client: TestClient, user_in_db: str) -> None:
    resp = _login(client, user_in_db, PASSWORD, "//evil.com")
    assert resp.headers["location"] == "/"


def test_disabled_user(admin_client: TestClient, settings: Settings) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    conn = _conn(settings)
    try:
        uid = auth.create_user(conn, "carol", PASSWORD)
    finally:
        conn.close()
    with TestClient(create_app(settings)) as carol:
        assert _login(carol, "carol", PASSWORD).status_code == 303
        assert carol.get("/admin/leagues").status_code == 403  # logged in
        r = admin_client.post(f"/admin/users/{uid}/disable", data={"csrf_token": csrf})
        assert r.status_code == 200
        # existing session is gone, and new logins are refused
        assert carol.get("/admin/leagues", follow_redirects=False).status_code == 303
        assert _login(carol, "carol", PASSWORD).status_code == 401
        admin_client.post(f"/admin/users/{uid}/enable", data={"csrf_token": csrf})
        assert _login(carol, "carol", PASSWORD).status_code == 303


def test_admin_cannot_lock_self_out(admin_client: TestClient, settings: Settings) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    conn = _conn(settings)
    try:
        uid = conn.execute("SELECT id FROM users WHERE username = 'boss'").fetchone()[0]
    finally:
        conn.close()
    assert (
        admin_client.post(f"/admin/users/{uid}/disable", data={"csrf_token": csrf}).status_code
        == 400
    )
    assert (
        admin_client.post(f"/admin/users/{uid}/admin", data={"csrf_token": csrf}).status_code == 400
    )


def test_toggle_admin(admin_client: TestClient, settings: Settings) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    conn = _conn(settings)
    try:
        uid = auth.create_user(conn, "dave", PASSWORD)
    finally:
        conn.close()
    r = admin_client.post(
        f"/admin/users/{uid}/admin", data={"csrf_token": csrf}, follow_redirects=False
    )
    assert r.status_code == 303
    conn = _conn(settings)
    try:
        assert conn.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()[0] == 1
    finally:
        conn.close()


def test_password_hash_format() -> None:
    h = auth.hash_password("some password")
    parts = h.split("$")
    assert parts[:4] == ["scrypt", str(2**14), "8", "1"]
    assert len(bytes.fromhex(parts[4])) == 16
    assert len(parts[5]) == 128
    assert h != auth.hash_password("some password")  # per-user salt
    assert auth.verify_password("some password", h)
    assert not auth.verify_password("other password", h)
    assert not auth.verify_password("x", "garbage")
    assert not auth.verify_password("x", "scrypt$999999999$8$1$00$00")


def test_blocked_retry_does_not_grow_attempts(user_in_db: str, settings: Settings) -> None:
    conn = _conn(settings)
    try:
        for _ in range(auth.RATE_LIMIT_FAILURES):
            pending = auth.begin_login_attempt(conn, user_in_db, "1.2.3.4")
            auth.finalize_login_attempt(pending, success=False)
        n = conn.execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0]
        assert n == auth.RATE_LIMIT_FAILURES
        again = auth.begin_login_attempt(conn, user_in_db, "1.2.3.4")
        assert again.blocked is True
        assert again.row_id in (0, None)
        auth.finalize_login_attempt(again, success=True)  # no row to update
        assert conn.execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0] == n
    finally:
        conn.close()
