"""Managed servers: listing, settings and host key pinning."""

import html
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from api.auth import get_current_user_is_admin, get_current_user_role
from api.responses import ADMIN_REQUIRED_DETAIL, AUTH_REDIRECT_RESPONSES
from api.templating import templates
from core.database import get_db_connection
from core.host_keys import host_key_fingerprint, normalize_host_key
from services.ssh_manager import pool

logger = logging.getLogger("quadlet-manager.routes")
router = APIRouter()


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
