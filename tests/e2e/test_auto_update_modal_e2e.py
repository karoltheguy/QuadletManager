"""The auto-update modal shows every column of its results table (issue #519).

The default modal is a third of the screen wide, which cut off the Policy and
Updated columns. Updated is the one that says pending, true or rolled back.
"""
import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import Page, expect

from tests.e2e.app_page import goto_app

pytestmark = pytest.mark.e2e

ROW = {
    "unit": "web-demo.service",
    "container": "systemd-web-demo",
    "image": "quay.io/quay/busybox:latest",
    "policy": "registry",
    "updated": "pending",
}


def _preview_html() -> str:
    env = Environment(loader=FileSystemLoader("templates"), autoescape=True)
    return env.get_template("partials/auto_update.html").render(
        dry_run=True, rows=[ROW], pending=[ROW], error=None, scope="global", server_id=1
    )


def _open_preview(page: Page):
    goto_app(page)
    page.route(
        "**/api/auto-update/**",
        lambda route: route.fulfill(status=200, headers={"Content-Type": "text/html"}, body=_preview_html()),
    )
    page.evaluate(
        "() => htmx.ajax('GET', '/api/auto-update/1/preview?scope=global',"
        " {target: 'body', swap: 'beforeend'})"
    )
    expect(page.locator("#auto-update-modal")).to_be_visible()


def test_every_results_column_fits_inside_the_modal(page: Page):
    page.set_viewport_size({"width": 1440, "height": 900})
    _open_preview(page)
    modal = page.locator("#auto-update-modal .modal-content").bounding_box()
    wrap = page.locator(".auto-update-table-wrap")
    assert wrap.evaluate("el => el.scrollWidth <= el.clientWidth"), "table scrolls sideways"
    for header in ("Policy", "Updated"):
        box = page.locator(f".auto-update-table th:has-text('{header}')").bounding_box()
        assert box["x"] + box["width"] <= modal["x"] + modal["width"], f"{header} is cut off"


def test_modal_stays_inside_a_narrow_viewport(page: Page):
    page.set_viewport_size({"width": 700, "height": 900})
    _open_preview(page)
    modal = page.locator("#auto-update-modal .modal-content").bounding_box()
    assert modal["x"] >= 0 and modal["x"] + modal["width"] <= 700
