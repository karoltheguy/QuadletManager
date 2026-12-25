"""Sessions, signed cookies and the role dependencies every router relies on."""

import asyncio
import logging
import os
import secrets
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from starlette.requests import HTTPConnection

import core.database as db_module
from core.config_loader import global_config
from core.crypto import write_key_file
from core.database import get_db_connection

logger = logging.getLogger("quadlet-manager.routes")


class AuthRedirect(Exception):
    """Raised by the auth dependencies to send an unauthenticated caller to a login page.

    Not an HTTPException: this is a redirect, not an error, and the app-level
    handler in main.py turns it into a RedirectResponse with no body.
    """

    status_code = 303

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location

# ── Session Configuration ─────────────────────────────────
# Secret key for signing session cookies
SESSION_SECRET = secrets.token_hex(32)

SESSION_DURATION_SETTING_KEY = "session_duration_seconds"
SESSION_DURATION_CHOICES = (3600, 86400, 604800, 2592000, 7776000, 31536000)  # 1h/1d/1wk/1mo/3mo/1yr
SESSION_DURATION_LABELS = (
    (3600, "1 hour"),
    (86400, "1 day"),
    (604800, "1 week"),
    (2592000, "1 month"),
    (7776000, "3 months"),
    (31536000, "1 year"),
)

# Mutable at runtime via PUT /api/settings/session-duration; seeded from config.yaml's
# session_timeout (or its 3600 default) until a value is persisted to the settings table.
_session_duration_seconds = global_config.session_timeout

LOGIN_PATH = "/login"
CHANGE_PASSWORD_PATH = "/change-password"

serializer = URLSafeTimedSerializer(SESSION_SECRET)


async def ensure_session_secret() -> None:
    """Ensure a stable session secret is available before any cookies are issued.

    If QUADLET_SESSION_SECRET is set, it is used directly and nothing is
    persisted. Otherwise a dev secret is loaded from (or persisted to) a
    `session.key` file (mode 0600) next to the database, so signed session
    cookies survive restarts. A legacy secret found in the `settings` table is
    migrated to that file and removed from the table. Call this once at
    startup after init_db().
    """
    global SESSION_SECRET, serializer

    env_secret = os.getenv("QUADLET_SESSION_SECRET")
    if env_secret:
        SESSION_SECRET = env_secret
        serializer = URLSafeTimedSerializer(SESSION_SECRET)
        return

    key_file = os.path.join(os.path.dirname(os.path.abspath(db_module.DATABASE_PATH)), "session.key")
    if os.path.exists(key_file):
        resolved = (await asyncio.to_thread(Path(key_file).read_text, encoding="utf-8")).strip()
        logger.warning(
            "QUADLET_SESSION_SECRET not set; loaded persisted dev session secret "
            "from %s. Set QUADLET_SESSION_SECRET to a stable value for production.",
            key_file,
        )
    else:
        async with get_db_connection() as db:
            async with db.execute(
                "SELECT value FROM settings WHERE key = 'session_secret'"
            ) as cursor:
                row = await cursor.fetchone()
            resolved = row[0] if row else secrets.token_hex(32)
            await asyncio.to_thread(write_key_file, key_file, resolved)
            if row:
                await db.execute("DELETE FROM settings WHERE key = 'session_secret'")
                await db.commit()
        logger.warning(
            "QUADLET_SESSION_SECRET not set; persisted a dev session secret to %s. "
            "This is NOT secure for production. Set QUADLET_SESSION_SECRET to a stable value.",
            key_file,
        )

    SESSION_SECRET = resolved
    serializer = URLSafeTimedSerializer(SESSION_SECRET)


COOKIE_NAME = "qm_session"


def _create_session_cookie(user_id: int, session_version: int) -> str:
    """Create a signed session cookie value.

    It only identifies the account. Role and admin rights are read from the
    users table on each request, so a cookie can never outlive them.
    """
    return serializer.dumps({"uid": user_id, "sv": session_version})


