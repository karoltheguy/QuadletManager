"""App-wide settings: session duration and log level."""

import logging
import os

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from api import auth
from api.auth import (
    SESSION_DURATION_CHOICES,
    SESSION_DURATION_LABELS,
    _persist_session_duration,
    get_current_user_is_admin,
)
from api.responses import (
    ADMIN_REQUIRED_DETAIL,
    AUTH_REDIRECT_RESPONSES,
    PERMISSION_DENIED_HTML,
)
from api.templating import templates
from core.database import get_db_connection

logger = logging.getLogger("quadlet-manager.routes")
router = APIRouter()


LOG_LEVEL_SETTING_KEY = "log_level"
LOG_LEVEL_CHOICES = ("DEBUG", "INFO", "WARNING")
SETTINGS_ADMIN_TEMPLATE = "partials/settings_admin.html"

# Mutable at runtime via PUT /api/settings/log-level; seeded the same way main.py seeds
# its own startup logging.basicConfig level, until a value is persisted to the settings table.
_log_level = os.getenv("LOG_LEVEL", "INFO").upper()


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


# ── Admin Settings ─────────────────────────────────────────
@router.get("/api/settings/session-duration", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_get_session_duration(
    request: Request,
    is_admin: bool = Depends(get_current_user_is_admin),
):
    if not is_admin:
        return HTMLResponse(PERMISSION_DENIED_HTML, status_code=403)

    return templates.TemplateResponse(request, SETTINGS_ADMIN_TEMPLATE, {
        "current_seconds": auth._session_duration_seconds,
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
        "current_seconds": auth._session_duration_seconds,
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
        "current_seconds": auth._session_duration_seconds,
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
        "current_seconds": auth._session_duration_seconds,
        "duration_choices": SESSION_DURATION_LABELS,
        "current_log_level": _log_level,
        "log_level_choices": LOG_LEVEL_CHOICES,
        "saved": True,
    })
