"""Location-independent access to the API's source and routes (issue #625).

Tests must not care which module under api/ a handler lives in, so that
api/routes.py can be split into routers without checks silently losing sight
of what moved.
"""
import pathlib

from fastapi.routing import APIRoute

API_DIR = pathlib.Path(__file__).parent.parent / "api"


def read_api_source():
    """Concatenated source of every Python file under api/."""
    return "\n\n".join(
        path.read_text(encoding="utf-8") for path in sorted(API_DIR.rglob("*.py"))
    )


def iter_api_routes(router):
    """Yield every APIRoute reachable from a router, included routers too.

    FastAPI's include_router does not copy routes into the parent. The parent
    holds one wrapper object per included router, so filtering `router.routes`
    for APIRoute misses everything that was included.
    """
    for route in router.routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from iter_api_routes(route.original_router)