def _use_secure_cookie(request: Request) -> bool:
    """Whether the session cookie should carry the Secure flag.

    True whenever the request itself arrived over HTTPS, or when the operator
    has opted in via ``secure_cookies`` (needed behind a TLS-terminating proxy
    that does not forward X-Forwarded-Proto). It stays False on plain HTTP so
    the shipped HTTP-on-:8000 deployment can still hold a session.
    """
    return global_config.secure_cookies or request.url.scheme == "https"


def _set_session_cookie(response: Response, request: Request, user_id: int, session_version: int) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=_create_session_cookie(user_id, session_version),
        max_age=_session_duration_seconds,
        httponly=True,
        secure=_use_secure_cookie(request),
        samesite="lax",
    )


def _read_session_cookie(cookie_value: str) -> dict | None:
    """Read and validate a signed session cookie. Returns None if invalid."""
    try:
        return serializer.loads(cookie_value, max_age=_session_duration_seconds)
    except BadSignature:
        return None


async def _load_session_duration_from_db() -> None:
    """Hydrate the in-memory session duration from the persisted setting, if any."""
    global _session_duration_seconds
    async with get_db_connection() as db, db.execute(
        "SELECT value FROM settings WHERE key = ?", (SESSION_DURATION_SETTING_KEY,)
    ) as cursor:
        row = await cursor.fetchone()
    if row:
        _session_duration_seconds = int(row[0])


async def _persist_session_duration(seconds: int) -> None:
    """Persist the session duration to the settings table and update the in-memory value."""
    global _session_duration_seconds
    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (SESSION_DURATION_SETTING_KEY, str(seconds)),
        )
        await db.commit()
    _session_duration_seconds = seconds


async def _current_session(connection: HTTPConnection) -> dict | None:
    """Return the live session behind a request or WebSocket, or None.

    The single place a cookie is turned into rights. A cookie only counts while
    its user exists and still has the session_version it was issued under;
    matching on id rather than username keeps a deleted user's cookie dead even
    if the name is used again.
    """
    if global_config.dev_auto_login:
        return {"username": "admin", "role": "editor", "is_admin": True}

    cookie = connection.cookies.get(COOKIE_NAME)
    claims = _read_session_cookie(cookie) if cookie else None
    if not claims:
        return None

    async with get_db_connection() as db, db.execute(
        "SELECT username, role, is_admin, must_change_password FROM users "
        "WHERE id = ? AND session_version = ?",
        (claims.get("uid"), claims.get("sv")),
    ) as cursor:
        row = await cursor.fetchone()
    if not row:
        return None
    return {
        "username": row[0],
        "role": row[1],
        "is_admin": bool(row[2]),
        "must_change_password": bool(row[3]),
    }


async def _get_session(request: Request) -> dict:
    """Return the live session dict {"username": ..., "role": ...}.

    Raises AuthRedirect to /login if not authenticated.
    """
    session = await _current_session(request)
    if not session:
        raise AuthRedirect(LOGIN_PATH)

    if (
        session.get("must_change_password")
        and request.url.path != CHANGE_PASSWORD_PATH
        and request.url.path != "/logout"
    ):
        raise AuthRedirect(CHANGE_PASSWORD_PATH)

    return session


async def get_current_user_role(request: Request) -> str:
    """Return the current user's role.

    Raises AuthRedirect to /login if not authenticated.
    Set DEV_AUTO_LOGIN=1 or dev_auto_login: true in config.yaml
    to bypass auth entirely during development.
    """
    session = await _get_session(request)
    return session["role"]


async def get_optional_user_role(request: Request) -> str | None:
    """Same as get_current_user_role but returns None instead of redirecting."""
    session = await _current_session(request)
    return session["role"] if session else None


async def get_current_user_is_admin(request: Request) -> bool:
    """Return True if the current session user has admin privileges."""
    if global_config.dev_auto_login:
        return True
    session = await _get_session(request)
    return bool(session.get("is_admin", False))


async def get_current_username(request: Request) -> str:
    """Return the current user's name."""
    session = await _get_session(request)
    return session["username"]


async def get_current_user_id(username: str = Depends(get_current_username)) -> int:
    """Resolve the current session username to a numeric user id (404 if missing)."""
    async with get_db_connection() as db:
        row = await (await db.execute(
            "SELECT id FROM users WHERE username=?", (username,)
        )).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    return row[0]
