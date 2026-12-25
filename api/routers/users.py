"""User management for administrators."""

import json

import aiosqlite
from argon2 import PasswordHasher
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from api.auth import _get_session, get_current_user_is_admin, get_current_user_role
from api.responses import (
    ADMIN_REQUIRED_DETAIL,
    AUTH_REDIRECT_RESPONSES,
    PERMISSION_DENIED_HTML,
)
from api.templating import templates
from core.database import get_db_connection

router = APIRouter()


SELECT_USERNAME_BY_ID_SQL = "SELECT username FROM users WHERE id = ?"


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
        except aiosqlite.IntegrityError:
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
