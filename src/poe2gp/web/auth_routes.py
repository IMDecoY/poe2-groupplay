"""Login, logout, invites, password change/reset and the admin users page."""

from __future__ import annotations

import logging
import sqlite3
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import auth, db
from poe2gp.auth import User, csrf_protect, require_admin, require_user
from poe2gp.web.deps import get_conn, render

logger = logging.getLogger(__name__)

router = APIRouter()

_INVALID_LOGIN = "Invalid username or password."
_INVALID_RESET = "This reset link is invalid or expired."
_DEFAULT_PUBLIC_URL = "http://localhost:8000"


def _public_base(request: Request) -> str:
    """Base URL for links shown to admins (invite/reset).

    ``POE2GP_PUBLIC_URL`` when set; with the built-in default (unset) fall back to the
    request's own base URL and warn, since behind a proxy that may be an internal address.
    """
    configured = request.app.state.settings.public_url.rstrip("/")
    if configured and configured != _DEFAULT_PUBLIC_URL:
        return configured
    logger.warning("POE2GP_PUBLIC_URL is not set; building links from the request base URL")
    return str(request.base_url).rstrip("/")


def _login_page(
    request: Request,
    *,
    next_url: str,
    error: str | None = None,
    notice: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "login.html",
        {"next": next_url, "error": error, "notice": notice},
        status_code=status_code,
    )


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "", reset: str = "") -> Response:
    target = auth.safe_next(next)
    if auth.current_user(request) is not None:
        return RedirectResponse(target, status_code=303)
    notice = "Password updated. You can now log in." if reset == "1" else None
    return _login_page(request, next_url=target if next else "", notice=notice)


@router.post("/login", dependencies=[Depends(csrf_protect)])
def login_submit(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form(""),
) -> Response:
    username = username.strip()[:64]
    ip = auth.client_ip(request)
    next_url = auth.safe_next(next)
    pending = auth.begin_login_attempt(conn, username, ip)
    if pending.blocked:
        logger.warning("Login rate limit hit (user=%r ip=%s)", username, ip)
        return _login_page(
            request,
            next_url=next_url if next else "",
            error="Too many failed attempts. Try again in 15 minutes.",
            status_code=429,
        )
    user = auth.authenticate(conn, username, password[: auth.MAX_PASSWORD_LEN])
    auth.finalize_login_attempt(pending, success=user is not None)
    if user is None:
        return _login_page(
            request,
            next_url=next_url if next else "",
            error=_INVALID_LOGIN,
            status_code=401,
        )
    old = request.cookies.get(auth.SESSION_COOKIE)
    if old:
        auth.delete_session(conn, old)
    token = auth.create_session(conn, user["id"])
    response = RedirectResponse(next_url, status_code=303)
    auth.set_session_cookie(response, request, token)
    logger.info("User %r logged in", user["username"])
    return response


