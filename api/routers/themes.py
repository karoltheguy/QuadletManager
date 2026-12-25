"""Per-user theme settings, default palettes and the contrast helpers behind them."""

import json
import re
import time
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from api.auth import get_current_user_id
from api.responses import AUTH_REDIRECT_RESPONSES
from api.templating import templates
from core.database import get_db_connection

router = APIRouter()


async def load_active_theme(user_id: int) -> dict:
    """Return mode_pref + parsed light/dark override dicts for the user's active theme."""
    async with get_db_connection() as db:
        row = await (await db.execute(
            "SELECT mode_preference, light_overrides_json, dark_overrides_json "
            "FROM user_themes WHERE user_id=? AND is_active=1",
            (user_id,),
        )).fetchone()
    if not row:
        return {"mode_pref": "auto", "light": {}, "dark": {}}
    light = json.loads(row[1] or "{}")
    dark = json.loads(row[2] or "{}")
    for overrides in (light, dark):
        brand_primary = overrides.get("brand_primary")
        if brand_primary and _HEX_COLOR_RE.match(brand_primary):
            overrides["brand_on_primary"] = _on_primary_for(brand_primary)
    return {
        "mode_pref": row[0],
        "light": light,
        "dark": dark,
    }


async def _ensure_default_theme(user_id: int) -> None:
    """Lazily insert a single Default theme row for a user who has none yet."""
    async with get_db_connection() as db:
        existing = await (await db.execute(
            "SELECT id FROM user_themes WHERE user_id=?", (user_id,)
        )).fetchone()
        if existing:
            return
        now = int(time.time())
        await db.execute(
            """INSERT INTO user_themes
               (user_id, theme_name, mode_preference,
                light_overrides_json, dark_overrides_json,
                is_active, created_at, updated_at)
               VALUES (?, 'Default', 'auto', '{}', '{}', 1, ?, ?)""",
            (user_id, now, now),
        )
        await db.commit()


# ── Theme Settings ────────────────────────────────────────

# Ordered list of customizable theme color keys; the allowlist and the
# template context are both derived from this single source of truth.
THEME_COLOR_KEYS = (
    "bg_base", "bg_surface", "text_primary", "text_muted",
    "brand_primary", "success", "danger", "border_color",
)
THEME_COLOR_ALLOWLIST = frozenset(THEME_COLOR_KEYS)
_HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')


_DEFAULT_COLORS_DARK = {
    "bg_base": "#1c1f24", "bg_surface": "#22262d", "text_primary": "#e8ecf0",
    "text_muted": "#8b9199", "brand_primary": "#14b8a6", "success": "#10b981",
    "danger": "#ef4444", "border_color": "#2e333b",
}
_DEFAULT_COLORS_LIGHT = {
    "bg_base": "#e8ecf0", "bg_surface": "#eef1f5", "text_primary": "#1c1f24",
    "text_muted": "#6b7280", "brand_primary": "#0e7268", "success": "#059669",
    "danger": "#dc2626", "border_color": "#d3d8e0",
}


# ── WCAG contrast helpers (see tests/test_brand_teal_contrast.py lines 32-54) ──

