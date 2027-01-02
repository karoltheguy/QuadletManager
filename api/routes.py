"""The app's HTTP and WebSocket routes, assembled from one router per area."""

from fastapi import APIRouter

from api.routers import (
    app_settings,
    auth_pages,
    keys,
    overview,
    quadlets,
    servers,
    snippets,
    themes,
    transfer,
    units,
    users,
    websockets,
)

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
router.include_router(quadlets.router)
router.include_router(transfer.router)
