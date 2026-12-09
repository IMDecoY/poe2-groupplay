"""Password change (/account) and admin-issued reset links (/reset/{token})."""

from __future__ import annotations

import logging
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from poe2gp import auth, db
from poe2gp.app import create_app
from poe2gp.cli import InviteRedactingFilter
from poe2gp.config import Settings

OLD = "old-dummy-password-1"
NEW = "new-dummy-password-2"


def _conn(settings: Settings):
    return db.connect(settings.db_path)


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "no csrf field in page"
    return m.group(1)


def _login(c: TestClient, username: str, password: str):
    page = c.get("/login")
    return c.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": _csrf_from(page.text)},
        follow_redirects=False,
    )


def _mk_user(settings: Settings, username: str, *, admin: bool = False, password: str = OLD) -> int:
    conn = _conn(settings)
    try:
        return auth.create_user(conn, username, password, is_admin=admin)
    finally:
        conn.close()


def _change(c: TestClient, current: str, new: str, confirm: str | None = None, csrf=True):
    page = c.get("/account")
    data = {"current": current, "password": new, "confirm": new if confirm is None else confirm}
    if csrf:
        data["csrf_token"] = _csrf_from(page.text)
    return c.post("/account/password", data=data, follow_redirects=False)


@pytest.fixture
def alice(client: TestClient, settings: Settings) -> TestClient:
    _mk_user(settings, "alice")
    assert _login(client, "alice", OLD).status_code == 303
    return client


def _session_count(settings: Settings, username: str) -> int:
    conn = _conn(settings)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM sessions s JOIN users u ON u.id = s.user_id WHERE u.username = ?",
            (username,),
        ).fetchone()[0]
    finally:
        conn.close()


# --------------------------------------------------------------------------- change password


