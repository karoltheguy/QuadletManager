"""Log and terminal WebSockets."""

import logging

from fastapi import APIRouter, WebSocket

from api.auth import _current_session
from api.sockets import exec_terminal_over_websocket, stream_logs_over_websocket
from core.log_safety import log_safe
from services.systemd_manager import VALID_SCOPES, is_managed_unit

logger = logging.getLogger("quadlet-manager.routes")
router = APIRouter()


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