def _linearize(channel_0_1: float) -> float:
    if channel_0_1 <= 0.04045:
        return channel_0_1 / 12.92
    return ((channel_0_1 + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_color: str) -> float:
    hex_color = hex_color.lstrip("#")
    r = int(hex_color[0:2], 16) / 255
    g = int(hex_color[2:4], 16) / 255
    b = int(hex_color[4:6], 16) / 255
    r, g, b = _linearize(r), _linearize(g), _linearize(b)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast_ratio(hex_a: str, hex_b: str) -> float:
    la = _relative_luminance(hex_a)
    lb = _relative_luminance(hex_b)
    lighter, darker = max(la, lb), min(la, lb)
    return (lighter + 0.05) / (darker + 0.05)


_ON_PRIMARY_CANDIDATES = ("#1c1f24", "#ffffff", "#000000")
_WCAG_AA_MIN = 4.5


def _on_primary_for(brand_hex: str) -> str:
    """Pick a button foreground color that clears WCAG AA (>= 4.5:1) contrast
    against a custom brand_primary color, preferring the themed near-black
    (#1c1f24) and falling back to white/black for hostile mid-luminance
    brand colors that neither existing static default can satisfy."""
    for candidate in _ON_PRIMARY_CANDIDATES:
        if _contrast_ratio(candidate, brand_hex) >= _WCAG_AA_MIN:
            return candidate
    return "#ffffff"  # unreachable: black or white always clears AA for any color


async def _require_owned_theme(db, theme_id: int, user_id: int):
    """Return the (id, is_active) row of a theme owned by the user, or raise 404."""
    row = await (await db.execute(
        "SELECT id, is_active FROM user_themes WHERE id=? AND user_id=?", (theme_id, user_id)
    )).fetchone()
    if not row:
        raise HTTPException(status_code=404)
    return row


async def _settings_themes_response(request: Request, user_id: int) -> HTMLResponse:
    async with get_db_connection() as db:
        rows = await (await db.execute(
            "SELECT id, theme_name, mode_preference, light_overrides_json, dark_overrides_json, is_active "
            "FROM user_themes WHERE user_id=? ORDER BY id",
            (user_id,),
        )).fetchall()

    themes = []
    active_theme = None
    for row in rows:
        tid, name, mode_pref, light_json, dark_json, is_active = row
        light = json.loads(light_json or "{}")
        dark = json.loads(dark_json or "{}")
        t = {
            "id": tid, "name": name, "mode_preference": mode_pref,
            "light": light, "dark": dark, "is_active": bool(is_active),
        }
        themes.append(t)
        if is_active:
            active_theme = t

    return templates.TemplateResponse(
        request, "partials/settings_themes.html", {
            "themes": themes,
            "active_theme": active_theme,
            "default_light": _DEFAULT_COLORS_LIGHT,
            "default_dark": _DEFAULT_COLORS_DARK,
            "allowlist": list(THEME_COLOR_KEYS),
        }
    )


@router.get("/api/settings/themes", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_list_themes(request: Request, user_id: int = Depends(get_current_user_id)):
    await _ensure_default_theme(user_id)
    return await _settings_themes_response(request, user_id)


@router.post("/api/settings/themes", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_create_theme(
    request: Request,
    theme_name: str = Form(...),
    copy_from: Optional[int] = Form(default=None),
    user_id: int = Depends(get_current_user_id),
):
    light_json = "{}"
    dark_json = "{}"
    if copy_from is not None:
        async with get_db_connection() as db:
            row = await (await db.execute(
                "SELECT light_overrides_json, dark_overrides_json FROM user_themes WHERE id=? AND user_id=?",
                (copy_from, user_id),
            )).fetchone()
        if row:
            light_json, dark_json = row[0], row[1]

    now = int(time.time())
    try:
        async with get_db_connection() as db:
            await db.execute(
                """INSERT INTO user_themes
                   (user_id, theme_name, mode_preference, light_overrides_json, dark_overrides_json,
                    is_active, created_at, updated_at)
                   VALUES (?, ?, 'auto', ?, ?, 0, ?, ?)""",
                (user_id, theme_name, light_json, dark_json, now, now),
            )
            await db.commit()
    except aiosqlite.IntegrityError:
        raise HTTPException(status_code=409, detail=f"Theme name '{theme_name}' already exists.")

    return await _settings_themes_response(request, user_id)


@router.put("/api/settings/themes/{theme_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_update_theme(
    request: Request,
    theme_id: int,
    theme_name: Optional[str] = Form(default=None),
    mode_preference: Optional[str] = Form(default=None),
    user_id: int = Depends(get_current_user_id),
):
    if mode_preference is not None and mode_preference not in ("auto", "light", "dark"):
        raise HTTPException(status_code=422, detail="mode_preference must be 'auto', 'light', or 'dark'.")

    async with get_db_connection() as db:
        await _require_owned_theme(db, theme_id, user_id)

        updates, params = [], []
        if theme_name is not None:
            updates.append("theme_name=?")
            params.append(theme_name)
        if mode_preference is not None:
            updates.append("mode_preference=?")
            params.append(mode_preference)
        if updates:
            updates.append("updated_at=?")
            params.extend([int(time.time()), theme_id, user_id])
            try:
                await db.execute(
                    f"UPDATE user_themes SET {', '.join(updates)} WHERE id=? AND user_id=?", params
                )
                await db.commit()
            except aiosqlite.IntegrityError:
                raise HTTPException(status_code=409, detail=f"Theme name '{theme_name}' already exists.")

    return await _settings_themes_response(request, user_id)


@router.put("/api/settings/themes/{theme_id}/colors", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_update_theme_colors(
    request: Request,
    theme_id: int,
    user_id: int = Depends(get_current_user_id),
):
    form = await request.form()
    mode = form.get("mode", "light")
    if mode not in ("light", "dark"):
        raise HTTPException(status_code=422, detail="mode must be 'light' or 'dark'.")

    async with get_db_connection() as db:
        await _require_owned_theme(db, theme_id, user_id)

        overrides, invalid = {}, []
        for key, val in form.items():
            if key == "mode":
                continue
            if key not in THEME_COLOR_ALLOWLIST:
                continue
            if not _HEX_COLOR_RE.match(str(val)):
                invalid.append(key)
            else:
                overrides[key] = val

        if invalid:
            raise HTTPException(status_code=422, detail=f"Invalid hex color for: {', '.join(invalid)}")

        col = "light_overrides_json" if mode == "light" else "dark_overrides_json"
        await db.execute(
            f"UPDATE user_themes SET {col}=?, updated_at=? WHERE id=? AND user_id=?",
            (json.dumps(overrides), int(time.time()), theme_id, user_id),
        )
        await db.commit()

    response = await _settings_themes_response(request, user_id)
    response.headers["HX-Trigger"] = "theme-updated"
    return response


@router.post("/api/settings/themes/{theme_id}/activate", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_activate_theme(
    request: Request,
    theme_id: int,
    user_id: int = Depends(get_current_user_id),
):
    async with get_db_connection() as db:
        await _require_owned_theme(db, theme_id, user_id)
        await db.execute("UPDATE user_themes SET is_active=0 WHERE user_id=?", (user_id,))
        await db.execute(
            "UPDATE user_themes SET is_active=1 WHERE id=? AND user_id=?", (theme_id, user_id)
        )
        await db.commit()

    response = await _settings_themes_response(request, user_id)
    response.headers["HX-Trigger"] = "theme-updated"
    return response


@router.post("/api/settings/themes/{theme_id}/reset", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_reset_theme(
    request: Request,
    theme_id: int,
    mode: str = "both",
    user_id: int = Depends(get_current_user_id),
):
    if mode not in ("light", "dark", "both"):
        raise HTTPException(status_code=422, detail="mode must be 'light', 'dark', or 'both'.")

    async with get_db_connection() as db:
        await _require_owned_theme(db, theme_id, user_id)

        now = int(time.time())
        if mode == "light":
            await db.execute(
                "UPDATE user_themes SET light_overrides_json='{}', updated_at=? WHERE id=? AND user_id=?",
                (now, theme_id, user_id),
            )
        elif mode == "dark":
            await db.execute(
                "UPDATE user_themes SET dark_overrides_json='{}', updated_at=? WHERE id=? AND user_id=?",
                (now, theme_id, user_id),
            )
        else:
            await db.execute(
                "UPDATE user_themes SET light_overrides_json='{}', dark_overrides_json='{}', "
                "updated_at=? WHERE id=? AND user_id=?",
                (now, theme_id, user_id),
            )
        await db.commit()

    return await _settings_themes_response(request, user_id)


@router.delete("/api/settings/themes/{theme_id}", response_class=HTMLResponse, responses=AUTH_REDIRECT_RESPONSES)
async def settings_delete_theme(
    request: Request,
    theme_id: int,
    user_id: int = Depends(get_current_user_id),
):
    async with get_db_connection() as db:
        row = await _require_owned_theme(db, theme_id, user_id)
        if row[1]:
            raise HTTPException(status_code=400, detail="Cannot delete the active theme.")
        await db.execute("DELETE FROM user_themes WHERE id=? AND user_id=?", (theme_id, user_id))
        await db.commit()

    return await _settings_themes_response(request, user_id)


@router.get("/api/settings/themes/active.css", responses=AUTH_REDIRECT_RESPONSES)
async def settings_active_css(user_id: int = Depends(get_current_user_id)):
    async with get_db_connection() as db:
        row = await (await db.execute(
            "SELECT light_overrides_json, dark_overrides_json FROM user_themes "
            "WHERE user_id=? AND is_active=1",
            (user_id,),
        )).fetchone()

    css = ""
    if row:
        light = json.loads(row[0] or "{}")
        dark = json.loads(row[1] or "{}")
        if light:
            vars_css = " ".join(f"--{k.replace('_', '-')}: {v};" for k, v in light.items())
            css += f':root[data-theme="light"] {{ {vars_css} }}\n'
        if dark:
            vars_css = " ".join(f"--{k.replace('_', '-')}: {v};" for k, v in dark.items())
            css += f':root[data-theme="dark"] {{ {vars_css} }}\n'

    return Response(content=css, media_type="text/css")
