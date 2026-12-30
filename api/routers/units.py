"""Unit actions: systemctl, pods, auto-update and image updates."""

import html
import logging
import shlex
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from api.auth import _get_session, get_current_user_role
from api.responses import (
    AUTH_REDIRECT_RESPONSES,
    EDITOR_PATH_CONFINED_RESPONSES,
    INVALID_SCOPE,
    _log_error_ref,
)
from api.templating import templates
from core.log_safety import log_safe
from services import auto_update
from services.container_events import record_container_event
from services.image_update import container_image, pull_image, pullable
from services.quadlet_naming import base_name_of, quadlet_type_of, unit_name_for
from services.remote_fs import ensure_within_quadlet_dir, is_global_scope
from services.ssh_manager import SSHCommandError, SSHTimeoutError, pool
from services.systemd_manager import (
    TRANSITIONAL_STATES,
    VALID_SCOPES,
    current_state,
    is_managed_unit,
    systemctl_action,
)

logger = logging.getLogger("quadlet-manager.units")

router = APIRouter()

PERMISSION_DENIED = "Permission denied"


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


def render_status(server_id: int, unit: str, scope: str, output: str) -> HTMLResponse:
    """Render `systemctl status` output for #systemd-status (#651).

    It ends with the container's own log lines, so it is always escaped. While
    the unit is changing state the text carries its own poll, which ends with
    the element: at the first settled answer, or when another file is opened.
    """
    state = current_state(server_id, unit, scope, output)
    body = html.escape(output)
    if state in TRANSITIONAL_STATES:
        url = f"/api/systemctl/status/{server_id}?{urlencode({'unit': unit, 'scope': scope})}"
        body = f'<div hx-get="{html.escape(url)}" hx-trigger="every 2s" hx-target="#systemd-status">{body}</div>'
    return HTMLResponse(body, headers={"X-Unit-State": state} if state else None)


async def _status_response(server_id: int, unit: str, scope: str, failure: str = "Failed to get status") -> HTMLResponse:
    """Read a unit's status; `failure` is the message if it can't be read."""
    try:
        return render_status(server_id, unit, scope, await systemctl_action(server_id, "status", unit, scope))
    except Exception as e:
        # 4: no such unit, which systemctl says on stderr.
        if isinstance(e, SSHCommandError) and e.exit_status == 4 and e.stderr:
            return HTMLResponse(html.escape(e.stderr))
        ref = _log_error_ref("Error fetching systemctl status", e)
        return HTMLResponse(f"{failure} (ref: {ref})")


async def _run_action(server_id: int, action: str, unit: str, scope: str) -> None:
    """Start, stop or restart a unit. A slow job is not a failure: systemd
    carries on with it, and the status that follows shows how it goes (#651)."""
    try:
        await systemctl_action(server_id, action, unit, scope)
    except SSHTimeoutError:
        logger.info("%s of %s on server %s is still in progress", action, log_safe(unit), server_id)


@router.get("/api/systemctl/status/{server_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def api_systemctl_status(server_id: int, unit: str, scope: str, role: str = Depends(get_current_user_role)):
    refusal = await _unit_access_refusal(server_id, unit, scope, role)
    if refusal is not None:
        return refusal
    return await _status_response(server_id, unit, scope)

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
        return HTMLResponse(PERMISSION_DENIED, status_code=403)
    refusal = await _unit_access_refusal(server_id, unit, scope, role)
    if refusal is not None:
        return refusal
    if action == "status":
        return await _status_response(server_id, unit, scope)

    try:
        await _run_action(server_id, action, unit, scope)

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

    return await _status_response(server_id, unit, scope, f"The {action} was sent, but the status could not be read")

AUTO_UPDATE_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_REDIRECT_RESPONSES,
    400: {"description": "Unknown scope"},
    403: {"description": "Viewer role cannot run auto-update"},
    502: {"description": "podman auto-update failed without a result"},
}


def _auto_update_refusal(scope: str, role: str) -> HTMLResponse | None:
    if role != "editor":
        return HTMLResponse(PERMISSION_DENIED, status_code=403)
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
        return HTMLResponse(PERMISSION_DENIED, status_code=403)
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
        await _run_action(server_id, "restart", unit, scope)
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

    return await _status_response(server_id, unit, scope, "Updated, but the status could not be read")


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
        return HTMLResponse(PERMISSION_DENIED, status_code=403)

    if action not in ("start", "stop", "restart"):
        return HTMLResponse(f"Invalid pod action: {html.escape(action)}", status_code=400)

    unit_name = unit_name_for(f"{pod_name}.pod")

    try:
        await _run_action(server_id, action, unit_name, scope)

        # Every action the allowlist above admits mutates the pod, so all of
        # them are recorded. Unlike /api/systemctl, this route has no
        # read-only action to filter out here.
        session = await _get_session(request)
        username = session["username"]
        await record_container_event(server_id, pod_name, action, triggered_by=username)
    except SSHCommandError as e:
        ref = _log_error_ref(f"Pod action '{action}' failed", e)
        message = html.escape(e.stderr) if e.stderr else f"Pod action failed (ref: {ref})"
        return HTMLResponse(message, status_code=502)
    except Exception as e:
        ref = _log_error_ref(f"Pod action '{action}' failed", e)
        return HTMLResponse(f"Pod action failed (ref: {ref})", status_code=500)

    return await _status_response(server_id, unit_name, scope, f"The {action} was sent, but the status could not be read")
