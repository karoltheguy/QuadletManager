from fastapi import APIRouter, Request, Depends, Form, File, HTTPException, UploadFile, WebSocket
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse, JSONResponse, Response
from typing import Annotated, Any, Optional
from fastapi.templating import Jinja2Templates
from starlette.requests import HTTPConnection
import asyncio
import hashlib
import html
import os
from pathlib import Path
from argon2 import PasswordHasher, exceptions
import json
import re
import secrets
import shlex
import time

import aiosqlite
import core.database as db_module
from core.database import get_db_connection
from core import snippets
from core.login_throttle import LoginThrottle
from core.crypto import write_key_file, encrypt_private_key
from core.host_keys import host_key_fingerprint, normalize_host_key
from api.sockets import stream_logs_over_websocket, exec_terminal_over_websocket
from services.ssh_manager import pool, SSHCommandError
from services.quadlet_parser import validate_quadlet_syntax, QuadletValidationError
from services.remote_fs import ensure_within_quadlet_dir, is_global_scope, quadlet_dir_for_scope, write_remote_file
from services.systemd_manager import VALID_SCOPES, fetch_unit_states, is_managed_unit, systemctl_action, reload_and_restart
from services.quadlet_validator import validate_remote
from services import auto_update
from services.image_update import container_image, pullable, pull_image
import services.sync_engine as sync_engine
from services.sync_engine import parse_mtime
from core.events_manager import publisher
from core.log_safety import log_safe
from services.container_events import record_container_event, get_container_activity
from services.quadlet_naming import base_name_of, unit_name_for, quadlet_type_of
import logging
from core.config_loader import global_config
from core.version import get_version

from itsdangerous import URLSafeTimedSerializer, BadSignature
import secrets

logger = logging.getLogger("quadlet-manager.routes")
router = APIRouter()
templates = Jinja2Templates(directory="templates")

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


class AuthRedirect(Exception):
    """Raised by the auth dependencies to send an unauthenticated caller to a login page.

    Not an HTTPException: this is a redirect, not an error, and the app-level
    handler in main.py turns it into a RedirectResponse with no body.
    """

    status_code = 303

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


# Every route behind an auth dependency can answer this instead of running:
# _get_session raises AuthRedirect to /login when the session cookie is missing or
# unreadable, so the schema has to admit the redirect. The dicts below compose
# off this one rather than restating the 303, which keeps the wording single-
# sourced; tests/test_api_auth_sweep.py pins the code to the actual raise.
AUTH_REDIRECT_RESPONSES: dict[int | str, dict[str, Any]] = {
    303: {"description": "No valid session; redirect to /login"},
}

INVALID_SCOPE = "Invalid scope"

# Documented responses for the routes that confine a caller-supplied path to the
# scope's quadlet directory via ensure_within_quadlet_dir.
PATH_CONFINED_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_REDIRECT_RESPONSES,
    400: {"description": "Path is outside the quadlet directory for the given scope"},
}

# Same, for the ones that also require the editor role.
EDITOR_PATH_CONFINED_RESPONSES: dict[int | str, dict[str, Any]] = {
    **PATH_CONFINED_RESPONSES,
    403: {"description": "Viewer role cannot modify files"},
}


def _asset_version(filename: str) -> int:
    """Return the on-disk mtime (as an int) of a static asset, for cache-busting.

    Missing files (e.g. a build-generated vendor asset not present in this
    environment) degrade to an unversioned-but-stable ?v=0 rather than take
    the whole page down; the value corrects itself to a real mtime once the
    file exists.
    """
    try:
        return int(os.path.getmtime(os.path.join(STATIC_DIR, filename)))
    except OSError:
        return 0


STYLESHEETS = (
    "tokens.css",
    "base.css",
    "layout.css",
    "components.css",
    "monitor.css",
    "inspector.css",
    "overview.css",
    "editor.css",
    "terminal.css",
    "settings.css",
    "tree.css",
    "theme_customization.css",
)


def asset_url(filename: str) -> str:
    """Return a cache-busted URL for a static asset, e.g. /static/main.js?v=1712345678.

    Registered as a Jinja global so any template can version any static file
    without the route having to pass a per-asset context key.
    """
    return f"/static/{filename}?v={_asset_version(filename)}"


def module_import_map() -> dict:
    """Import map for the app's ES modules, keyed @qm/<stem>.

    Covers every module under static/modules/. quadlet_lint.js is not here:
    only the editor frame imports it, through its own map (#602).

    Module-to-module imports bypass the asset_url busting that template script
    tags get, so without this a changed module could be served stale behind an
    unchanged main.js.

    Returns a mapping rather than a JSON string so the template can render it
    with Jinja's `tojson`, which escapes `<` and `&` and needs no `|safe`.
    """
    modules_dir = os.path.join(STATIC_DIR, "modules")
    imports = {}
    if os.path.isdir(modules_dir):
        for entry in sorted(os.listdir(modules_dir)):
            if entry.endswith(".js"):
                stem = entry[:-3]
                imports[f"@qm/{stem}"] = f"/static/modules/{entry}?v={_asset_version(os.path.join('modules', entry))}"
    return {"imports": imports}


templates.env.globals["asset_url"] = asset_url
templates.env.globals["module_import_map"] = module_import_map
templates.env.globals["stylesheets"] = STYLESHEETS


# Fire-and-forget tasks are parked here until they finish. The event loop only
# keeps a weak reference to a running task, so a bare create_task() whose result
# nobody stores can be garbage-collected mid-flight and silently never run.
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> asyncio.Task:
    """Start a fire-and-forget task and hold a strong reference until it ends."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _log_error_ref(prefix: str, exc: Exception) -> str:
    """Log exc with a short random correlation id and return the id so the
    same reference can be shown to the user without leaking exception detail."""
    ref = secrets.token_hex(3)
    logger.error(f"{prefix} (ref: {ref}): {exc}")
    return ref


def _toast(request: Request, color: str, message: str, status_output=None) -> HTMLResponse:
    """Render the shared toast partial. Callers may set HX-Trigger on the result."""
    return templates.TemplateResponse(request, "partials/toast.html", {
        "color": color,
        "message": message,
        "status_output": status_output,
    })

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

LOG_LEVEL_SETTING_KEY = "log_level"
LOG_LEVEL_CHOICES = ("DEBUG", "INFO", "WARNING")

LOGIN_PATH = "/login"
CHANGE_PASSWORD_PATH = "/change-password"
ADMIN_REQUIRED_DETAIL = "Admin access required."
LOGIN_TEMPLATE = "login.html"
PERMISSION_DENIED_HTML = "<p class='text-muted'>Permission denied.</p>"
SETTINGS_ADMIN_TEMPLATE = "partials/settings_admin.html"
SELECT_USERNAME_BY_ID_SQL = "SELECT username FROM users WHERE id = ?"

# Mutable at runtime via PUT /api/settings/log-level; seeded the same way main.py seeds
# its own startup logging.basicConfig level, until a value is persisted to the settings table.
_log_level = os.getenv("LOG_LEVEL", "INFO").upper()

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


async def _load_log_level_from_db() -> None:
    """Hydrate the in-memory log level from the persisted setting, if any."""
    global _log_level
    async with get_db_connection() as db, db.execute(
        "SELECT value FROM settings WHERE key = ?", (LOG_LEVEL_SETTING_KEY,)
    ) as cursor:
        row = await cursor.fetchone()
    if row:
        stored_value = row[0]
        if stored_value not in LOG_LEVEL_CHOICES:
            logger.warning(
                "Ignoring invalid stored log level %r", stored_value
            )
            return
        _log_level = stored_value
        logging.getLogger("quadlet-manager").setLevel(_log_level)


async def _persist_log_level(level: str) -> None:
    """Persist the log level to the settings table, update the in-memory value, and apply it live."""
    global _log_level
    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (LOG_LEVEL_SETTING_KEY, level),
        )
        await db.commit()
    _log_level = level
    logging.getLogger("quadlet-manager").setLevel(level)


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


async def load_active_theme(user_id: int) -> dict:
    """Return mode_pref + parsed light/dark override dicts for the user's active theme."""
    async with get_db_connection() as db:
        row = await (await db.execute(
            "SELECT mode_preference, light_overrides_json, dark_overrides_json "
            "FROM user_themes WHERE user_id=? AND is_active=1",
            (user_id,),
        )).fetchone()
    if not row:
        return {"mode_pref": "auto", "light": {}, "dark": {}}
    light = json.loads(row[1] or "{}")
    dark = json.loads(row[2] or "{}")
    for overrides in (light, dark):
        brand_primary = overrides.get("brand_primary")
        if brand_primary and _HEX_COLOR_RE.match(brand_primary):
            overrides["brand_on_primary"] = _on_primary_for(brand_primary)
    return {
        "mode_pref": row[0],
        "light": light,
        "dark": dark,
    }


