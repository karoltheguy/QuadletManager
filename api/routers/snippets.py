"""The editor's saved snippets."""

from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import JSONResponse

from api.auth import get_current_user_role
from api.responses import AUTH_REDIRECT_RESPONSES
from core import snippets

router = APIRouter()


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
