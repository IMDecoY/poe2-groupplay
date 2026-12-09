"""Authentication: scrypt passwords, server-side sessions, CSRF, invites, login rate limit.

Contract used by all web routers:
- ``User``: the logged-in user.
- ``current_user(request)``: the user or None.
- ``require_user``: FastAPI dependency; anonymous -> ``LoginRequired`` (app redirects to /login).
- ``require_admin``: dependency (depends on ``require_user``); members -> HTTP 403.
- ``csrf_protect``: dependency for every state-changing route; checks form field
  ``csrf_token`` or header ``X-CSRF-Token`` / ``HX-CSRF`` -> HTTP 403 when missing/invalid.
- ``csrf_token(request)``: token for templates (``web.deps.render`` passes it as ``csrf_token``).
  Logged-in users get their per-session token; anonymous visitors get a double-submit cookie
  token (``poe2gp_csrf``) so login/invite forms are protected too.

Secrets (passwords, session tokens, invite codes, reset tokens) are never logged; only SHA-256
digests of session tokens, invite codes and reset tokens are stored.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response

from poe2gp import db

if TYPE_CHECKING:
    from poe2gp.config import Settings

logger = logging.getLogger(__name__)

SESSION_COOKIE = "poe2gp_session"
ANON_CSRF_COOKIE = "poe2gp_csrf"
SESSION_DAYS = 30
INVITE_DAYS = 7
RESET_HOURS = 24
RATE_LIMIT_FAILURES = 5
RATE_LIMIT_WINDOW = timedelta(minutes=15)
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 256

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_MAX_N = 2**17
_SCRYPT_MAXMEM = 256 * 1024 * 1024
_USERNAME_RE = re.compile(r"[A-Za-z0-9_-]{3,32}")
_SAFE_NEXT_RE = re.compile(r"/[A-Za-z0-9_\-./~%!$&'()*+,;=:@?#]*")


@dataclass(frozen=True)
class User:
    id: int
    username: str
    is_admin: bool


class LoginRequired(Exception):
    """Raised by ``require_user`` for anonymous requests."""


# --------------------------------------------------------------------------- time helpers


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- passwords


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    if not (2 <= n <= _SCRYPT_MAX_N and 1 <= r <= 32 and 1 <= p <= 4) or not expected:
        return False
    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=_SCRYPT_MAXMEM,
            dklen=len(expected),
        )
    except ValueError:
        return False
    return hmac.compare_digest(actual, expected)


_DUMMY_HASH = hash_password("dummy-password-for-timing")


def burn_password_check(password: str) -> None:
    """Spend the same time as a real check (unknown user / disabled user)."""
    verify_password(password, _DUMMY_HASH)


def validate_username(username: str) -> str | None:
    """Return an error message, or None when the username is acceptable."""
    if not _USERNAME_RE.fullmatch(username):
        return "Username must be 3-32 characters: letters, digits, underscore or hyphen."
    return None


def validate_password(password: str) -> str | None:
    if len(password) < MIN_PASSWORD_LEN:
        return f"Password must be at least {MIN_PASSWORD_LEN} characters."
    if len(password) > MAX_PASSWORD_LEN:
        return f"Password must be at most {MAX_PASSWORD_LEN} characters."
    return None


# --------------------------------------------------------------------------- users


def create_user(
    conn: sqlite3.Connection, username: str, password: str, *, is_admin: bool = False
) -> int:
    """Insert a user (no validation of policy; callers validate). Raises IntegrityError on dup."""
    cur = conn.execute(
        "INSERT INTO users (username, pw_hash, is_admin) VALUES (?, ?, ?)",
        (username, hash_password(password), 1 if is_admin else 0),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def seed_admin(settings: Settings) -> bool:
    """Create the admin from ADMIN_USER/ADMIN_PASSWORD when the users table is empty.

    Invalid env credentials are logged and skipped (startup must not crash).
    """
    if not settings.admin_user or not settings.admin_password:
        return False
    for problem in (
        validate_username(settings.admin_user),
        validate_password(settings.admin_password),
    ):
        if problem:
            logger.error("Skipping admin seed (bad POE2GP_ADMIN_* credentials): %s", problem)
            return False
    conn = db.connect(settings.db_path)
    try:
        with db.transaction(conn):
            count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if count:
                return False
            create_user(conn, settings.admin_user, settings.admin_password, is_admin=True)
    finally:
        conn.close()
    logger.info("Seeded admin user %r", settings.admin_user)
    return True


def authenticate(conn: sqlite3.Connection, username: str, password: str) -> sqlite3.Row | None:
    """Return the user row when credentials are right and the account is enabled."""
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if row is None:
        burn_password_check(password)
        return None
    ok = verify_password(password, row["pw_hash"])
    if not ok or row["disabled"]:
        return None
    return row


# --------------------------------------------------------------------------- sessions


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def create_session(conn: sqlite3.Connection, user_id: int) -> str:
    """Create a session and return the raw cookie token (only its hash is stored)."""
    token = secrets.token_urlsafe(32)
    now = utcnow()
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (iso(now),))
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, csrf_token, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            _sha256(token),
            user_id,
            secrets.token_urlsafe(32),
            iso(now),
            iso(now + timedelta(days=SESSION_DAYS)),
        ),
    )
    return token


def delete_session(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_sha256(token),))


def _secure_cookies(settings: Settings) -> bool:
    return settings.public_url.lower().startswith("https://")


def is_secure(request: Request) -> bool:
    return _secure_cookies(request.app.state.settings)


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=is_secure(request),
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")


def _load_session(request: Request) -> tuple[User, str] | None:
    """Return (user, csrf_token) for the request's session cookie, cached per request."""
    cached = getattr(request.state, "auth_session", False)
    if cached is not False:
        return cached  # type: ignore[no-any-return]
    result: tuple[User, str] | None = None
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        conn = db.connect(request.app.state.settings.db_path)
        try:
            row = conn.execute(
                "SELECT u.id, u.username, u.is_admin, s.csrf_token FROM sessions s"
                " JOIN users u ON u.id = s.user_id"
                " WHERE s.token_hash = ? AND s.expires_at > ? AND u.disabled = 0",
                (_sha256(token), iso(utcnow())),
            ).fetchone()
        finally:
            conn.close()
        if row is not None:
            result = (
                User(id=row["id"], username=row["username"], is_admin=bool(row["is_admin"])),
                row["csrf_token"],
            )
    request.state.auth_session = result
    return result