def test_account_requires_login(client: TestClient) -> None:
    resp = client.get("/account", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"].startswith("/login")


def test_account_page_shows_username_and_nav_link(alice: TestClient) -> None:
    html = alice.get("/account").text
    assert "alice" in html and 'name="current"' in html
    assert 'href="/account"' in html


def test_change_wrong_current_counts_attempt(alice: TestClient, settings: Settings) -> None:
    resp = _change(alice, "wrong-current-pw", NEW)
    assert resp.status_code == 401
    assert "incorrect" in resp.text
    assert NEW not in resp.text and "wrong-current-pw" not in resp.text
    conn = _conn(settings)
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = 'alice' AND success = 0"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 1  # login success row flipped to 1; only the wrong current counts


def test_change_rate_limited_without_checking(alice: TestClient) -> None:
    for _ in range(auth.RATE_LIMIT_FAILURES):
        assert _change(alice, "wrong-current-pw", NEW).status_code == 401
    # even the right current password is refused once blocked
    resp = _change(alice, OLD, NEW)
    assert resp.status_code == 429
    assert _login_fails(alice)


def _login_fails(c: TestClient) -> bool:
    c.cookies.clear()
    return _login(c, "alice", NEW).status_code != 303


def test_change_success(alice: TestClient, settings: Settings) -> None:
    # a second, separate session of the same user
    other = create_app(settings)
    with TestClient(other) as c2:
        assert _login(c2, "alice", OLD).status_code == 303
        assert c2.get("/account").status_code == 200
        assert _session_count(settings, "alice") == 2

        resp = _change(alice, OLD, NEW)
        assert resp.status_code == 303 and resp.headers["location"] == "/account?updated=1"
        assert (
            "Password changed" in alice.get("/account?updated=1").text
        )  # current session stays valid
        assert _session_count(settings, "alice") == 1
        # other session is gone
        gone = c2.get("/account", follow_redirects=False)
        assert gone.status_code == 303 and gone.headers["location"].startswith("/login")

    alice.cookies.clear()
    assert _login(alice, "alice", OLD).status_code == 401
    assert _login(alice, "alice", NEW).status_code == 303


def test_change_requires_csrf(alice: TestClient, settings: Settings) -> None:
    resp = _change(alice, OLD, NEW, csrf=False)
    assert resp.status_code == 403
    alice.cookies.clear()
    assert _login(alice, "alice", OLD).status_code == 303  # unchanged


def test_change_rejects_mismatch_weak_and_same(alice: TestClient) -> None:
    assert _change(alice, OLD, NEW, confirm="something-else-123").status_code == 400
    weak = _change(alice, OLD, "short")
    assert weak.status_code == 400 and "at least" in weak.text
    same = _change(alice, OLD, OLD)
    assert same.status_code == 400 and "differ" in same.text
    # none of these revoked the session or changed the password
    assert alice.get("/account").status_code == 200
    alice.cookies.clear()
    assert _login(alice, "alice", OLD).status_code == 303


# --------------------------------------------------------------------------- reset links


def _create_token(settings: Settings, user_id: int, created_by: int | None = None) -> str:
    conn = _conn(settings)
    try:
        return auth.create_password_reset(conn, user_id, created_by)
    finally:
        conn.close()


def _reset(c: TestClient, token: str, new: str = NEW, confirm: str | None = None):
    page = c.get("/login")  # any page hands out the anonymous CSRF token
    return c.post(
        f"/reset/{token}",
        data={
            "password": new,
            "confirm": new if confirm is None else confirm,
            "csrf_token": _csrf_from(page.text),
        },
        follow_redirects=False,
    )


def test_admin_reset_member_forbidden(member_client: TestClient) -> None:
    resp = member_client.post(
        "/admin/users/1/reset",
        data={"csrf_token": member_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert resp.status_code == 403


def test_admin_reset_requires_csrf(admin_client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    assert admin_client.post(f"/admin/users/{uid}/reset").status_code == 403


def test_admin_reset_shows_link_once_and_stores_hash(
    admin_client: TestClient, settings: Settings
) -> None:
    uid = _mk_user(settings, "bob")
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    resp = admin_client.post(f"/admin/users/{uid}/reset", data={"csrf_token": csrf})
    assert resp.status_code == 200
    m = re.search(r'value="http://testserver/reset/([^"]+)"', resp.text)
    assert m
    token = m.group(1)
    conn = _conn(settings)
    try:
        rows = conn.execute("SELECT * FROM password_resets").fetchall()
        assert len(rows) == 1
        assert rows[0]["token_hash"] == auth._sha256(token) != token
        assert token not in "".join(str(v) for v in tuple(rows[0]))
        assert rows[0]["user_id"] == uid and rows[0]["created_by"] is not None
    finally:
        conn.close()
    # shown once: the plain users page has no link
    assert token not in admin_client.get("/admin/users").text
    assert "Reset password</button>" in admin_client.get("/admin/users").text


def test_admin_reset_unknown_user_404(admin_client: TestClient) -> None:
    resp = admin_client.post(
        "/admin/users/9999/reset",
        data={"csrf_token": admin_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert resp.status_code == 404


def test_reset_public_and_works_once(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    token = _create_token(settings, uid)
    page = client.get(f"/reset/{token}", follow_redirects=False)
    assert page.status_code == 200 and 'name="confirm"' in page.text
    assert page.headers["cache-control"] == "no-store"

    resp = _reset(client, token)
    assert resp.status_code == 303 and resp.headers["location"] == "/login?reset=1"
    assert "poe2gp_session" not in resp.headers.get("set-cookie", "")  # no auto-login
    assert "Password updated" in client.get("/login?reset=1").text

    assert _login(client, "bob", OLD).status_code == 401
    assert _login(client, "bob", NEW).status_code == 303
    client.cookies.clear()
    # second use fails
    again = _reset(client, token, "another-dummy-pw-3")
    assert again.status_code == 400 and "invalid or expired" in again.text
    assert _login(client, "bob", NEW).status_code == 303


def test_reset_invalid_token_generic(client: TestClient) -> None:
    resp = client.get("/reset/nonsense")
    assert resp.status_code == 400
    assert "invalid or expired" in resp.text and "<form" not in resp.text.split("<main")[-1]


def test_reset_expired_token_fails(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    token = _create_token(settings, uid)
    conn = _conn(settings)
    try:
        conn.execute(
            "UPDATE password_resets SET expires_at = ?", (auth.iso(auth.utcnow() - timedelta(1)),)
        )
    finally:
        conn.close()
    assert client.get(f"/reset/{token}").status_code == 400
    conn = _conn(settings)
    try:
        with pytest.raises(auth.InvalidResetToken):
            auth.reset_password_with_token(conn, token, NEW)
    finally:
        conn.close()


def test_new_token_invalidates_older(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    first = _create_token(settings, uid)
    second = _create_token(settings, uid)
    assert client.get(f"/reset/{first}").status_code == 400
    assert client.get(f"/reset/{second}").status_code == 200


def test_reset_deletes_sessions(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    conn = _conn(settings)
    try:
        auth.create_session(conn, uid)
        auth.create_session(conn, uid)
    finally:
        conn.close()
    assert _session_count(settings, "bob") == 2
    assert _reset(client, _create_token(settings, uid)).status_code == 303
    assert _session_count(settings, "bob") == 0


def test_reset_disabled_user_fails(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    token = _create_token(settings, uid)
    conn = _conn(settings)
    try:
        conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (uid,))
        with pytest.raises(auth.InvalidResetToken):
            auth.reset_password_with_token(conn, token, NEW)
    finally:
        conn.close()
    assert client.get(f"/reset/{token}").status_code == 400


def test_admin_cannot_reset_disabled_user(admin_client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    conn = _conn(settings)
    try:
        conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (uid,))
    finally:
        conn.close()
    resp = admin_client.post(
        f"/admin/users/{uid}/reset",
        data={"csrf_token": admin_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert resp.status_code == 400 and "/reset/" not in resp.text


def test_reset_weak_or_mismatched_keeps_token(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    token = _create_token(settings, uid)
    assert _reset(client, token, "short").status_code == 400
    assert _reset(client, token, NEW, confirm="different-dummy-4").status_code == 400
    assert _reset(client, token).status_code == 303  # still usable


def test_reset_requires_csrf(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    token = _create_token(settings, uid)
    resp = client.post(f"/reset/{token}", data={"password": NEW, "confirm": NEW})
    assert resp.status_code == 403
    assert auth.reset_token_valid(_conn(settings), token)


def test_reset_bad_token_rate_limited(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    token = _create_token(settings, uid)
    for i in range(auth.RATE_LIMIT_FAILURES):
        assert client.get(f"/reset/bad-token-{i}").status_code == 400
    blocked = client.get(f"/reset/{token}")  # even a valid token is refused now
    assert blocked.status_code == 429


def test_access_log_filter_redacts_reset_token() -> None:
    f = InviteRedactingFilter()
    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "f",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/reset/SECRET-token_123", "1.1", 200),
        None,
    )
    assert f.filter(rec)
    full = logging.LogRecord(
        "uvicorn.access", logging.INFO, "f", 1, "%s", ("https://h.example/reset/SECRET2?x=1",), None
    )
    assert f.filter(full)
    assert full.args == ("https://h.example/reset/<redacted>?x=1",)
    assert "SECRET" not in rec.getMessage()
    assert "/reset/<redacted>" in rec.getMessage()
    rec2 = logging.LogRecord("uvicorn.access", logging.INFO, "f", 1, "%s", ("/invite/abc",), None)
    f.filter(rec2)
    assert rec2.args == ("/invite/<redacted>",)


def test_login_and_reset_limiters_are_separate(client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    token = _create_token(settings, uid)
    for _ in range(auth.RATE_LIMIT_FAILURES):
        assert _login(client, "nobody", "wrong-dummy-pw-9").status_code == 401
    assert _login(client, "bob", OLD).status_code == 429  # this ip is blocked for login
    assert client.get(f"/reset/{token}").status_code == 200  # but not for reset links

    for i in range(auth.RATE_LIMIT_FAILURES):
        assert client.get(f"/reset/bad-token-{i}").status_code == 400
    assert client.get(f"/reset/{token}").status_code == 429
    conn = _conn(settings)
    try:
        assert auth.login_blocked(conn, "bob", "testclient")  # login side still blocked by logins
        conn.execute("DELETE FROM login_attempts WHERE username NOT LIKE 'reset:%'")
        assert not auth.login_blocked(conn, "bob", "testclient")  # reset failures don't block login
    finally:
        conn.close()


def test_link_base_uses_public_url_when_set(admin_client: TestClient, settings: Settings) -> None:
    import dataclasses

    custom = dataclasses.replace(settings, public_url="https://poe2.example.com/")
    admin_client.app.state.settings = custom  # type: ignore[attr-defined]
    uid = _mk_user(custom, "bob")
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    r = admin_client.post(f"/admin/users/{uid}/reset", data={"csrf_token": csrf})
    assert 'value="https://poe2.example.com/reset/' in r.text
    r = admin_client.post("/admin/users/invite", data={"csrf_token": csrf})
    assert 'value="https://poe2.example.com/invite/' in r.text


def test_link_base_falls_back_to_request_url(
    admin_client: TestClient, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    uid = _mk_user(settings, "bob")
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    with caplog.at_level(logging.WARNING):
        r = admin_client.post(f"/admin/users/{uid}/reset", data={"csrf_token": csrf})
        i = admin_client.post("/admin/users/invite", data={"csrf_token": csrf})
    assert 'value="http://testserver/reset/' in r.text
    assert 'value="http://testserver/invite/' in i.text
    assert "POE2GP_PUBLIC_URL is not set" in caplog.text


def test_disable_deletes_pending_resets(admin_client: TestClient, settings: Settings) -> None:
    uid = _mk_user(settings, "bob")
    token = _create_token(settings, uid)
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    admin_client.post(f"/admin/users/{uid}/disable", data={"csrf_token": csrf})
    admin_client.post(f"/admin/users/{uid}/enable", data={"csrf_token": csrf})
    conn = _conn(settings)
    try:
        assert conn.execute("SELECT COUNT(*) FROM password_resets").fetchone()[0] == 0
        assert not auth.reset_token_valid(conn, token)
    finally:
        conn.close()
