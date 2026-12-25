"""Login, logout and password change."""

import asyncio
import secrets
from typing import Annotated

from argon2 import PasswordHasher, exceptions
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from api.auth import (
    CHANGE_PASSWORD_PATH,
    COOKIE_NAME,
    LOGIN_PATH,
    AuthRedirect,
    _current_session,
    _get_session,
    _set_session_cookie,
    get_optional_user_role,
)
from api.responses import AUTH_REDIRECT_RESPONSES
from api.templating import templates
from core.config_loader import global_config
from core.database import get_db_connection
from core.login_throttle import LoginThrottle

router = APIRouter()


LOGIN_TEMPLATE = "login.html"


# ── Login / Logout ────────────────────────────────────────
@router.get(LOGIN_PATH, response_class=HTMLResponse)
async def login_page(request: Request):
    # If already logged in, redirect to dashboard
    role = await get_optional_user_role(request)
    if role:
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(request, LOGIN_TEMPLATE, {"error": None})


# Verified against when the username does not exist, so an unknown account
# costs the same Argon2 work as a wrong password and response time does not
# reveal which usernames exist (#508). Hashed once at import, never per request.
_DUMMY_PASSWORD_HASH = PasswordHasher().hash(secrets.token_urlsafe(16))


def _password_matches(stored_hash: str, password: str) -> bool:
    try:
        return PasswordHasher().verify(stored_hash, password)
    except (exceptions.VerifyMismatchError, exceptions.InvalidHashError):
        return False


login_throttle = LoginThrottle()
LOGIN_THROTTLED = "Too many failed login attempts. Try again later."


def _login_client(request) -> str:
    """The client address uvicorn resolved, honouring only trusted proxies."""
    return request.client.host if request.client else "unknown"


@router.post(
    LOGIN_PATH, response_class=HTMLResponse,
    responses={429: {"description": "Too many failed login attempts from this client"}},
)
async def login_submit(
    request: Request,
    username: Annotated[str, Form(...)],
    password: Annotated[str, Form(...)],
):
    client = _login_client(request)
    max_failures = global_config.login_max_failures
    window = global_config.login_failure_window
    throttled = max_failures > 0 and window > 0
    if throttled:
        # Counted before the password is checked, so parallel requests cannot
        # all slip under the limit (#597).
        decision = login_throttle.begin(client, username, max_failures, window)
        if decision.retry_after:
            return templates.TemplateResponse(request, LOGIN_TEMPLATE, {
                "error": LOGIN_THROTTLED
            }, status_code=429, headers={"Retry-After": str(decision.retry_after)})
        if decision.delay:
            await asyncio.sleep(decision.delay)

    async with get_db_connection() as db, db.execute(
        "SELECT id, password_hash, must_change_password, session_version FROM users WHERE username = ?",
        (username,)
    ) as cursor:
        row = await cursor.fetchone()

    matched = _password_matches(row[1] if row else _DUMMY_PASSWORD_HASH, password)
    if not row or not matched:
        return templates.TemplateResponse(request, LOGIN_TEMPLATE, {
            "error": "Invalid username or password"
        }, status_code=401)

    # Credentials valid – set session cookie and redirect to dashboard
    # (or to the forced password-change page, if flagged)
    if throttled:
        login_throttle.succeed(client, username)
    user_id, _, must_change_password, session_version = row
    redirect_url = CHANGE_PASSWORD_PATH if must_change_password else "/"
    response = RedirectResponse(url=redirect_url, status_code=303)
    _set_session_cookie(response, request, user_id, session_version)
    return response


@router.get("/logout")
async def logout(request: Request):
    """End every session of the current user, not only this browser's copy."""
    session = await _current_session(request)
    if session:
        async with get_db_connection() as db:
            await db.execute(
                "UPDATE users SET session_version = session_version + 1 WHERE username = ?",
                (session["username"],),
            )
            await db.commit()
    response = RedirectResponse(url=LOGIN_PATH, status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response


def _change_password_response(request: Request, session: dict, error: str | None = None) -> HTMLResponse:
    return templates.TemplateResponse(request, "change_password.html", {
        "error": error,
        "forced": bool(session.get("must_change_password")),
    }, status_code=400 if error else 200)


@router.get(CHANGE_PASSWORD_PATH, response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def change_password_page(
    request: Request, 
    session: Annotated[dict, Depends(_get_session)],
):
    return _change_password_response(request, session)


@router.post(CHANGE_PASSWORD_PATH, response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def change_password_submit(
    request: Request,
    new_password: Annotated[str, Form(...)],
    confirm_password: Annotated[str, Form(...)],
    session: Annotated[dict, Depends(_get_session)],
    current_password: Annotated[str, Form()] = "",
):
    if not new_password or new_password != confirm_password:
        return _change_password_response(request, session, "Passwords do not match")

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT id, password_hash, must_change_password FROM users WHERE username = ?",
            (session["username"],),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            raise AuthRedirect(LOGIN_PATH)

        # The forced first change follows straight after a login with it.
        user_id, stored_hash, forced = row
        if not forced and not _password_matches(stored_hash, current_password):
            return _change_password_response(request, session, "Current password is incorrect")

        await db.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 0, "
            "session_version = session_version + 1 WHERE id = ?",
            (PasswordHasher().hash(new_password), user_id),
        )
        async with db.execute(
            "SELECT session_version FROM users WHERE id = ?", (user_id,)
        ) as cursor:
            (session_version,) = await cursor.fetchone()
        await db.commit()

    # This browser stays signed in; every other session has just ended.
    response = RedirectResponse(url="/", status_code=303)
    _set_session_cookie(response, request, user_id, session_version)
    return response