def current_user(request: Request) -> User | None:
    session = _load_session(request)
    return session[0] if session else None


def require_user(request: Request) -> User:
    user = current_user(request)
    if user is None:
        raise LoginRequired
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin only")
    return user


# --------------------------------------------------------------------------- CSRF


def csrf_token(request: Request) -> str:
    session = _load_session(request)
    if session is not None:
        return session[1]
    cookie = request.cookies.get(ANON_CSRF_COOKIE)
    if cookie and len(cookie) >= 20:
        return cookie
    fresh = getattr(request.state, "anon_csrf_new", None)
    if fresh is None:
        fresh = secrets.token_urlsafe(32)
        request.state.anon_csrf_new = fresh
    return fresh  # type: ignore[no-any-return]


async def csrf_protect(request: Request) -> None:
    submitted = request.headers.get("x-csrf-token") or request.headers.get("hx-csrf")
    if not submitted:
        try:
            form = await request.form()
        except (ValueError, RuntimeError):
            form = None
        value = form.get("csrf_token") if form is not None else None
        submitted = value if isinstance(value, str) else None
    cookie_ok = _load_session(request) is not None or bool(request.cookies.get(ANON_CSRF_COOKIE))
    if not submitted or not cookie_ok or not hmac.compare_digest(submitted, csrf_token(request)):
        raise HTTPException(status_code=403, detail="Invalid or missing CSRF token")


def set_anon_csrf_cookie(response: Response, request: Request) -> None:
    """Persist a freshly generated anonymous CSRF token (set by ``render``)."""
    fresh = getattr(request.state, "anon_csrf_new", None)
    if fresh:
        response.set_cookie(
            ANON_CSRF_COOKIE,
            fresh,
            httponly=True,
            samesite="lax",
            secure=_secure_cookies(request.app.state.settings),
            path="/",
        )


