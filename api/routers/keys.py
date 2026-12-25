"""Stored SSH keys."""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse

from api.auth import get_current_user_is_admin, get_current_user_role
from api.responses import (
    ADMIN_REQUIRED_DETAIL,
    AUTH_REDIRECT_RESPONSES,
    PERMISSION_DENIED_HTML,
)
from api.templating import templates
from core.crypto import encrypt_private_key
from core.database import get_db_connection

router = APIRouter()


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
    key_file: Annotated[UploadFile | None, File()] = None,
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