async def _ensure_default_theme(user_id: int) -> None:
    """Lazily insert a single Default theme row for a user who has none yet."""
    async with get_db_connection() as db:
        existing = await (await db.execute(
            "SELECT id FROM user_themes WHERE user_id=?", (user_id,)
        )).fetchone()
        if existing:
            return
        now = int(time.time())
        await db.execute(
            """INSERT INTO user_themes
               (user_id, theme_name, mode_preference,
                light_overrides_json, dark_overrides_json,
                is_active, created_at, updated_at)
               VALUES (?, 'Default', 'auto', '{}', '{}', 1, ?, ?)""",
            (user_id, now, now),
        )
        await db.commit()


# ── Login / Logout ────────────────────────────────────────
@router.get(LOGIN_PATH, response_class=HTMLResponse)
async def login_page(request: Request):
    # If already logged in, redirect to dashboard
    role = await get_optional_user_role(request)
    if role:
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(request, LOGIN_TEMPLATE, {"error": None})


@router.get("/embed/editor", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def embed_editor(request: Request, role: str = Depends(get_current_user_role)):
    """Monaco on its own, for a same-origin iframe under the /embed/ policy (#600)."""
    return templates.TemplateResponse(request, "embed_editor.html", {})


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


@router.get("/embed/terminal", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def embed_terminal(request: Request, role: str = Depends(get_current_user_role)):
    """xterm on its own, for a same-origin iframe under the /embed/ policy (#486).

    The connection details arrive by postMessage, so nothing here reads the URL.
    """
    return templates.TemplateResponse(request, "embed_terminal.html", {})


def _login_client(request) -> str:
    """The client address uvicorn resolved, honouring only trusted proxies."""
    return request.client.host if request.client else "unknown"


@router.post(
    LOGIN_PATH, response_class=HTMLResponse,
    responses={429: {"description": "Too many failed login attempts from this client"}},
)
async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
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


# ── Dashboard ─────────────────────────────────────────────
@router.get("/", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def dashboard_view(
    request: Request,
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
    username: str = Depends(get_current_username),
    user_id: int = Depends(get_current_user_id),
):
    await _ensure_default_theme(user_id)
    active_theme = await load_active_theme(user_id)
    return templates.TemplateResponse(request, "dashboard.html", {
        "user_role": role,
        "is_admin": is_admin,
        "username": username,
        "active_theme_mode_pref": active_theme["mode_pref"],
        "active_theme_light": active_theme["light"],
        "active_theme_dark": active_theme["dark"],
        "app_version": get_version(),
    })

@router.get("/api/servers", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_servers(request: Request, role: str = Depends(get_current_user_role)):
    async with get_db_connection() as db, db.execute("SELECT id, name FROM servers ORDER BY position") as cursor:
        servers = await cursor.fetchall()

    return templates.TemplateResponse(request, "partials/servers_list.html", {
        "servers": servers,
        "user_role": role,
    })


@router.get("/api/servers/options", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_servers_options(request: Request, role: str = Depends(get_current_user_role)):
    """Return <option> elements for the Monitor pane's server dropdown.

    The dropdown is server inventory, so it is fed from the database and
    refreshed only when the inventory changes. It used to be rebuilt from the
    stats cache on every SSE frame, which destroyed the options underneath an
    open native dropdown and swallowed the user's click (issue #365).
    """
    async with get_db_connection() as db, db.execute("SELECT id, name FROM servers ORDER BY position") as cursor:
        servers = await cursor.fetchall()

    options = '<option value="">Select a server...</option>'
    for server_id, name in servers:
        options += f'<option value="{server_id}">{html.escape(name)}</option>'
    return HTMLResponse(options)

@router.get("/api/overview", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_overview(request: Request, role: str = Depends(get_current_user_role)):
    """Return the fleet-level overview partial for HTMX polling."""
    async with get_db_connection() as db, db.execute("SELECT id, name FROM servers") as cursor:
        server_rows = await cursor.fetchall()

        servers = []
        for server_id, server_name in server_rows:
            async with db.execute(
                """
                SELECT h.container_name, MAX(h.is_running), MAX(h.health_status)
                FROM container_health_history h
                INNER JOIN (
                    SELECT container_name, MAX(recorded_at) AS max_ts
                    FROM container_health_history
                    WHERE server_id = ?
                    GROUP BY container_name
                ) latest ON h.container_name = latest.container_name
                        AND h.recorded_at = latest.max_ts
                        AND h.server_id = ?
                GROUP BY h.container_name
                """,
                (server_id, server_id),
            ) as cursor:
                container_rows = await cursor.fetchall()

            seen_names: set[str] = set()
            containers = []
            for name, is_running, health_status in container_rows:
                if name not in seen_names:
                    seen_names.add(name)
                    containers.append({
                        "name": name,
                        "status": "running" if is_running else "stopped",
                        "health": health_status or "",
                    })
            running = sum(1 for c in containers if c["status"] == "running")
            stopped = sum(1 for c in containers if c["status"] == "stopped")
            servers.append({
                "name": server_name,
                "containers": containers,
                "running": running,
                "stopped": stopped,
            })

    total_servers = len(servers)
    total_running = sum(s["running"] for s in servers)
    total_stopped = sum(s["stopped"] for s in servers)
    total_unreported = sum(1 for s in servers if not s["containers"])

    return templates.TemplateResponse(request, "partials/overview.html", {
        "servers": servers,
        "total_servers": total_servers,
        "total_running": total_running,
        "total_stopped": total_stopped,
        "total_unreported": total_unreported,
    })


@router.get("/api/quadlets/{server_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def fetch_quadlet_tree(request: Request, server_id: int, role: str = Depends(get_current_user_role)):
    try:
        async with get_db_connection() as db, db.execute(
            "SELECT last_reconciled_at FROM servers WHERE id = ?", (server_id,)
        ) as cursor:
            server_row = await cursor.fetchone()

            last_reconciled_at = server_row[0] if server_row else None

            async with db.execute(
                "SELECT file_path, scope FROM quadlets WHERE server_id = ? ORDER BY scope, file_path", (server_id,)
            ) as cursor:
                quadlet_rows = await cursor.fetchall()

        data = {"global": [], "user": []}
        for file_path, scope in quadlet_rows:
            if scope in data:
                data[scope].append({
                    "path": file_path,
                    "name": os.path.basename(file_path),
                    "scope": scope,
                })

        # Rows without a reconcile timestamp still count as scanned: the create
        # path records a row the moment a file is written, and reporting "not
        # yet scanned" while listing that file would contradict itself.
        scanned = last_reconciled_at is not None or bool(quadlet_rows)

        return templates.TemplateResponse(request, "partials/quadlet_tree.html", {
            "server_id": server_id,
            "data": data,
            "scanned": scanned,
            "user_role": role,
        })
    except Exception:
        logger.exception("Error fetching quadlets")
        return HTMLResponse("<div class='text-red-500 text-xs'>Error loading files</div>")

@router.get("/api/file/{server_id}", response_class=HTMLResponse, responses=PATH_CONFINED_RESPONSES)
async def fetch_file(request: Request, server_id: int, path: str, scope: str, name: str, role: str = Depends(get_current_user_role)):
    try:
        ensure_within_quadlet_dir(path, scope)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Path is outside the quadlet directory for scope {scope!r}")

    use_sudo = is_global_scope(scope)
    cmd = f"cat {shlex.quote(path)}"
    try:
        content = await pool.execute_command(server_id, cmd, use_sudo=use_sudo)
        base_name = base_name_of(name)
        unit_name = unit_name_for(name)
        quadlet_type = quadlet_type_of(name)
        pod_name = base_name if quadlet_type == 'pod' else None
        image = container_image(content) if quadlet_type == 'container' else None

        status_url = f"/api/systemctl/status/{server_id}?unit={unit_name}&scope={scope}"
        
        return templates.TemplateResponse(request, "partials/editor_pane.html", {
            "server_id": server_id,
            "name": name,
            "path": path,
            "scope": scope,
            "unit_name": unit_name,
            "content": content,
            "status_url": status_url,
            "user_role": role,
            "quadlet_type": quadlet_type,
            "pod_name": pod_name,
            "image": image,
            "image_pullable": pullable(image),
        })
    except Exception:
        logger.exception("Error fetching file")
        return HTMLResponse("<div class='text-red-500 p-4'>Failed to load file content</div>")

async def _record_quadlet_row(server_id, file_path, scope, content, use_sudo) -> None:
    """Keep the sync poller from flagging the app's own write as an external modification."""
    stat_cmd = f"stat -c %Y {shlex.quote(file_path)}"
    mtime_str = await pool.execute_command(server_id, stat_cmd, use_sudo=use_sudo)
    new_mtime = parse_mtime(mtime_str)
    content_hash = hashlib.sha256(content.encode()).hexdigest()

    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO quadlets (server_id, file_path, scope, last_known_mtime, last_content_hash) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(server_id, file_path) DO UPDATE SET "
            "last_known_mtime = excluded.last_known_mtime, "
            "last_content_hash = excluded.last_content_hash",
            (server_id, file_path, scope, new_mtime, content_hash)
        )
        await db.commit()


@router.post("/api/save", response_class=HTMLResponse, responses=EDITOR_PATH_CONFINED_RESPONSES)
async def save_file(
    request: Request,
    server_id: int = Form(...),
    file_path: str = Form(...),
    scope: str = Form(...),
    unit_name: str = Form(...),
    content: str = Form(...),
    role: str = Depends(get_current_user_role)
):
    if role != "editor":
        raise HTTPException(status_code=403, detail="Viewer role cannot save files.")

    try:
        ensure_within_quadlet_dir(file_path, scope)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Path is outside the quadlet directory for scope {scope!r}")

    quadlet_type = quadlet_type_of(file_path)
    if quadlet_type in ('container', 'volume', 'network', 'pod', 'kube'):
        try:
            validate_quadlet_syntax(content, quadlet_type)
        except QuadletValidationError as ve:
            return _toast(request, "red", f"Validation error: {ve}")

    use_sudo = is_global_scope(scope)
    try:
        await write_remote_file(server_id, file_path, content, use_sudo=use_sudo)

        try:
            await _record_quadlet_row(server_id, file_path, scope, content, use_sudo)
        except Exception as ca_err:
            # Non-fatal: the save succeeded, collision avoidance is best-effort
            logger.warning(f"Collision avoidance update failed (save was OK): {ca_err}")

        # Restart in the background, *after* responding. A save can target the unit
        # that is currently running QuadletManager itself; awaiting the restart here
        # would kill this request (and the process serving it) before the response
        # - including the HX-Trigger the client relies on to clear the dirty indicator -
        # ever reaches the browser.
        async def _restart_in_background():
            try:
                await reload_and_restart(server_id, unit_name, scope)
            except Exception:
                logger.exception(f"Background restart of {unit_name} failed")

        _spawn_background(_restart_in_background())

        response = _toast(request, "green", f"Saved! Restarting {unit_name}...")
        response.headers["HX-Trigger"] = "quadlet-saved"
        return response
    except Exception as e:
        ref = _log_error_ref("Save failed", e)
        return _toast(request, "red", f"Failed to save (ref: {ref})")

@router.post("/api/validate/{server_id}", responses=AUTH_REDIRECT_RESPONSES)
async def validate_quadlet(
    server_id: int,
    file_path: str = Form(...),
    scope: str = Form(...),
    content: str = Form(...),
    role: str = Depends(get_current_user_role)
):
    if role != "editor":
        raise HTTPException(status_code=403, detail="Viewer role cannot validate files.")
    file_name = file_path.split("/")[-1]
    try:
        result = await validate_remote(server_id, content, file_name, scope)
        return JSONResponse(result)
    except SSHCommandError as e:  # SSHTimeoutError is a subclass
        ref = _log_error_ref("Validation failed", e)
        return JSONResponse({"error": f"Validation failed (ref: {ref})"}, status_code=502)


SNIPPET_WRITE_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_REDIRECT_RESPONSES,
    400: {"description": "Unknown quadlet section"},
    403: {"description": "Viewer role cannot change snippets"},
    404: {"description": "Snippet not found"},
    409: {"description": "A snippet with that name already exists"},
}


def _require_snippet_editor(role: str):
    if role != "editor":
        raise HTTPException(status_code=403, detail="Viewer role cannot change snippets.")


async def _snippet_write(write):
    """Run a snippet write, turning a SnippetError into its HTTP status."""
    try:
        return await write
    except snippets.SnippetError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from None


@router.get("/api/snippets", responses=AUTH_REDIRECT_RESPONSES)
async def api_list_snippets(role: str = Depends(get_current_user_role)):
    return JSONResponse(await snippets.list_snippets())


@router.post("/api/snippets", status_code=201, responses=SNIPPET_WRITE_RESPONSES)
async def api_create_snippet(
    name: str = Form(...),
    section: str = Form(...),
    content: str = Form(""),
    role: str = Depends(get_current_user_role),
):
    _require_snippet_editor(role)
    snippet_id = await _snippet_write(snippets.create_snippet(name, section, content))
    return JSONResponse({"id": snippet_id}, status_code=201)


@router.put("/api/snippets/{snippet_id}", responses=SNIPPET_WRITE_RESPONSES)
async def api_update_snippet(
    snippet_id: int,
    name: str = Form(...),
    section: str = Form(...),
    content: str = Form(""),
    role: str = Depends(get_current_user_role),
):
    _require_snippet_editor(role)
    await _snippet_write(snippets.update_snippet(snippet_id, name, section, content))
    return JSONResponse({"id": snippet_id})


@router.delete("/api/snippets/{snippet_id}", responses=SNIPPET_WRITE_RESPONSES)
async def api_delete_snippet(snippet_id: int, role: str = Depends(get_current_user_role)):
    _require_snippet_editor(role)
    await _snippet_write(snippets.delete_snippet(snippet_id))
    return JSONResponse({"id": snippet_id})


async def _unit_access_refusal(server_id: int, unit: str, scope: str, role: str) -> HTMLResponse | None:
    """Refuse a bad scope, and a viewer naming a unit the app does not manage (#503).

    Status and journals are read as root, so without this a viewer could read
    any system unit. Editors are not restricted here.
    """
    if scope not in VALID_SCOPES:
        return HTMLResponse(INVALID_SCOPE, status_code=400)
    if role != "editor" and not await is_managed_unit(server_id, unit, scope):
        return HTMLResponse("Unit not found", status_code=404)
    return None


@router.get("/api/systemctl/status/{server_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_systemctl_status(server_id: int, unit: str, scope: str, role: str = Depends(get_current_user_role)):
    refusal = await _unit_access_refusal(server_id, unit, scope, role)
    if refusal is not None:
        return refusal
    try:
        output = await systemctl_action(server_id, "status", unit, scope)
        return HTMLResponse(output)
    except SSHCommandError as e:
        if e.exit_status in (3, 4) and e.stderr:
            return HTMLResponse(e.stderr)
        ref = _log_error_ref("Error fetching systemctl status", e)
        return HTMLResponse(f"Failed to get status (ref: {ref})")
    except Exception as e:
        ref = _log_error_ref("Error fetching systemctl status", e)
        return HTMLResponse(f"Failed to get status (ref: {ref})")

@router.post("/api/systemctl/{server_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_systemctl_post(
    request: Request,
    server_id: int,
    action: str,
    unit: str,
    scope: str,
    role: str = Depends(get_current_user_role)
):
    if role != "editor" and action != "status":
        return HTMLResponse("Permission denied", status_code=403)
    refusal = await _unit_access_refusal(server_id, unit, scope, role)
    if refusal is not None:
        return refusal

    try:
        await systemctl_action(server_id, action, unit, scope)

        # Record event for start/stop/restart actions
        if action in ("start", "stop", "restart"):
            session = await _get_session(request)
            username = session["username"]
            stem = base_name_of(unit)
            await record_container_event(server_id, stem, action, triggered_by=username)
    except SSHCommandError as e:
        ref = _log_error_ref(f"Systemctl action '{action}' failed", e)
        message = html.escape(e.stderr) if e.stderr else f"Action failed (ref: {ref})"
        return HTMLResponse(message, status_code=502)
    except Exception as e:
        ref = _log_error_ref(f"Systemctl action '{action}' failed", e)
        return HTMLResponse(f"Action failed (ref: {ref})", status_code=500)

    try:
        output = await systemctl_action(server_id, "status", unit, scope)
        return HTMLResponse(output)
    except SSHCommandError as e:
        # systemctl status exits 3 for an inactive unit, so a failure here
        # doesn't mean the action above failed; #336 owns the root cause.
        ref = _log_error_ref(f"Error fetching systemctl status after '{action}'", e)
        return HTMLResponse(f"Action completed but status could not be read (ref: {ref})")

AUTO_UPDATE_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_REDIRECT_RESPONSES,
    400: {"description": "Unknown scope"},
    403: {"description": "Viewer role cannot run auto-update"},
    502: {"description": "podman auto-update failed without a result"},
}


def _auto_update_refusal(scope: str, role: str) -> HTMLResponse | None:
    if role != "editor":
        return HTMLResponse("Permission denied", status_code=403)
    if scope not in auto_update.SCOPES:
        return HTMLResponse(INVALID_SCOPE, status_code=400)
    return None


async def _auto_update_response(request: Request, server_id: int, scope: str, *, dry_run: bool):
    """Run auto-update and render the preview modal or the results (#519).

    A failure with no result comes back as plain text: the global
    htmx:responseError handler shows it as a toast, and no Confirm is offered.
    """
    try:
        rows, error = await auto_update.run(server_id, scope, dry_run=dry_run)
    except SSHCommandError as e:
        ref = _log_error_ref("podman auto-update failed", e)
        return HTMLResponse(html.escape(e.stderr) if e.stderr else f"Auto-update failed (ref: {ref})", status_code=502)
    except Exception as e:
        ref = _log_error_ref("podman auto-update failed", e)
        return HTMLResponse(f"Auto-update failed (ref: {ref})", status_code=502)
    return templates.TemplateResponse(request, "partials/auto_update.html", {
        "server_id": server_id,
        "scope": scope,
        "rows": rows,
        "pending": [row for row in rows if row["updated"] == "pending"],
        "error": error,
        "dry_run": dry_run,
    })


@router.get("/api/auto-update/{server_id}/preview", response_class=HTMLResponse, responses=AUTO_UPDATE_RESPONSES)
async def api_auto_update_preview(request: Request, server_id: int, scope: str, role: str = Depends(get_current_user_role)):
    """Dry run: list the units with a pending update and offer to run it."""
    refusal = _auto_update_refusal(scope, role)
    if refusal is not None:
        return refusal
    return await _auto_update_response(request, server_id, scope, dry_run=True)


@router.post("/api/auto-update/{server_id}", response_class=HTMLResponse, responses=AUTO_UPDATE_RESPONSES)
async def api_auto_update_run(request: Request, server_id: int, scope: str, role: str = Depends(get_current_user_role)):
    """Real run: podman pulls, restarts and rolls back the units itself."""
    refusal = _auto_update_refusal(scope, role)
    if refusal is not None:
        return refusal
    return await _auto_update_response(request, server_id, scope, dry_run=False)


def _update_image_refusal(path: str, scope: str, role: str) -> HTMLResponse | None:
    """Refuse an update before anything runs on the server (#518)."""
    if role != "editor":
        return HTMLResponse("Permission denied", status_code=403)
    if scope not in VALID_SCOPES:
        return HTMLResponse(INVALID_SCOPE, status_code=400)
    if quadlet_type_of(path.rsplit("/", 1)[-1]) != "container":
        return HTMLResponse("Only container quadlets can be updated", status_code=400)
    return None


@router.post("/api/update-image/{server_id}", response_class=HTMLResponse, responses=EDITOR_PATH_CONFINED_RESPONSES)
async def api_update_image(
    request: Request,
    server_id: int,
    path: str,
    scope: str,
    role: str = Depends(get_current_user_role)
):
    """Pull the latest image of a container quadlet, then restart its unit (#518).

    The image is read from the file on the server, never taken from the
    client. A failed pull leaves the unit running as it was.
    """
    refusal = _update_image_refusal(path, scope, role)
    if refusal is not None:
        return refusal
    try:
        path = ensure_within_quadlet_dir(path, scope)
    except ValueError:
        return HTMLResponse("Path is outside the quadlet directory", status_code=400)
    unit = unit_name_for(path.rsplit("/", 1)[-1])
    try:
        content = await pool.execute_command(server_id, f"cat {shlex.quote(path)}", use_sudo=is_global_scope(scope))
        image = container_image(content)
        if not pullable(image):
            return HTMLResponse("This container has no image to pull", status_code=400)
        await pull_image(server_id, image, scope)
        await systemctl_action(server_id, "restart", unit, scope)
        session = await _get_session(request)
        await record_container_event(
            server_id, base_name_of(unit), "restart",
            triggered_by=session["username"], details=f"Updated image {image}",
        )
    except SSHCommandError as e:
        ref = _log_error_ref("Image update failed", e)
        message = html.escape(e.stderr) if e.stderr else f"Update failed (ref: {ref})"
        return HTMLResponse(message, status_code=502)
    except Exception as e:
        ref = _log_error_ref("Image update failed", e)
        return HTMLResponse(f"Update failed (ref: {ref})", status_code=500)

    try:
        return HTMLResponse(await systemctl_action(server_id, "status", unit, scope))
    except SSHCommandError as e:
        ref = _log_error_ref("Error fetching systemctl status after image update", e)
        return HTMLResponse(f"Updated, but status could not be read (ref: {ref})")


@router.post("/api/pod-action/{server_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_pod_action(
    request: Request,
    server_id: int,
    action: str,
    pod_name: str,
    scope: str,
    role: str = Depends(get_current_user_role)
):
    if role != "editor":
        return HTMLResponse("Permission denied", status_code=403)

    if action not in ("start", "stop", "restart"):
        return HTMLResponse(f"Invalid pod action: {html.escape(action)}", status_code=400)

    unit_name = unit_name_for(f"{pod_name}.pod")

    try:
        output = await systemctl_action(server_id, action, unit_name, scope)

        # Every action the allowlist above admits mutates the pod, so all of
        # them are recorded. Unlike /api/systemctl, this route has no
        # read-only action to filter out here.
        session = await _get_session(request)
        username = session["username"]
        await record_container_event(server_id, pod_name, action, triggered_by=username)

        return HTMLResponse(output)
    except SSHCommandError as e:
        ref = _log_error_ref(f"Pod action '{action}' failed", e)
        message = html.escape(e.stderr) if e.stderr else f"Pod action failed (ref: {ref})"
        return HTMLResponse(message, status_code=502)
    except Exception as e:
        ref = _log_error_ref(f"Pod action '{action}' failed", e)
        return HTMLResponse(f"Pod action failed (ref: {ref})", status_code=500)

@router.get("/api/events", responses=AUTH_REDIRECT_RESPONSES)
async def sse_events(request: Request, role: str = Depends(get_current_user_role)):
    return StreamingResponse(publisher.event_generator(request), media_type="text/event-stream")

@router.get("/api/activity/{server_id}", responses=AUTH_REDIRECT_RESPONSES)
async def get_activity(server_id: int, container: str, limit: int = 10, role: str = Depends(get_current_user_role)):
    """Fetch container activity events."""
    try:
        limit = min(limit, 100)
        events = await get_container_activity(server_id, container, limit=limit)
        return {"events": events}
    except Exception:
        logger.exception("Failed to fetch activity")
        raise HTTPException(status_code=500, detail="Failed to fetch activity")

@router.get("/api/modal/new", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def new_file_modal(request: Request, server_id: int | None = None, role: str = Depends(get_current_user_role)):
    if role != "editor":
        return HTMLResponse("<div class='bg-red-600 p-2 rounded'>Permission denied</div>", status_code=403)

    async with get_db_connection() as db, db.execute("SELECT id, name FROM servers") as cursor:
        servers = await cursor.fetchall()

    return templates.TemplateResponse(request, "partials/modal_new.html", {
        "servers": servers,
        "preselected_server_id": server_id,
    })

# The types the tree scanner lists. A name starts alphanumeric like a systemd
# unit, and carries no quote, space or bracket: it ends up in data attributes
# and selectors in the browser (#509).
CREATABLE_QUADLET_TYPES = frozenset({"container", "volume", "network", "pod"})
_QUADLET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]*")


@router.post("/api/create", response_class=HTMLResponse, responses=EDITOR_PATH_CONFINED_RESPONSES)
async def create_new_quadlet(
    request: Request,
    server_id: int = Form(...),
    scope: str = Form(...),
    quadlet_type: str = Form(..., alias="type"),
    name: str = Form(...),
    role: str = Depends(get_current_user_role)
):
    if role != "editor":
        raise HTTPException(status_code=403, detail="Viewer role cannot create files.")
    if quadlet_type not in CREATABLE_QUADLET_TYPES:
        raise HTTPException(status_code=400, detail="Unknown quadlet type.")
    if not _QUADLET_NAME_RE.fullmatch(name):
        raise HTTPException(
            status_code=400,
            detail="Name must start with a letter or digit and use only letters, digits, '_', '.', '@' or '-'.",
        )

    async with get_db_connection() as db, db.execute("SELECT content FROM templates WHERE type = ? LIMIT 1", (quadlet_type,)) as cursor:
        row = await cursor.fetchone()
        content = row[0] if row else f"[{quadlet_type.capitalize()}]\n"
            
    file_name = f"{name}.{quadlet_type}"
    use_sudo = is_global_scope(scope)
    try:
        target_dir = await quadlet_dir_for_scope(server_id, scope)
        file_path = f"{target_dir}/{file_name}"
        try:
            ensure_within_quadlet_dir(file_path, scope)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Path is outside the quadlet directory for scope {scope!r}")
        await pool.execute_command(server_id, f"mkdir -p {shlex.quote(target_dir)}", use_sudo=use_sudo)
        await write_remote_file(server_id, file_path, content, use_sudo=use_sudo)

        try:
            await _record_quadlet_row(server_id, file_path, scope, content, use_sudo)
        except Exception as e:
            logger.warning(f"Quadlet row bookkeeping failed (create was OK): {e}")

        response = _toast(request, "green", f"Created {file_name}!")
        response.headers["HX-Trigger"] = "reload-servers"
        return response
    except HTTPException:
        raise
    except Exception as e:
        ref = _log_error_ref("Failed to create quadlet", e)
        return _toast(request, "red", f"Creation Failed (ref: {ref})")

@router.get("/api/health/history/{server_id}", responses=AUTH_REDIRECT_RESPONSES)
async def api_health_history(server_id: int, minutes: int = 60, role: str = Depends(get_current_user_role)):
    """Return per-container health history for the last N minutes."""
    cutoff = int(time.time()) - minutes * 60
    async with get_db_connection() as db, db.execute(
        "SELECT container_name, is_running, cpu_pct, mem_pct, recorded_at "
        "FROM container_health_history "
        "WHERE server_id = ? AND recorded_at >= ? "
        "ORDER BY recorded_at ASC",
        (server_id, cutoff),
    ) as cursor:
        rows = await cursor.fetchall()

    containers: dict[str, dict] = {}
    for row in rows:
        name, is_running, cpu, mem, ts = row
        if name not in containers:
            containers[name] = {"container_name": name, "history": []}
        containers[name]["history"].append({
            "ts": ts,
            "is_running": is_running,
            "cpu": cpu,
            "mem": mem,
        })

    return JSONResponse(list(containers.values()))


@router.get("/api/poll-health", responses=AUTH_REDIRECT_RESPONSES)
async def api_poll_health(role: str = Depends(get_current_user_role)):
    """Return the poll health tracker's current snapshot."""
    return JSONResponse(sync_engine.health_tracker.snapshot())


@router.get("/api/settings/servers", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_list_servers(
    request: Request,
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    async with get_db_connection() as db, db.execute(
        "SELECT s.id, s.name, s.ip_address, s.ssh_user, k.key_name, s.scope_filter, s.host_key "
        "FROM servers s LEFT JOIN ssh_keys k ON s.ssh_key_id = k.id "
        "ORDER BY s.position"
    ) as cursor:
        servers = await cursor.fetchall()
    # Shown so an admin can check a trust-on-first-use pin with `ssh-keygen -lf` (#510).
    fingerprints = {
        row[0]: host_key_fingerprint(row[6])
        for row in servers if len(row) > 6 and row[6]
    }
    return templates.TemplateResponse(request, "partials/settings_servers.html", {
        "servers": servers,
        "host_key_fingerprints": fingerprints,
        "user_role": role,
        "is_admin": is_admin,
    })


VALID_SCOPE_FILTERS = {"user", "global", "both"}

def _supplied_host_key(text: str) -> str | None:
    """Parse an admin-supplied host key; blank means trust on first use (#510)."""
    try:
        return normalize_host_key(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/settings/servers", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_add_server(
    request: Request,
    name: str = Form(...),
    ip_address: str = Form(...),
    ssh_user: str = Form(...),
    ssh_key_id: int = Form(...),
    scope_filter: str = Form("both"),
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
    host_key: Annotated[str, Form()] = "",
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)
    if scope_filter not in VALID_SCOPE_FILTERS:
        raise HTTPException(status_code=422, detail="scope_filter must be 'user', 'global', or 'both'.")
    pinned_key = _supplied_host_key(host_key)

    async with get_db_connection() as db, db.execute("SELECT id FROM ssh_keys WHERE id = ?", (ssh_key_id,)) as cursor:
        key_row = await cursor.fetchone()
        if not key_row:
            raise HTTPException(status_code=400, detail="Selected SSH key does not exist.")
        async with db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM servers") as cur:
            next_pos = (await cur.fetchone())[0]
        await db.execute(
            "INSERT INTO servers (name, ip_address, ssh_user, ssh_key_id, scope_filter, position, host_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, ip_address, ssh_user, ssh_key_id, scope_filter, next_pos, pinned_key),
        )
        await db.commit()

    response = await settings_list_servers(request, role, is_admin=True)
    response.headers["HX-Trigger"] = "reload-servers"
    return response


@router.put("/api/settings/servers/{server_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_update_server(
    request: Request,
    server_id: int,
    name: str = Form(...),
    ip_address: str = Form(...),
    ssh_user: str = Form(...),
    scope_filter: str = Form("both"),
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)
    if scope_filter not in VALID_SCOPE_FILTERS:
        raise HTTPException(status_code=422, detail="scope_filter must be 'user', 'global', or 'both'.")

    async with get_db_connection() as db:
        await db.execute(
            "UPDATE servers SET name = ?, ip_address = ?, ssh_user = ?, scope_filter = ? WHERE id = ?",
            (name, ip_address, ssh_user, scope_filter, server_id),
        )
        await db.commit()

    response = await settings_list_servers(request, role, is_admin=True)
    response.headers["HX-Trigger"] = "reload-servers"
    return response


@router.delete("/api/settings/servers/{server_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_delete_server(
    request: Request,
    server_id: int,
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    # Close cached SSH connection if present
    pool.connections.pop(server_id, None)

    async with get_db_connection() as db, db.execute("SELECT ssh_key_id FROM servers WHERE id = ?", (server_id,)) as cursor:
        row = await cursor.fetchone()
        await db.execute("DELETE FROM servers WHERE id = ?", (server_id,))
        await db.commit()

        # Clean up the SSH key if no other server references it
        if row and row[0]:
            async with db.execute(
                "SELECT COUNT(*) FROM servers WHERE ssh_key_id = ?", (row[0],)
            ) as cursor:
                count_row = await cursor.fetchone()
            if count_row[0] == 0:
                await db.execute("DELETE FROM ssh_keys WHERE id = ?", (row[0],))
                await db.commit()

    response = await settings_list_servers(request, role, is_admin=True)
    response.headers["HX-Trigger"] = "reload-servers"
    return response


@router.post("/api/settings/servers/{server_id}/repin-host-key", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_repin_server_host_key(
    request: Request,
    server_id: int,
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
    host_key: Annotated[str, Form()] = "",
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)
    # Parsed first, so a typo leaves the live connection and the pin alone.
    pinned_key = _supplied_host_key(host_key)

    # Drop the cached SSH connection so the next connect performs a fresh
    # handshake against the supplied key, or whatever key the server presents.
    conn = pool.connections.pop(server_id, None)
    if conn:
        try:
            conn.close()
        except Exception as close_exc:
            logger.debug(f"Failed to close stale connection for server {server_id}: {close_exc}")

    async with get_db_connection() as db:
        if pinned_key:
            await db.execute("UPDATE servers SET host_key = ? WHERE id = ?", (pinned_key, server_id))
        else:
            await db.execute("UPDATE servers SET host_key = NULL WHERE id = ?", (server_id,))
        await db.commit()

    response = await settings_list_servers(request, role, is_admin=True)
    response.headers["HX-Trigger"] = "reload-servers"
    return response


@router.patch("/api/settings/servers/reorder", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_reorder_servers(
    request: Request,
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    body = await request.json()
    order = body.get("order", [])
    if not isinstance(order, list) or not all(isinstance(i, int) for i in order):
        raise HTTPException(status_code=422, detail="'order' must be a list of integer server IDs.")

    async with get_db_connection() as db, db.execute("SELECT id FROM servers") as cursor:
        existing_ids = {row[0] for row in await cursor.fetchall()}

    if set(order) != existing_ids or len(order) != len(existing_ids):
        raise HTTPException(status_code=422, detail="'order' must contain every server ID exactly once.")

    async with get_db_connection() as db:
        for position, server_id in enumerate(order):
            await db.execute("UPDATE servers SET position = ? WHERE id = ?", (position, server_id))
        await db.commit()

    response = await settings_list_servers(request, role, is_admin=True)
    response.headers["HX-Trigger"] = "reload-servers"
    return response


# ── Admin Settings ─────────────────────────────────────────
@router.get("/api/settings/session-duration", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_get_session_duration(
    request: Request,
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        return HTMLResponse(PERMISSION_DENIED_HTML, status_code=403)

    return templates.TemplateResponse(request, SETTINGS_ADMIN_TEMPLATE, {
        "current_seconds": _session_duration_seconds,
        "duration_choices": SESSION_DURATION_LABELS,
        "current_log_level": _log_level,
        "log_level_choices": LOG_LEVEL_CHOICES,
        "saved": False,
    })


@router.put("/api/settings/session-duration", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_update_session_duration(
    request: Request,
    session_duration_seconds: int = Form(...),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    if session_duration_seconds not in SESSION_DURATION_CHOICES:
        raise HTTPException(status_code=400, detail="Invalid session duration.")

    await _persist_session_duration(session_duration_seconds)
    return templates.TemplateResponse(request, SETTINGS_ADMIN_TEMPLATE, {
        "current_seconds": _session_duration_seconds,
        "duration_choices": SESSION_DURATION_LABELS,
        "current_log_level": _log_level,
        "log_level_choices": LOG_LEVEL_CHOICES,
        "saved": True,
    })


@router.get("/api/settings/log-level", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_get_log_level(
    request: Request,
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        return HTMLResponse(PERMISSION_DENIED_HTML, status_code=403)

    return templates.TemplateResponse(request, SETTINGS_ADMIN_TEMPLATE, {
        "current_seconds": _session_duration_seconds,
        "duration_choices": SESSION_DURATION_LABELS,
        "current_log_level": _log_level,
        "log_level_choices": LOG_LEVEL_CHOICES,
        "saved": False,
    })


@router.put("/api/settings/log-level", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_update_log_level(
    request: Request,
    log_level: str = Form(...),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    if log_level not in LOG_LEVEL_CHOICES:
        raise HTTPException(status_code=400, detail="Invalid log level.")

    await _persist_log_level(log_level)
    return templates.TemplateResponse(request, SETTINGS_ADMIN_TEMPLATE, {
        "current_seconds": _session_duration_seconds,
        "duration_choices": SESSION_DURATION_LABELS,
        "current_log_level": _log_level,
        "log_level_choices": LOG_LEVEL_CHOICES,
        "saved": True,
    })


# ── User Management ───────────────────────────────────────
@router.get("/api/settings/users", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_list_users(
    request: Request,
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        return HTMLResponse(PERMISSION_DENIED_HTML, status_code=403)

    session = await _get_session(request)
    async with get_db_connection() as db, db.execute(
        "SELECT id, username, role, is_admin FROM users ORDER BY username"
    ) as cursor:
        users = await cursor.fetchall()
    return templates.TemplateResponse(request, "partials/settings_users.html", {
        "users": users,
        "current_username": session["username"],
    })


@router.post("/api/settings/users", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_add_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    user_role: str = Form(...),
    new_is_admin: bool = Form(False),
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    if user_role not in ("viewer", "editor"):
        raise HTTPException(status_code=400, detail="Invalid role.")

    password_hash = PasswordHasher().hash(password)
    async with get_db_connection() as db:
        try:
            await db.execute(
                "INSERT INTO users (username, password_hash, role, is_admin) VALUES (?, ?, ?, ?)",
                (username, password_hash, user_role, int(new_is_admin)),
            )
            await db.commit()
        except Exception:
            return HTMLResponse(
                "<p class='text-danger'>Username already exists.</p>",
                status_code=409,
            )

    return await settings_list_users(request, role, is_admin=True)


@router.put("/api/settings/users/{user_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_update_user_role(
    request: Request,
    user_id: int,
    user_role: str = Form(...),
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    if user_role not in ("viewer", "editor"):
        raise HTTPException(status_code=400, detail="Invalid role.")

    session = await _get_session(request)
    async with get_db_connection() as db:
        # Prevent demoting yourself
        async with db.execute(SELECT_USERNAME_BY_ID_SQL, (user_id,)) as cursor:
            row = await cursor.fetchone()
        if row and row[0] == session["username"]:
            return HTMLResponse(
                "<p class='text-danger'>Cannot change your own role.</p>",
                status_code=400,
            )

        await db.execute(
            "UPDATE users SET role = ?, session_version = session_version + 1 WHERE id = ?",
            (user_role, user_id),
        )
        await db.commit()

    if row:
        message = f"Role for '{row[0]}' set to {user_role}"
    else:
        message = "Role updated"

    response = await settings_list_users(request, role, is_admin=True)
    response.headers["HX-Trigger"] = json.dumps({"user-updated": {"message": message}})
    return response


@router.put("/api/settings/users/{user_id}/admin", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_toggle_admin(
    request: Request,
    user_id: int,
    is_admin_target: bool = Form(...),
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    session = await _get_session(request)
    async with get_db_connection() as db, db.execute(SELECT_USERNAME_BY_ID_SQL, (user_id,)) as cursor:
        row = await cursor.fetchone()
        if row and row[0] == session["username"]:
            return HTMLResponse(
                "<p class='text-danger'>Cannot change your own admin status.</p>",
                status_code=400,
            )

        await db.execute(
            "UPDATE users SET is_admin = ?, session_version = session_version + 1 WHERE id = ?",
            (int(is_admin_target), user_id),
        )
        await db.commit()

    if row:
        if is_admin_target:
            message = f"Admin granted to '{row[0]}'"
        else:
            message = f"Admin revoked from '{row[0]}'"
    else:
        message = "Admin status updated"

    response = await settings_list_users(request, role, is_admin=True)
    response.headers["HX-Trigger"] = json.dumps({"user-updated": {"message": message}})
    return response


@router.delete("/api/settings/users/{user_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_delete_user(
    request: Request,
    user_id: int,
    role: str = Depends(get_current_user_role),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    session = await _get_session(request)
    async with get_db_connection() as db:
        # Prevent self-deletion
        async with db.execute(SELECT_USERNAME_BY_ID_SQL, (user_id,)) as cursor:
            row = await cursor.fetchone()
        if row and row[0] == session["username"]:
            return HTMLResponse(
                "<p class='text-danger'>Cannot delete your own account.</p>",
                status_code=400,
            )

        await db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        await db.commit()

    return await settings_list_users(request, role, is_admin=True)


# ── Theme Settings ────────────────────────────────────────

# Ordered list of customizable theme color keys; the allowlist and the
# template context are both derived from this single source of truth.
THEME_COLOR_KEYS = (
    "bg_base", "bg_surface", "text_primary", "text_muted",
    "brand_primary", "success", "danger", "border_color",
)
THEME_COLOR_ALLOWLIST = frozenset(THEME_COLOR_KEYS)
_HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')


_DEFAULT_COLORS_DARK = {
    "bg_base": "#1c1f24", "bg_surface": "#22262d", "text_primary": "#e8ecf0",
    "text_muted": "#8b9199", "brand_primary": "#14b8a6", "success": "#10b981",
    "danger": "#ef4444", "border_color": "#2e333b",
}
_DEFAULT_COLORS_LIGHT = {
    "bg_base": "#e8ecf0", "bg_surface": "#eef1f5", "text_primary": "#1c1f24",
    "text_muted": "#6b7280", "brand_primary": "#0e7268", "success": "#059669",
    "danger": "#dc2626", "border_color": "#d3d8e0",
}


# ── WCAG contrast helpers (see tests/test_brand_teal_contrast.py lines 32-54) ──

def _linearize(channel_0_1: float) -> float:
    if channel_0_1 <= 0.04045:
        return channel_0_1 / 12.92
    return ((channel_0_1 + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_color: str) -> float:
    hex_color = hex_color.lstrip("#")
    r = int(hex_color[0:2], 16) / 255
    g = int(hex_color[2:4], 16) / 255
    b = int(hex_color[4:6], 16) / 255
    r, g, b = _linearize(r), _linearize(g), _linearize(b)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast_ratio(hex_a: str, hex_b: str) -> float:
    la = _relative_luminance(hex_a)
    lb = _relative_luminance(hex_b)
    lighter, darker = max(la, lb), min(la, lb)
    return (lighter + 0.05) / (darker + 0.05)


_ON_PRIMARY_CANDIDATES = ("#1c1f24", "#ffffff", "#000000")
_WCAG_AA_MIN = 4.5


def _on_primary_for(brand_hex: str) -> str:
    """Pick a button foreground color that clears WCAG AA (>= 4.5:1) contrast
    against a custom brand_primary color, preferring the themed near-black
    (#1c1f24) and falling back to white/black for hostile mid-luminance
    brand colors that neither existing static default can satisfy."""
    for candidate in _ON_PRIMARY_CANDIDATES:
        if _contrast_ratio(candidate, brand_hex) >= _WCAG_AA_MIN:
            return candidate
    return "#ffffff"  # unreachable: black or white always clears AA for any color


async def _require_owned_theme(db, theme_id: int, user_id: int):
    """Return the (id, is_active) row of a theme owned by the user, or raise 404."""
    row = await (await db.execute(
        "SELECT id, is_active FROM user_themes WHERE id=? AND user_id=?", (theme_id, user_id)
    )).fetchone()
    if not row:
        raise HTTPException(status_code=404)
    return row


async def _settings_themes_response(request: Request, user_id: int) -> HTMLResponse:
    async with get_db_connection() as db:
        rows = await (await db.execute(
            "SELECT id, theme_name, mode_preference, light_overrides_json, dark_overrides_json, is_active "
            "FROM user_themes WHERE user_id=? ORDER BY id",
            (user_id,),
        )).fetchall()

    themes = []
    active_theme = None
    for row in rows:
        tid, name, mode_pref, light_json, dark_json, is_active = row
        light = json.loads(light_json or "{}")
        dark = json.loads(dark_json or "{}")
        t = {
            "id": tid, "name": name, "mode_preference": mode_pref,
            "light": light, "dark": dark, "is_active": bool(is_active),
        }
        themes.append(t)
        if is_active:
            active_theme = t

    return templates.TemplateResponse(
        request, "partials/settings_themes.html", {
            "themes": themes,
            "active_theme": active_theme,
            "default_light": _DEFAULT_COLORS_LIGHT,
            "default_dark": _DEFAULT_COLORS_DARK,
            "allowlist": list(THEME_COLOR_KEYS),
        }
    )


@router.get("/api/settings/themes", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_list_themes(request: Request, user_id: int = Depends(get_current_user_id)):
    await _ensure_default_theme(user_id)
    return await _settings_themes_response(request, user_id)


@router.post("/api/settings/themes", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_create_theme(
    request: Request,
    theme_name: str = Form(...),
    copy_from: Optional[int] = Form(default=None),
    user_id: int = Depends(get_current_user_id),
):
    light_json = "{}"
    dark_json = "{}"
    if copy_from is not None:
        async with get_db_connection() as db:
            row = await (await db.execute(
                "SELECT light_overrides_json, dark_overrides_json FROM user_themes WHERE id=? AND user_id=?",
                (copy_from, user_id),
            )).fetchone()
        if row:
            light_json, dark_json = row[0], row[1]

    now = int(time.time())
    try:
        async with get_db_connection() as db:
            await db.execute(
                """INSERT INTO user_themes
                   (user_id, theme_name, mode_preference, light_overrides_json, dark_overrides_json,
                    is_active, created_at, updated_at)
                   VALUES (?, ?, 'auto', ?, ?, 0, ?, ?)""",
                (user_id, theme_name, light_json, dark_json, now, now),
            )
            await db.commit()
    except aiosqlite.IntegrityError:
        raise HTTPException(status_code=409, detail=f"Theme name '{theme_name}' already exists.")

    return await _settings_themes_response(request, user_id)


@router.put("/api/settings/themes/{theme_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_update_theme(
    request: Request,
    theme_id: int,
    theme_name: Optional[str] = Form(default=None),
    mode_preference: Optional[str] = Form(default=None),
    user_id: int = Depends(get_current_user_id),
):
    if mode_preference is not None and mode_preference not in ("auto", "light", "dark"):
        raise HTTPException(status_code=422, detail="mode_preference must be 'auto', 'light', or 'dark'.")

    async with get_db_connection() as db:
        await _require_owned_theme(db, theme_id, user_id)

        updates, params = [], []
        if theme_name is not None:
            updates.append("theme_name=?")
            params.append(theme_name)
        if mode_preference is not None:
            updates.append("mode_preference=?")
            params.append(mode_preference)
        if updates:
            updates.append("updated_at=?")
            params.extend([int(time.time()), theme_id, user_id])
            try:
                await db.execute(
                    f"UPDATE user_themes SET {', '.join(updates)} WHERE id=? AND user_id=?", params
                )
                await db.commit()
            except aiosqlite.IntegrityError:
                raise HTTPException(status_code=409, detail=f"Theme name '{theme_name}' already exists.")

    return await _settings_themes_response(request, user_id)


@router.put("/api/settings/themes/{theme_id}/colors", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_update_theme_colors(
    request: Request,
    theme_id: int,
    user_id: int = Depends(get_current_user_id),
):
    form = await request.form()
    mode = form.get("mode", "light")
    if mode not in ("light", "dark"):
        raise HTTPException(status_code=422, detail="mode must be 'light' or 'dark'.")

    async with get_db_connection() as db:
        await _require_owned_theme(db, theme_id, user_id)

        overrides, invalid = {}, []
        for key, val in form.items():
            if key == "mode":
                continue
            if key not in THEME_COLOR_ALLOWLIST:
                continue
            if not _HEX_COLOR_RE.match(str(val)):
                invalid.append(key)
            else:
                overrides[key] = val

        if invalid:
            raise HTTPException(status_code=422, detail=f"Invalid hex color for: {', '.join(invalid)}")

        col = "light_overrides_json" if mode == "light" else "dark_overrides_json"
        await db.execute(
            f"UPDATE user_themes SET {col}=?, updated_at=? WHERE id=? AND user_id=?",
            (json.dumps(overrides), int(time.time()), theme_id, user_id),
        )
        await db.commit()

    response = await _settings_themes_response(request, user_id)
    response.headers["HX-Trigger"] = "theme-updated"
    return response


@router.post("/api/settings/themes/{theme_id}/activate", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_activate_theme(
    request: Request,
    theme_id: int,
    user_id: int = Depends(get_current_user_id),
):
    async with get_db_connection() as db:
        await _require_owned_theme(db, theme_id, user_id)
        await db.execute("UPDATE user_themes SET is_active=0 WHERE user_id=?", (user_id,))
        await db.execute(
            "UPDATE user_themes SET is_active=1 WHERE id=? AND user_id=?", (theme_id, user_id)
        )
        await db.commit()

    response = await _settings_themes_response(request, user_id)
    response.headers["HX-Trigger"] = "theme-updated"
    return response


@router.post("/api/settings/themes/{theme_id}/reset", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_reset_theme(
    request: Request,
    theme_id: int,
    mode: str = "both",
    user_id: int = Depends(get_current_user_id),
):
    if mode not in ("light", "dark", "both"):
        raise HTTPException(status_code=422, detail="mode must be 'light', 'dark', or 'both'.")

    async with get_db_connection() as db:
        await _require_owned_theme(db, theme_id, user_id)

        now = int(time.time())
        if mode == "light":
            await db.execute(
                "UPDATE user_themes SET light_overrides_json='{}', updated_at=? WHERE id=? AND user_id=?",
                (now, theme_id, user_id),
            )
        elif mode == "dark":
            await db.execute(
                "UPDATE user_themes SET dark_overrides_json='{}', updated_at=? WHERE id=? AND user_id=?",
                (now, theme_id, user_id),
            )
        else:
            await db.execute(
                "UPDATE user_themes SET light_overrides_json='{}', dark_overrides_json='{}', "
                "updated_at=? WHERE id=? AND user_id=?",
                (now, theme_id, user_id),
            )
        await db.commit()

    return await _settings_themes_response(request, user_id)


@router.delete("/api/settings/themes/{theme_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_delete_theme(
    request: Request,
    theme_id: int,
    user_id: int = Depends(get_current_user_id),
):
    async with get_db_connection() as db:
        row = await _require_owned_theme(db, theme_id, user_id)
        if row[1]:
            raise HTTPException(status_code=400, detail="Cannot delete the active theme.")
        await db.execute("DELETE FROM user_themes WHERE id=? AND user_id=?", (theme_id, user_id))
        await db.commit()

    return await _settings_themes_response(request, user_id)


@router.get("/api/settings/themes/active.css", responses=AUTH_REDIRECT_RESPONSES)
async def settings_active_css(user_id: int = Depends(get_current_user_id)):
    async with get_db_connection() as db:
        row = await (await db.execute(
            "SELECT light_overrides_json, dark_overrides_json FROM user_themes "
            "WHERE user_id=? AND is_active=1",
            (user_id,),
        )).fetchone()

    css = ""
    if row:
        light = json.loads(row[0] or "{}")
        dark = json.loads(row[1] or "{}")
        if light:
            vars_css = " ".join(f"--{k.replace('_', '-')}: {v};" for k, v in light.items())
            css += f':root[data-theme="light"] {{ {vars_css} }}\n'
        if dark:
            vars_css = " ".join(f"--{k.replace('_', '-')}: {v};" for k, v in dark.items())
            css += f':root[data-theme="dark"] {{ {vars_css} }}\n'

    return Response(content=css, media_type="text/css")


# ── SSH Key Management ────────────────────────────────────
@router.get("/api/keys/options", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_keys_options(request: Request, role: str = Depends(get_current_user_role)):
    """Return <option> elements for SSH key dropdown."""
    async with get_db_connection() as db, db.execute("SELECT id, key_name FROM ssh_keys ORDER BY key_name") as cursor:
        keys = await cursor.fetchall()
    if not keys:
        return HTMLResponse('<option value="">No keys available</option>')
    options = '<option value="">Select a key...</option>'
    for k in keys:
        options += f'<option value="{k[0]}">{k[1]}</option>'
    return HTMLResponse(options)


@router.get("/api/keys", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_list_keys(
    request: Request,
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        return HTMLResponse(PERMISSION_DENIED_HTML, status_code=403)

    async with get_db_connection() as db, db.execute("SELECT id, key_name FROM ssh_keys ORDER BY key_name") as cursor:
        keys = await cursor.fetchall()

    return templates.TemplateResponse(request, "partials/settings_keys.html", {
        "keys": keys,
    })


@router.post("/api/keys", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_add_key(
    request: Request,
    key_name: str = Form(...),
    private_key: str = Form(default=""),
    key_file: Optional[UploadFile] = File(default=None),
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    if key_file and key_file.filename:
        raw = await key_file.read()
        key_content = raw.decode("utf-8")
    elif private_key.strip():
        key_content = private_key
    else:
        raise HTTPException(status_code=400, detail="No key content provided.")

    encrypted = encrypt_private_key(key_content)
    async with get_db_connection() as db:
        await db.execute(
            "INSERT OR IGNORE INTO ssh_keys (key_name, encrypted_private_key) VALUES (?, ?)",
            (key_name, encrypted),
        )
        await db.commit()

    response = await api_list_keys(request, is_admin=True)
    response.headers["HX-Trigger"] = "key-added"
    return response


@router.delete("/api/keys/{key_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_delete_key(
    request: Request,
    key_id: int,
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)

    async with get_db_connection() as db, db.execute(
        "SELECT COUNT(*) FROM servers WHERE ssh_key_id = ?", (key_id,)
    ) as cursor:
        row = await cursor.fetchone()
        if row and row[0] > 0:
            raise HTTPException(
                status_code=409,
                detail="Key is still in use by one or more servers.",
            )
        await db.execute("DELETE FROM ssh_keys WHERE id = ?", (key_id,))
        await db.commit()

    return await api_list_keys(request, is_admin=True)


# Only these types are checked before a delete: a volume or network unit stays
# "active" for as long as the resource exists, so it would block every delete.
_RUNNING_CHECKED_TYPES = frozenset({"container", "pod"})
_STOPPED_STATES = frozenset({"inactive", "failed"})


async def _running_unit_blocking_delete(server_id: int, path: str, scope: str) -> str | None:
    """Return the unit that must stop before ``path`` is deleted, or None (#531).

    Deleting the file of a running container or pod orphans it. A unit systemd
    does not know is fine to delete; an SSH failure propagates to the caller,
    which refuses the delete.
    """
    file_name = path.rsplit("/", 1)[-1]
    if quadlet_type_of(file_name) not in _RUNNING_CHECKED_TYPES:
        return None
    unit = unit_name_for(file_name)
    states = await fetch_unit_states(server_id, [unit], scope)
    active_state = states.get(unit, {}).get("active_state")
    if active_state is None or active_state in _STOPPED_STATES:
        return None
    return unit


@router.delete("/api/files", response_class=HTMLResponse, responses=EDITOR_PATH_CONFINED_RESPONSES)
async def delete_file(
    request: Request,
    server_id: int,
    path: str,
    scope: str,
    role: str = Depends(get_current_user_role)
):
    if role != "editor":
        raise HTTPException(status_code=403, detail="Viewer role cannot delete files.")

    try:
        ensure_within_quadlet_dir(path, scope)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Path is outside the quadlet directory for scope {scope!r}")

    try:
        running_unit = await _running_unit_blocking_delete(server_id, path, scope)
    except Exception as e:
        ref = _log_error_ref("Delete refused: unit state unavailable", e)
        return _toast(request, "red", f"Failed to delete: could not check whether the unit is running (ref: {ref})")
    if running_unit is not None:
        return _toast(request, "red", f"Stop {running_unit} before deleting its file.")

    use_sudo = is_global_scope(scope)
    cmd = f"sudo rm -f {shlex.quote(path)}" if use_sudo else f"rm -f {shlex.quote(path)}"

    try:
        await pool.execute_command(server_id, cmd, use_sudo=False)

        async with get_db_connection() as db:
            await db.execute(
                "DELETE FROM quadlets WHERE server_id = ? AND file_path = ?",
                (server_id, path)
            )
            await db.commit()

        file_name = path.split("/")[-1]
        response = _toast(request, "green", f"Deleted {file_name}!")
        response.headers["HX-Trigger"] = "reload-servers"
        return response
    except Exception as e:
        ref = _log_error_ref("Delete failed", e)
        return _toast(request, "red", f"Failed to delete (ref: {ref})")


async def _authenticate_websocket(websocket: WebSocket) -> dict | None:
    """Validate the session cookie sent on a WebSocket upgrade.

    Returns the session dict on success, or None if unauthenticated.
    Honors dev_auto_login the same way the HTTP dependency does.
    """
    return await _current_session(websocket)


@router.websocket("/ws/logs/{server_id}/{unit_name}")
async def websocket_logs(websocket: WebSocket, server_id: int, unit_name: str, scope: str = "user", since: str = None):
    session = await _authenticate_websocket(websocket)
    if session is None:
        logger.warning("Rejected unauthenticated /ws/logs connection")
        await websocket.close(code=4401)
        return
    if scope not in VALID_SCOPES:
        await websocket.close(code=4400)
        return
    # Journals are read as root, so a viewer only gets the app's own units (#503).
    if session.get("role") != "editor" and not await is_managed_unit(server_id, unit_name, scope):
        logger.warning("Rejected /ws/logs for an unmanaged unit: %s", log_safe(unit_name))
        await websocket.close(code=4404)
        return
    await stream_logs_over_websocket(websocket, server_id, unit_name, scope, since=since)


@router.websocket("/ws/exec/{server_id}/{container_name}")
async def websocket_exec(websocket: WebSocket, server_id: int, container_name: str, scope: str = "user", cmd: str = "bash"):
    session = await _authenticate_websocket(websocket)
    if session is None:
        logger.warning("Rejected unauthenticated /ws/exec connection")
        await websocket.close(code=4401)
        return
    # An interactive shell runs arbitrary commands inside the container, and
    # with scope=global it runs them through sudo, so it needs the same editor
    # role the mutating HTTP routes require. /ws/logs stays open to viewers
    # because it is read-only.
    if session.get("role") != "editor":
        logger.warning("Rejected non-editor /ws/exec connection")
        await websocket.close(code=4403)
        return
    await exec_terminal_over_websocket(websocket, server_id, container_name, scope, cmd)
