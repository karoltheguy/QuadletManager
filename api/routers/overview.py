"""Dashboard page, server overview, health, activity and live events."""

import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

import services.sync_engine as sync_engine
from api.auth import (
    get_current_user_id,
    get_current_user_is_admin,
    get_current_user_role,
    get_current_username,
)
from api.responses import AUTH_REDIRECT_RESPONSES
from api.routers.themes import _ensure_default_theme, load_active_theme
from api.templating import templates
from core.database import get_db_connection
from core.events_manager import publisher
from core.version import get_version
from services.container_events import get_container_activity

logger = logging.getLogger("quadlet-manager.routes")
router = APIRouter()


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

async def _overview_containers(db, server_id: int) -> list[dict]:
    """Return the latest recorded state of each container on one server."""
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

    containers: dict[str, dict] = {}
    for name, is_running, health_status in container_rows:
        containers.setdefault(name, {
            "name": name,
            "status": "running" if is_running else "stopped",
            "health": health_status or "",
        })
    return list(containers.values())


@router.get("/api/overview", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_overview(request: Request, role: str = Depends(get_current_user_role)):
    """Return the fleet-level overview partial for HTMX polling."""
    async with get_db_connection() as db, db.execute("SELECT id, name FROM servers ORDER BY position") as cursor:
        server_rows = await cursor.fetchall()

        servers = []
        for server_id, server_name in server_rows:
            containers = await _overview_containers(db, server_id)
            running = sum(1 for c in containers if c["status"] == "running")
            servers.append({
                "name": server_name,
                "containers": containers,
                "running": running,
                "stopped": len(containers) - running,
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