@router.post("/logout", dependencies=[Depends(csrf_protect)])
def logout(request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    token = request.cookies.get(auth.SESSION_COOKIE)
    if token:
        auth.delete_session(conn, token)
    response = RedirectResponse("/login", status_code=303)
    auth.clear_session_cookie(response)
    return response


# --------------------------------------------------------------------------- invites


def _invite_page(
    request: Request,
    code: str,
    *,
    valid: bool,
    error: str | None = None,
    username: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "invite.html",
        {"code": code, "valid": valid, "error": error, "username": username},
        status_code=status_code,
    )


@router.get("/invite/{code}", response_class=HTMLResponse)
def invite_form(request: Request, code: str, conn: sqlite3.Connection = Depends(get_conn)):
    if not auth.invite_valid(conn, code):
        return _invite_page(
            request,
            code,
            valid=False,
            error="This invite is invalid, expired or already used.",
            status_code=400,
        )
    return _invite_page(request, code, valid=True)


@router.post("/invite/{code}", dependencies=[Depends(csrf_protect)])
def invite_submit(
    request: Request,
    code: str,
    conn: sqlite3.Connection = Depends(get_conn),
    username: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
) -> Response:
    username = username.strip()
    if password != confirm:
        return _invite_page(
            request,
            code,
            valid=True,
            error="Passwords do not match.",
            username=username,
            status_code=400,
        )
    try:
        user_id = auth.register_with_invite(conn, code, username, password)
    except auth.InviteError as exc:
        still_valid = auth.invite_valid(conn, code)
        return _invite_page(
            request,
            code,
            valid=still_valid,
            error=str(exc),
            username=username,
            status_code=400,
        )
    token = auth.create_session(conn, user_id)
    logger.info("Registered user %r via invite", username)
    response = RedirectResponse("/", status_code=303)
    auth.set_session_cookie(response, request, token)
    return response


# --------------------------------------------------------------------------- account


def _account_page(
    request: Request,
    user: User,
    *,
    error: str | None = None,
    notice: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "account.html",
        {"account_user": user, "error": error, "notice": notice},
        status_code=status_code,
    )


@router.get("/account", response_class=HTMLResponse)
def account_form(request: Request, user: User = Depends(require_user), updated: str = ""):
    notice = "Password changed. Your other sessions were signed out." if updated == "1" else None
    return _account_page(request, user, notice=notice)


@router.post("/account/password", dependencies=[Depends(csrf_protect)])
def account_change_password(
    request: Request,
    user: User = Depends(require_user),
    conn: sqlite3.Connection = Depends(get_conn),
    current: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
) -> Response:
    ip = auth.client_ip(request)
    pending = auth.begin_login_attempt(conn, user.username, ip)
    if pending.blocked:
        logger.warning("Password change rate limit hit (user=%r ip=%s)", user.username, ip)
        return _account_page(
            request,
            user,
            error="Too many failed attempts. Try again in 15 minutes.",
            status_code=429,
        )
    current = current[: auth.MAX_PASSWORD_LEN]
    row = conn.execute("SELECT pw_hash FROM users WHERE id = ?", (user.id,)).fetchone()
    ok = row is not None and auth.verify_password(current, row["pw_hash"])
    auth.finalize_login_attempt(pending, success=ok)
    if not ok:
        return _account_page(request, user, error="Current password is incorrect.", status_code=401)
    error = None
    if password != confirm:
        error = "New passwords do not match."
    elif password == current:
        error = "The new password must differ from the current one."
    else:
        error = auth.validate_password(password)
    if error:
        return _account_page(request, user, error=error, status_code=400)
    token = auth.change_password(conn, user.id, password)  # drops all sessions, rotates
    response = RedirectResponse("/account?updated=1", status_code=303)
    auth.set_session_cookie(response, request, token)
    logger.info("User %r changed their password", user.username)
    return response


# --------------------------------------------------------------------------- password reset


def _reset_page(
    request: Request,
    token: str,
    *,
    valid: bool,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    response = render(
        request,
        "reset.html",
        {"token": token, "valid": valid, "error": error},
        status_code=status_code,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _reset_gate(
    request: Request, conn: sqlite3.Connection, token: str
) -> tuple[bool, HTMLResponse | None]:
    """Rate-limit by IP and check the token; returns (valid, early-response-or-None).

    A bad token leaves a failed attempt row (key ``reset:<ip>``, separate from login).
    """
    ip = auth.client_ip(request)
    # Separate keys from the login limiter: both columns carry the "reset:" prefix.
    pending = auth.begin_login_attempt(conn, f"reset:{ip}", f"reset:{ip}")
    if pending.blocked:
        logger.warning("Password reset rate limit hit (ip=%s)", ip)
        return False, _reset_page(
            request,
            token,
            valid=False,
            error="Too many failed attempts. Try again in 15 minutes.",
            status_code=429,
        )
    valid = auth.reset_token_valid(conn, token)
    auth.finalize_login_attempt(pending, success=valid)
    if not valid:
        return False, _reset_page(
            request, token, valid=False, error=_INVALID_RESET, status_code=400
        )
    return True, None


@router.get("/reset/{token}", response_class=HTMLResponse)
def reset_form(request: Request, token: str, conn: sqlite3.Connection = Depends(get_conn)):
    valid, early = _reset_gate(request, conn, token)
    if early is not None:
        return early
    return _reset_page(request, token, valid=valid)


@router.post("/reset/{token}", dependencies=[Depends(csrf_protect)])
def reset_submit(
    request: Request,
    token: str,
    conn: sqlite3.Connection = Depends(get_conn),
    password: str = Form(""),
    confirm: str = Form(""),
) -> Response:
    _valid, early = _reset_gate(request, conn, token)
    if early is not None:
        return early
    error = "Passwords do not match." if password != confirm else auth.validate_password(password)
    if error:
        return _reset_page(request, token, valid=True, error=error, status_code=400)
    try:
        user_id = auth.reset_password_with_token(conn, token, password)
    except auth.InvalidResetToken:
        return _reset_page(request, token, valid=False, error=_INVALID_RESET, status_code=400)
    except auth.PasswordResetError as exc:
        return _reset_page(request, token, valid=True, error=str(exc), status_code=400)
    logger.info("Password reset completed for user id %s", user_id)
    return RedirectResponse("/login?reset=1", status_code=303)


# --------------------------------------------------------------------------- admin users


def _users_page(
    request: Request,
    conn: sqlite3.Connection,
    admin: User,
    *,
    invite_url: str | None = None,
    reset_url: str | None = None,
    reset_username: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    users = conn.execute(
        "SELECT id, username, is_admin, disabled, created_at FROM users ORDER BY username"
    ).fetchall()
    return render(
        request,
        "admin_users.html",
        {
            "users": users,
            "invite_url": invite_url,
            "reset_url": reset_url,
            "reset_username": reset_username,
            "error": error,
            "me": admin,
        },
        status_code=status_code,
    )


@router.get("/admin/users", response_class=HTMLResponse)
def admin_users(
    request: Request,
    admin: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
):
    return _users_page(request, conn, admin)


@router.post("/admin/users/invite", dependencies=[Depends(csrf_protect)])
def admin_create_invite(
    request: Request,
    admin: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
):
    code = auth.create_invite(conn, admin.id)
    base = _public_base(request)
    logger.info("Admin %r created an invite", admin.username)
    return _users_page(request, conn, admin, invite_url=f"{base}/invite/{quote(code, safe='')}")


def _target_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="User not found")
    return row


@router.post("/admin/users/{user_id}/reset", dependencies=[Depends(csrf_protect)])
def admin_reset_user(
    request: Request,
    user_id: int,
    admin: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
):
    target = _target_user(conn, user_id)
    if target["disabled"]:
        return _users_page(
            request,
            conn,
            admin,
            error="Enable the account before resetting its password.",
            status_code=400,
        )
    token = auth.create_password_reset(conn, user_id, admin.id)
    base = _public_base(request)
    logger.info("Admin %r created a password reset for user %r", admin.username, target["username"])
    return _users_page(
        request,
        conn,
        admin,
        reset_url=f"{base}/reset/{quote(token, safe='')}",
        reset_username=target["username"],
    )


@router.post("/admin/users/{user_id}/disable", dependencies=[Depends(csrf_protect)])
def admin_disable_user(
    request: Request,
    user_id: int,
    admin: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
):
    target = _target_user(conn, user_id)
    if target["id"] == admin.id:
        return _users_page(
            request, conn, admin, error="You cannot disable your own account.", status_code=400
        )
    with db.transaction(conn):
        conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (user_id,))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))
    logger.info("Admin %r disabled user %r", admin.username, target["username"])
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/enable", dependencies=[Depends(csrf_protect)])
def admin_enable_user(
    user_id: int,
    admin: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
):
    target = _target_user(conn, user_id)
    conn.execute("UPDATE users SET disabled = 0 WHERE id = ?", (user_id,))
    logger.info("Admin %r enabled user %r", admin.username, target["username"])
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/admin", dependencies=[Depends(csrf_protect)])
def admin_toggle_admin(
    request: Request,
    user_id: int,
    admin: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
):
    target = _target_user(conn, user_id)
    if target["id"] == admin.id:
        return _users_page(
            request, conn, admin, error="You cannot change your own role.", status_code=400
        )
    conn.execute(
        "UPDATE users SET is_admin = ? WHERE id = ?", (0 if target["is_admin"] else 1, user_id)
    )
    logger.info("Admin %r toggled admin for user %r", admin.username, target["username"])
    return RedirectResponse("/admin/users", status_code=303)
