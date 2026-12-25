"""Response schemas, messages and fragments shared by the routers."""

import logging
import secrets
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse

from api.templating import templates

logger = logging.getLogger("quadlet-manager.routes")


# Every route behind an auth dependency can answer this instead of running:
# _get_session raises AuthRedirect to /login when the session cookie is missing or
# unreadable, so the schema has to admit the redirect. The dicts below compose
# off this one rather than restating the 303, which keeps the wording single-
# sourced; tests/test_api_auth_sweep.py pins the code to the actual raise.
AUTH_REDIRECT_RESPONSES: dict[int | str, dict[str, Any]] = {
    303: {"description": "No valid session; redirect to /login"},
}

INVALID_SCOPE = "Invalid scope"
ADMIN_REQUIRED_DETAIL = "Admin access required."
PERMISSION_DENIED_HTML = "<p class='text-muted'>Permission denied.</p>"

# Documented responses for the routes that confine a caller-supplied path to the
# scope's quadlet directory via ensure_within_quadlet_dir.
PATH_CONFINED_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_REDIRECT_RESPONSES,
    400: {"description": "Path is outside the quadlet directory for the given scope"},
}

# Same, for the ones that also require the editor role.
EDITOR_PATH_CONFINED_RESPONSES: dict[int | str, dict[str, Any]] = {
    **PATH_CONFINED_RESPONSES,
    403: {"description": "Viewer role cannot modify files"},
}


def _log_error_ref(prefix: str, exc: Exception) -> str:
    """Log exc with a short random correlation id and return the id so the
    same reference can be shown to the user without leaking exception detail."""
    ref = secrets.token_hex(3)
    logger.error(f"{prefix} (ref: {ref}): {exc}")
    return ref


def _toast(request: Request, color: str, message: str, status_output=None) -> HTMLResponse:
    """Render the shared toast partial. Callers may set HX-Trigger on the result."""
    return templates.TemplateResponse(request, "partials/toast.html", {
        "color": color,
        "message": message,
        "status_output": status_output,
    })
