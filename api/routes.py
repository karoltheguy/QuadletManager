import asyncio
import hashlib
import logging
import os
import re
import shlex

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from api.auth import get_current_user_role
from api.responses import (
    AUTH_REDIRECT_RESPONSES,
    EDITOR_PATH_CONFINED_RESPONSES,
    PATH_CONFINED_RESPONSES,
    _log_error_ref,
    _toast,
)
from api.routers import (
    app_settings,
    auth_pages,
    keys,
    overview,
    servers,
    snippets,
    themes,
    units,
    users,
    websockets,
)
from api.templating import templates
from core.database import get_db_connection
from services.image_update import container_image, pullable
from services.quadlet_naming import base_name_of, quadlet_type_of, unit_name_for
from services.quadlet_parser import QuadletValidationError, validate_quadlet_syntax
from services.quadlet_validator import validate_remote
from services.remote_fs import (
    ensure_within_quadlet_dir,
    is_global_scope,
    quadlet_dir_for_scope,
    write_remote_file,
)
from services.ssh_manager import SSHCommandError, pool
from services.sync_engine import parse_mtime
from services.systemd_manager import fetch_unit_states, reload_and_restart

logger = logging.getLogger("quadlet-manager.routes")
router = APIRouter()
router.include_router(themes.router)
router.include_router(snippets.router)
router.include_router(keys.router)
router.include_router(users.router)
router.include_router(servers.router)
router.include_router(app_settings.router)
router.include_router(auth_pages.router)
router.include_router(websockets.router)
router.include_router(overview.router)
router.include_router(units.router)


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


@router.get("/embed/editor", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def embed_editor(request: Request, role: str = Depends(get_current_user_role)):
    """Monaco on its own, for a same-origin iframe under the /embed/ policy (#600)."""
    return templates.TemplateResponse(request, "embed_editor.html", {})


@router.get("/embed/terminal", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def embed_terminal(request: Request, role: str = Depends(get_current_user_role)):
    """xterm on its own, for a same-origin iframe under the /embed/ policy (#486).

    The connection details arrive by postMessage, so nothing here reads the URL.
    """
    return templates.TemplateResponse(request, "embed_terminal.html", {})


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