# --------------------------------------------------------------------------- rate limit


def client_ip(request: Request) -> str:
    settings: Settings = request.app.state.settings
    if settings.trust_proxy:
        forwarded = request.headers.get("cf-connecting-ip")
        if forwarded:
            return forwarded.strip()[:64]
    return request.client.host if request.client else "unknown"


def _failure_count(conn: sqlite3.Connection, column: str, value: str) -> int:
    cutoff = iso(utcnow() - RATE_LIMIT_WINDOW)
    return conn.execute(
        f"SELECT COUNT(*) FROM login_attempts WHERE {column} = ? AND success = 0 AND ts >= ?",
        (value, cutoff),
    ).fetchone()[0]


def login_blocked(conn: sqlite3.Connection, username: str, ip: str) -> bool:
    """True when 5+ failures in the last 15 minutes exist for the username or the IP."""
    for column, value in (("username", username.lower()), ("ip", ip)):
        if _failure_count(conn, column, value) >= RATE_LIMIT_FAILURES:
            return True
    return False


def _prune_attempts(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM login_attempts WHERE ts < ?", (iso(utcnow() - timedelta(days=2)),))


def record_login_attempt(
    conn: sqlite3.Connection, username: str, ip: str, *, success: bool
) -> None:
    conn.execute(
        "INSERT INTO login_attempts (username, ip, success, ts) VALUES (?, ?, ?, ?)",
        (username.lower()[:64], ip, 1 if success else 0, iso(utcnow())),
    )
    _prune_attempts(conn)


@dataclass
class PendingAttempt:
    """Login attempt recorded before password verification (rate-limit race fix)."""

    conn: sqlite3.Connection
    row_id: int
    blocked: bool


def begin_login_attempt(conn: sqlite3.Connection, username: str, ip: str) -> PendingAttempt:
    """Atomically check the rate limit and insert a pending (success=0) attempt row.

    The check and the insert share one ``BEGIN IMMEDIATE`` transaction, so two
    concurrent requests cannot both slip through when the limit is one failure
    away. On success the caller finalizes the row; on failure it is left as-is.
    """
    with db.transaction(conn):
        blocked = login_blocked(conn, username, ip)
        if blocked:
            # No new row: a locked-out user retrying must not extend the lockout.
            return PendingAttempt(conn, 0, blocked=True)
        cur = conn.execute(
            "INSERT INTO login_attempts (username, ip, success, ts) VALUES (?, ?, 0, ?)",
            (username.lower()[:64], ip, iso(utcnow())),
        )
        assert cur.lastrowid is not None
        _prune_attempts(conn)
    return PendingAttempt(conn, cur.lastrowid, blocked)


def finalize_login_attempt(pending: PendingAttempt, *, success: bool) -> None:
    """Flip the pending row to success=1 after a successful password check."""
    if success and pending.row_id:
        with db.transaction(pending.conn):
            pending.conn.execute(
                "UPDATE login_attempts SET success = 1 WHERE id = ?", (pending.row_id,)
            )


# --------------------------------------------------------------------------- redirects


def safe_next(value: str | None, default: str = "/") -> str:
    """Return ``value`` only if it is a local absolute path; otherwise ``default``."""
    if not value or not _SAFE_NEXT_RE.fullmatch(value):
        return default
    if value.startswith("//") or "\\" in value or "%5c" in value.lower():
        return default
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return default
    return value


# --------------------------------------------------------------------------- invites


def create_invite(conn: sqlite3.Connection, created_by: int) -> str:
    """Create a single-use invite valid for 7 days; return the raw code (shown once)."""
    code = secrets.token_urlsafe(24)
    now = utcnow()
    conn.execute(
        "INSERT INTO invites (code_hash, created_by, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (_sha256(code), created_by, iso(now), iso(now + timedelta(days=INVITE_DAYS))),
    )
    return code


def invite_valid(conn: sqlite3.Connection, code: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM invites WHERE code_hash = ? AND used_by IS NULL AND expires_at > ?",
        (_sha256(code), iso(utcnow())),
    ).fetchone()
    return row is not None


class InviteError(Exception):
    """Invite unusable (unknown, used or expired) or registration data rejected."""


def register_with_invite(conn: sqlite3.Connection, code: str, username: str, password: str) -> int:
    """Create a member and mark the invite used, atomically. Raises InviteError."""
    err = validate_username(username) or validate_password(password)
    if err:
        raise InviteError(err)
    try:
        with db.transaction(conn):
            uid = create_user(conn, username, password)
            cur = conn.execute(
                "UPDATE invites SET used_by = ?, used_at = ?"
                " WHERE code_hash = ? AND used_by IS NULL AND expires_at > ?",
                (uid, iso(utcnow()), _sha256(code), iso(utcnow())),
            )
            if cur.rowcount != 1:
                raise InviteError("This invite is invalid, expired or already used.")
    except sqlite3.IntegrityError as exc:
        raise InviteError("That username is already taken.") from exc
    return uid


# --------------------------------------------------------------------------- password changes


def change_password(conn: sqlite3.Connection, user_id: int, new_password: str) -> str:
    """Set a new hash, drop ALL sessions of the user and return a fresh session token.

    The caller sets the returned token as the cookie (session rotation).
    """
    new_hash = hash_password(new_password)
    with db.transaction(conn):
        conn.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (new_hash, user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return create_session(conn, user_id)


# --------------------------------------------------------------------------- password resets


class PasswordResetError(Exception):
    """Password reset rejected (bad new password)."""


class InvalidResetToken(PasswordResetError):
    """Reset token unknown, used, expired, or its user is disabled."""


def create_password_reset(conn: sqlite3.Connection, user_id: int, created_by: int | None) -> str:
    """Create a single-use reset token valid for 24 h; return the raw token (shown once).

    Older unused tokens of the same user are invalidated (deleted).
    """
    token = secrets.token_urlsafe(32)
    now = utcnow()
    with db.transaction(conn):
        conn.execute("DELETE FROM password_resets WHERE expires_at <= ?", (iso(now),))
        conn.execute(
            "DELETE FROM password_resets WHERE user_id = ? AND used_at IS NULL", (user_id,)
        )
        conn.execute(
            "INSERT INTO password_resets (token_hash, user_id, created_by, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                _sha256(token),
                user_id,
                created_by,
                iso(now),
                iso(now + timedelta(hours=RESET_HOURS)),
            ),
        )
    return token


def reset_token_valid(conn: sqlite3.Connection, token: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM password_resets r JOIN users u ON u.id = r.user_id"
        " WHERE r.token_hash = ? AND r.used_at IS NULL AND r.expires_at > ? AND u.disabled = 0",
        (_sha256(token), iso(utcnow())),
    ).fetchone()
    return row is not None


def reset_password_with_token(conn: sqlite3.Connection, token: str, new_password: str) -> int:
    """Set a new password, burn the token and delete all sessions, atomically.

    Returns the user id. Raises ``InvalidResetToken`` or ``PasswordResetError``.
    """
    err = validate_password(new_password)
    if err:
        raise PasswordResetError(err)
    new_hash = hash_password(new_password)
    now = iso(utcnow())
    with db.transaction(conn):
        row = conn.execute(
            "SELECT r.user_id FROM password_resets r JOIN users u ON u.id = r.user_id"
            " WHERE r.token_hash = ? AND r.used_at IS NULL AND r.expires_at > ? AND u.disabled = 0",
            (_sha256(token), now),
        ).fetchone()
        if row is None:
            raise InvalidResetToken("This reset link is invalid or expired.")
        user_id = row["user_id"]
        cur = conn.execute(
            "UPDATE password_resets SET used_at = ? WHERE token_hash = ? AND used_at IS NULL",
            (now, _sha256(token)),
        )
        if cur.rowcount != 1:
            raise InvalidResetToken("This reset link is invalid or expired.")
        conn.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (new_hash, user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return int(user_id)
