"""A saved quadlet name cannot inject a CSS selector (#598, guarding #509).

restoreQuadletSelection used to concatenate the stem saved in localStorage
into a querySelector string and click the match. A file named
`x"],a.profile-menu-item,[x="` then clicked the logout link on every load,
and a lone `"` threw inside the htmx:afterSwap handler.

The e2e app seeds no quadlets, so the tree request is answered with one
harmless tree button; that swap drives the real afterSwap path. The app runs
with DEV_AUTO_LOGIN, so a logout cannot be seen as a redirect to /login:
requests to /logout are recorded instead.
"""
import json

import pytest

try:
    from playwright.sync_api import Page
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False
    import typing
    Page = typing.Any

from tests.e2e.app_page import goto_app
from tests.e2e.console_errors import app_console_errors

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="Playwright is not installed in this environment"),
]

_TREE_PARTIAL = (
    '<ul><li><button type="button" class="quadlet-tree-btn" '
    'data-stem="web" data-server-id="1">web.container</button></li></ul>'
)


@pytest.mark.parametrize("stem", ['x"],a.profile-menu-item,[x="', '"'], ids=["selector-list", "lone-quote"])
def test_saved_stem_cannot_inject_a_selector(page: Page, stem):
    goto_app(page)

    logout_requests = []

    def _record_logout(route):
        logout_requests.append(route.request.url)
        route.fulfill(status=204, body="")

    page.route("**/logout", _record_logout)
    page.route("**/api/quadlets/*", lambda route: route.fulfill(
        status=200, content_type="text/html", body=_TREE_PARTIAL,
    ))
    page.evaluate(
        "saved => localStorage.setItem('qm-selected-quadlet', saved)",
        json.dumps({"stem": stem, "serverId": 1}),
    )
    page._console_logs.clear()

    page.reload(wait_until="domcontentloaded")
    page.locator(".quadlet-tree-btn").first.wait_for(state="attached")
    page.wait_for_timeout(500)

    assert not logout_requests, f"the saved stem clicked the logout link: {logout_requests}"
    errors = app_console_errors(page._console_logs)
    assert not errors, "\n".join(errors)
