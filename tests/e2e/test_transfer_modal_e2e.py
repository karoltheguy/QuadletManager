"""The "Transfer to..." window: menu item, checks, copy and result (#532).

The app under test has no reachable hosts, so the tests answer the transfer
requests themselves, with markup from the app's own templates. Each copy is held
back until the test releases it, to see the window while it waits.
"""
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import Page, expect

from tests.e2e.app_page import goto_app
from tests.e2e.console_errors import app_console_errors

pytestmark = pytest.mark.e2e

DIRECTORY = "/etc/containers/systemd"
PATH = f"{DIRECTORY}/web.container"
BETA, GAMMA = 2, 3


def _render(template, **context) -> str:
    env = Environment(loader=FileSystemLoader("templates"), autoescape=True)
    return env.get_template(f"partials/{template}.html").render(**context)


def _plan(exists=False):
    return SimpleNamespace(
        file_name="web.container", dest_name="Beta", dest_path=PATH, exists=exists, missing=["db.volume"],
        references=SimpleNamespace(volumes=["cache"], host_paths=[]))


def _result() -> str:
    result = SimpleNamespace(unit_name="web.service", loaded=True, is_template=False, check_failed=False)
    return _render("transfer_result", plan=_plan(), result=result)


def _html(body):
    return lambda route: route.fulfill(content_type="text/html", body=body)


def _tree(role="editor") -> str:
    files = [{"name": name, "path": f"{DIRECTORY}/{name}"} for name in ("web.container", "app.pod", "data.volume")]
    return _render("quadlet_tree", scanned=True, server_id=1, user_role=role, data={"global": files, "user": []})


class _Transfer:
    """Answers the window's requests: plans by destination, copies when released."""

    def __init__(self, page):
        self.page, self.plans, self.copies = page, {BETA: _plan()}, []
        page.route("**/api/quadlets/*", _html(_tree()))
        page.route("**/api/modal/transfer?*", _html(_render(
            "modal_transfer", server_id=1, source_name="Alpha", path=PATH, scope="global",
            file_name="web.container", destinations=[(BETA, "Beta"), (GAMMA, "Gamma")])))
        page.route("**/api/transfer/plan?*", self._answer_plan)
        page.route("**/api/transfer", self.copies.append)

    def _answer_plan(self, route):
        dest = int(parse_qs(urlparse(route.request.url).query)["dest_server_id"][0])
        if dest in self.plans:
            _html(_render("transfer_plan", plan=self.plans[dest]))(route)
        else:
            route.fulfill(status=500, content_type="text/plain", body="boom")

    def start_copy(self):
        _open(self.page)
        _choose(self.page, "Beta")
        _submit(self.page).click()
        expect(_waiting(self.page)).to_have_text("Copying…")
        assert len(self.copies) == 1
        return self.copies[0]


@pytest.fixture
def transfer(page: Page):
    answers = _Transfer(page)
    goto_app(page)
    page.click("button.nav-item:has-text('Containers')")
    return answers


def _menu(page, name="web.container"):
    page.locator(f".quadlet-tree-btn[data-path='{DIRECTORY}/{name}']").first.click(button="right")
    menu = page.locator(".context-menu")
    expect(menu).to_be_visible()
    return menu


def _window(page):
    return page.locator("#transfer-modal")


def _submit(page):
    return _window(page).get_by_role("button", name="Transfer", exact=True)


def _waiting(page):
    return _window(page).locator(".transfer-waiting")


def _open(page):
    _menu(page).get_by_text("Transfer to…").click()
    expect(_window(page).get_by_role("heading")).to_have_text("Transfer web.container")


def _choose(page, server):
    page.get_by_label("Destination server").select_option(label=server)
    expect(_waiting(page)).not_to_have_text("Checking the destination…")


def test_a_copy_goes_from_the_menu_to_a_result_that_stays(page, transfer):
    _open(page)
    expect(page.get_by_label("Destination server")).to_be_focused()
    expect(_submit(page)).to_be_disabled()

    _choose(page, "Beta")
    expect(_window(page)).to_contain_text(PATH)
    expect(_window(page)).to_contain_text("db.volume")
    _submit(page).click()
    expect(_waiting(page)).to_have_text("Copying…")
    expect(_submit(page)).to_be_disabled()

    sent = parse_qs(transfer.copies[0].request.post_data)
    assert sent == {"source_server_id": ["1"], "dest_server_id": [str(BETA)], "path": [PATH], "scope": ["global"]}
    _html(_result())(transfer.copies[0])
    expect(_window(page)).to_contain_text("Copied web.container to Beta.")
    expect(page.locator("#transfer-dest")).to_have_count(0)
    assert not app_console_errors(page._console_logs)

    _window(page).get_by_role("button", name="Close").click()
    expect(_window(page)).to_have_count(0)


@pytest.mark.parametrize("how", ["escape", "backdrop", "cancel"])
def test_the_window_cannot_be_closed_during_a_copy(page, transfer, how):
    copy = transfer.start_copy()
    if how == "escape":
        page.keyboard.press("Escape")
    elif how == "backdrop":
        _window(page).click(position={"x": 5, "y": 5})
    else:
        expect(_window(page).get_by_role("button", name="Cancel")).to_be_disabled()
        # Dispatched: a real click would wait for the button to be enabled.
        _window(page).get_by_role("button", name="Cancel").dispatch_event("click")
    expect(_waiting(page)).to_have_text("Copying…")

    _html(_result())(copy)
    expect(_window(page)).to_contain_text("Copied web.container to Beta.")
    page.keyboard.press("Escape")
    expect(_window(page)).to_have_count(0)


def test_a_lost_copy_request_is_reported_and_the_window_can_close(page, transfer):
    transfer.start_copy().abort()
    expect(_waiting(page)).to_contain_text("Check the destination before trying again.")
    _window(page).get_by_role("button", name="Cancel").click()
    expect(_window(page)).to_have_count(0)


def test_a_name_already_taken_cannot_be_submitted(page, transfer):
    transfer.plans[BETA] = _plan(exists=True)
    _open(page)
    _choose(page, "Beta")
    expect(_window(page).get_by_role("alert")).to_contain_text("already exists on Beta")
    expect(_submit(page)).to_be_disabled()


def test_a_failed_check_disables_the_previous_plan(page, transfer):
    _open(page)
    _choose(page, "Beta")
    expect(_submit(page)).to_be_enabled()
    _choose(page, "Gamma")
    expect(_waiting(page)).to_contain_text("Could not check that server.")
    expect(_submit(page)).to_be_disabled()


@pytest.mark.parametrize("name,role,offered", [
    ("web.container", "editor", 1), ("app.pod", "editor", 1),
    ("data.volume", "editor", 0), ("web.container", "viewer", 0),
])
def test_the_menu_offers_transfer_only_where_it_works(page, transfer, name, role, offered):
    page.route("**/api/quadlets/*", _html(_tree(role)))
    page.reload()
    page.click("button.nav-item:has-text('Containers')")
    expect(_menu(page, name).get_by_text("Transfer to…")).to_have_count(offered)
