"""Transfer a quadlet to another server: the window, its plan, and the copy (#532)."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from api.auth import get_current_user_role
from api.responses import EDITOR_PATH_CONFINED_RESPONSES, _log_error_ref
from api.templating import templates
from services.quadlet_transfer import (
    InvalidTransferError,
    TransferRefusedError,
    eligible_destinations,
    execute_transfer,
    plan_transfer,
)

router = APIRouter()


def _require_editor(role: str) -> None:
    if role != "editor":
        raise HTTPException(status_code=403, detail="Viewer role cannot transfer files.")


def _error(request: Request, message: str) -> HTMLResponse:
    return templates.TemplateResponse(request, "partials/transfer_result.html", {"error": message})


@router.get("/api/modal/transfer", response_class=HTMLResponse, responses=EDITOR_PATH_CONFINED_RESPONSES)
async def transfer_modal(
    request: Request, server_id: int, path: str, scope: str, role: str = Depends(get_current_user_role)
):
    _require_editor(role)
    try:
        source_name, destinations = await eligible_destinations(server_id, path, scope)
    except InvalidTransferError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return templates.TemplateResponse(request, "partials/modal_transfer.html", {
        "server_id": server_id, "source_name": source_name, "destinations": destinations,
        "path": path, "scope": scope, "file_name": path.rsplit("/", 1)[-1],
    })


@router.get("/api/transfer/plan", response_class=HTMLResponse, responses=EDITOR_PATH_CONFINED_RESPONSES)
async def transfer_plan(
    request: Request, source_server_id: int, dest_server_id: int, path: str, scope: str,
    role: str = Depends(get_current_user_role),
):
    _require_editor(role)
    try:
        plan = await plan_transfer(source_server_id, dest_server_id, path, scope)
    except InvalidTransferError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        ref = _log_error_ref("Transfer plan failed", exc)
        return templates.TemplateResponse(
            request, "partials/transfer_plan.html", {"error": f"Could not check the servers (ref: {ref})."})
    return templates.TemplateResponse(request, "partials/transfer_plan.html", {"plan": plan})


@router.post("/api/transfer", response_class=HTMLResponse, responses=EDITOR_PATH_CONFINED_RESPONSES)
async def transfer_quadlet(
    request: Request, source_server_id: int = Form(...), dest_server_id: int = Form(...),
    path: str = Form(...), scope: str = Form(...), role: str = Depends(get_current_user_role),
):
    _require_editor(role)
    try:
        result = await execute_transfer(source_server_id, dest_server_id, path, scope)
    except InvalidTransferError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TransferRefusedError as exc:
        return _error(request, str(exc))
    except Exception as exc:
        ref = _log_error_ref("Transfer failed", exc)
        return _error(request, f"The transfer failed (ref: {ref}).")
    response = templates.TemplateResponse(request, "partials/transfer_result.html", {"result": result, "plan": result.plan})
    response.headers["HX-Trigger"] = "reload-servers"
    return response
