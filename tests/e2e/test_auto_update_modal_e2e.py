"""The auto-update window: opening, waiting, results and errors (issues #519, #630).

podman contacts every registry, so an answer can take minutes. The tests hold
each answer back and release it themselves, to see the page while it waits.
The markup comes from the app's own templates.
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
CHECKING = "Checking for image updates…"
UPDATING = "Updating…"


def _render(template, **context) -> str:
    env = Environment(loader=FileSystemLoader("templates"), autoescape=True)
    return env.get_template(template).render(server_id=1, **context)


def _results(scope="global", dry_run=True, updated="pending") -> str:
    rows = [{**ROW, "updated": updated}]
    return _render("partials/auto_update.html", dry_run=dry_run, rows=rows,
                   pending=rows if updated == "pending" else [], error=None, scope=scope)


class _Podman:
    """Holds every auto-update request until the test answers it."""

    def __init__(self, page):
        self.page, self.held = page, []
        page.route("**/api/auto-update/**", self.held.append)

    def wait_for_request(self, count=1):
        for _ in range(100):
            if len(self.held) >= count:
                return self.held[count - 1]
            self.page.wait_for_timeout(50)
        raise AssertionError(f"expected {count} request(s), got {len(self.held)}")

    def answer(self, html, count=1, status=200, content_type="text/html"):
        self.wait_for_request(count).fulfill(status=status, content_type=content_type, body=html)


@pytest.fixture
def podman(page: Page):
    """The app with a scanned tree in the sidebar, and podman under control."""
    file_info = {"name": "web.container", "path": "/etc/containers/systemd/web.container"}
    tree = _render("partials/quadlet_tree.html", scanned=True, user_role="editor",
                   data={"global": [file_info], "user": [file_info]})
    page.route("**/api/quadlets/*", lambda route: route.fulfill(content_type="text/html", body=tree))
    goto_app(page)
    page.click("button.nav-item:has-text('Containers')")
    expect(_icon(page)).to_be_visible()
    return _Podman(page)


def _icon(page, scope="global"):
    return page.get_by_role("button", name=f"Check for image updates ({scope} scope)").first


def _window(page):
    return page.locator("#auto-update-modal")


def _expect_waiting(page, message):
    expect(_window(page).get_by_role("status")).to_have_text(message)
    expect(_window(page).locator(".auto-update-hourglass")).to_be_visible()


def _expect_not_waiting(page):
    expect(_window(page).locator(".auto-update-hourglass")).to_be_hidden()
    expect(_window(page).get_by_role("status")).to_have_text("")


def _open_results(page, podman):
    _icon(page).click()
    podman.answer(_results())
    expect(page.locator(".auto-update-table")).to_be_visible()


def test_window_opens_at_once_and_the_results_replace_the_hourglass(page, podman):
    _icon(page).click()
    expect(_window(page).get_by_role("heading")).to_have_text("Auto-update (global scope)")
    _expect_waiting(page, CHECKING)

    podman.answer(_results())
    expect(_window(page).locator(".auto-update-table")).to_contain_text("web-demo.service")
    _expect_not_waiting(page)
    expect(_window(page)).to_have_count(1)
    assert "scope=global" in podman.held[0].request.url


def test_update_shows_the_hourglass_until_its_results_arrive(page, podman):
    _open_results(page, podman)
    page.click("button:text-is('Update 1 unit(s)')")
    _expect_waiting(page, UPDATING)
    expect(page.locator("button:text-is('Update 1 unit(s)')")).to_be_hidden()

    podman.answer(_results(dry_run=False, updated="true"), count=2)
    expect(_window(page)).to_contain_text("Auto-update finished")
    _expect_not_waiting(page)
    expect(page.locator("button:text-is('Update 1 unit(s)')")).to_have_count(0)
    assert podman.held[1].request.method == "POST"


def test_pressing_the_icon_repeatedly_starts_one_check(page, podman):
    for _ in range(3):
        _icon(page).press("Enter")
    podman.wait_for_request()
    page.wait_for_timeout(500)
    assert len(podman.held) == 1
    expect(_window(page)).to_have_count(1)


@pytest.mark.parametrize("stage", ["check", "update"])
def test_a_failure_is_shown_in_the_window(page, podman, stage):
    count = 1
    if stage == "check":
        _icon(page).click()
    else:
        _open_results(page, podman)
        page.click("button:text-is('Update 1 unit(s)')")
        count = 2
    podman.answer('pinging "quay.io": <timeout>', count=count, status=502, content_type="text/plain")

    expect(_window(page).get_by_role("alert")).to_have_text('pinging "quay.io": <timeout>')
    _expect_not_waiting(page)
    expect(page.locator("button:text-is('Update 1 unit(s)')")).to_have_count(0)
    expect(page.locator("#status-toast")).to_be_empty()
    _window(page).get_by_role("button", name="Close").click()
    expect(_window(page)).to_have_count(0)


def test_a_lost_connection_ends_the_waiting(page, podman):
    _icon(page).click()
    podman.wait_for_request().abort()
    expect(_window(page).get_by_role("alert")).to_contain_text("Could not reach QuadletManager")
    _expect_not_waiting(page)


@pytest.mark.parametrize("how", ["button", "escape"])
def test_a_window_closed_during_the_check_stays_closed(page, podman, how):
    _icon(page).click()
    podman.wait_for_request()
    if how == "button":
        _window(page).get_by_role("button", name="Close").click()
    else:
        page.keyboard.press("Escape")
    expect(_window(page)).to_have_count(0)

    podman.answer(_results())
    page.wait_for_timeout(500)
    expect(_window(page)).to_have_count(0)


def test_a_late_answer_does_not_touch_the_next_window(page, podman):
    """Closing one scope's window and opening the other must not mix them up."""
    _icon(page).click()
    podman.wait_for_request()
    page.keyboard.press("Escape")
    _icon(page, "user").click()
    podman.wait_for_request(2)

    podman.answer(_results("global"))
    page.wait_for_timeout(500)
    _expect_waiting(page, CHECKING)
    expect(_window(page).locator("[hx-post]")).to_have_count(0)

    podman.answer(_results("user"), count=2)
    expect(_window(page).locator("[hx-post]")).to_have_attribute("hx-post", "/api/auto-update/1?scope=user")


def test_every_results_column_fits_inside_the_modal(page, podman):
    page.set_viewport_size({"width": 1440, "height": 900})
    _open_results(page, podman)
    modal = page.locator("#auto-update-modal .modal-content").bounding_box()
    wrap = page.locator(".auto-update-table-wrap")
    assert wrap.evaluate("el => el.scrollWidth <= el.clientWidth"), "table scrolls sideways"
    for header in ("Policy", "Updated"):
        box = page.locator(f".auto-update-table th:has-text('{header}')").bounding_box()
        assert box["x"] + box["width"] <= modal["x"] + modal["width"], f"{header} is cut off"


def test_modal_stays_inside_a_narrow_viewport(page, podman):
    _open_results(page, podman)
    page.set_viewport_size({"width": 700, "height": 900})
    modal = page.locator("#auto-update-modal .modal-content").bounding_box()
    assert modal["x"] >= 0 and modal["x"] + modal["width"] <= 700
