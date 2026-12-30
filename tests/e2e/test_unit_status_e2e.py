"""The inspector follows a starting unit by itself, and notifications wait for it (#651).

The answers are rendered by the app's own `render_status`, so the browser runs
the markup that production sends.
"""
import pytest

from api.routers.units import render_status
from tests.e2e.app_page import goto_app
from tests.e2e.test_quadlet_lint_e2e import render_editor_pane

pytest.importorskip("playwright", reason="Playwright is not installed in this environment")

pytestmark = pytest.mark.e2e

STARTING = "activating (start)"
RUNNING = "active (running)"
FAILED = "failed (Result: exit-code)"
STOPPED = "inactive (dead)"


class _Unit:
    """Serves one unit's status, in the given order; the last one repeats."""

    def __init__(self, page, name, states):
        self.states, self.reads, self.name = list(states), 0, name
        page.route(f"**/api/systemctl/**unit={name}.service**", self._answer)
        pane = render_editor_pane(f"{name}.container", "[Container]\nImage=nginx\n")
        page.route(f"**/api/file/**name={name}.container**", lambda route: route.fulfill(content_type="text/html", body=pane))

    def _answer(self, route):
        self.reads += 1
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        response = render_status(1, f"{self.name}.service", "global", f"● {self.name}.service\n     Active: {state}\n")
        route.fulfill(content_type="text/html", headers={"X-Unit-State": response.headers["X-Unit-State"]}, body=response.body.decode())

    def open(self, page):
        page.evaluate(
            "(name) => htmx.ajax('GET', `/api/file/1?path=/etc/containers/systemd/${name}.container"
            "&scope=global&name=${name}.container`, {target: '#editor-pane', swap: 'outerHTML'})",
            self.name,
        )


def _status_shows(page, text):
    page.wait_for_function("(text) => document.getElementById('systemd-status')?.textContent.includes(text)", arg=text, timeout=10_000)


@pytest.fixture
def app(page):
    goto_app(page)
    page.click("button.nav-item:has-text('Containers')")
    page.evaluate("""() => {
        window.sent = [];
        window.Notification = function(title, options) { window.sent.push(title + ': ' + options.body); };
        window.Notification.permission = 'granted';
    }""")
    return page


def test_status_follows_a_starting_unit_and_then_stops_asking(app):
    unit = _Unit(app, "web", [STARTING, STARTING, RUNNING])
    unit.open(app)
    _status_shows(app, STARTING)
    _status_shows(app, RUNNING)
    app.wait_for_timeout(3000)
    assert unit.reads == 3, "a settled unit must not be polled"


def test_opening_another_file_stops_following_the_first_unit(app):
    first, second = _Unit(app, "web", [STARTING]), _Unit(app, "db", [RUNNING])
    first.open(app)
    _status_shows(app, "web.service")
    second.open(app)
    _status_shows(app, "db.service")
    reads = first.reads
    app.wait_for_timeout(3000)
    assert first.reads == reads
    assert "db.service" in app.text_content("#systemd-status")


@pytest.mark.parametrize(("outcome", "notification"), [
    pytest.param(RUNNING, "Success: Quadlet web started successfully", id="started"),
    pytest.param(FAILED, "Error: Quadlet web failed", id="failed"),
])
def test_notification_waits_until_the_start_has_ended(app, outcome, notification):
    unit = _Unit(app, "web", [STARTING])
    unit.open(app)
    _status_shows(app, STARTING)
    app.click("#systemctl-actions button:text-is('Start')")
    app.wait_for_timeout(6000)  # past the first check, 5 seconds after the click
    assert app.evaluate("window.sent") == []

    unit.states = [outcome]
    app.wait_for_function("() => window.sent.length > 0", timeout=8000)
    sent = app.evaluate("window.sent")
    assert len(sent) == 1
    assert sent[0].startswith(notification)


def test_stopping_a_starting_unit_sends_no_failure(app):
    unit = _Unit(app, "web", [STARTING])
    unit.open(app)
    _status_shows(app, STARTING)
    app.click("#systemctl-actions button:text-is('Start')")
    unit.states = [STOPPED]
    app.click("#systemctl-actions button:text-is('Stop')")
    app.wait_for_timeout(6000)
    assert app.evaluate("window.sent") == []


# --- A check starts only once the request is accepted (#652) -----------------

SAVED = {"headers": {"HX-Trigger": "quadlet-saved"}, "body": '<div class="toast-msg toast-green">Saved!</div>'}
REJECTED = {"body": '<div class="toast-msg toast-red">Validation error: missing Image=</div>'}


def _save(page, answer):
    page.route("**/api/save", lambda route: route.fulfill(content_type="text/html", **answer))
    page.evaluate("htmx.trigger('#save-form', 'submit')")


@pytest.mark.parametrize("state", [RUNNING, STOPPED], ids=["running", "stopped"])
def test_a_rejected_save_sends_no_notification(app, state):
    unit = _Unit(app, "web", [state])
    unit.open(app)
    _status_shows(app, state)
    _save(app, REJECTED)
    app.wait_for_timeout(6000)
    assert app.evaluate("window.sent") == []


def test_an_accepted_save_sends_its_notification(app):
    unit = _Unit(app, "web", [RUNNING])
    unit.open(app)
    _status_shows(app, RUNNING)
    _save(app, SAVED)
    app.wait_for_function("() => window.sent.length > 0", timeout=8000)
    assert app.evaluate("window.sent") == ["Success: Quadlet web started successfully"]


def test_a_start_that_fails_at_once_sends_no_second_message(app):
    unit = _Unit(app, "web", [STOPPED])
    unit.open(app)
    _status_shows(app, STOPPED)
    app.route("**/api/systemctl/1?action=start**", lambda route: route.fulfill(status=502, content_type="text/html", body="Job for web.service failed."))
    app.click("#systemctl-actions button:text-is('Start')")
    app.wait_for_function("() => document.body.textContent.includes('Job for web.service failed.')")
    app.wait_for_timeout(6000)
    assert app.evaluate("window.sent") == []


@pytest.fixture
def slow_start(app):
    """Click Start and hold its answer back; returns the unit and a function that sends the answer."""
    unit = _Unit(app, "web", [STOPPED])
    unit.open(app)
    _status_shows(app, STOPPED)
    held = []
    app.route("**/api/systemctl/1?action=start**", held.append)
    with app.expect_request("**/api/systemctl/1?action=start**"):
        app.click("#systemctl-actions button:text-is('Start')")

    def answer():
        with app.expect_response("**/api/systemctl/1?action=start**"):
            held[0].fulfill(content_type="text/html", body="starting")

    return unit, answer


def test_a_late_start_answer_after_stop_sends_no_failure(app, slow_start):
    _, answer = slow_start
    app.click("#systemctl-actions button:text-is('Stop')")
    answer()
    app.wait_for_timeout(6000)
    assert app.evaluate("window.sent") == []


def test_a_start_is_still_notified_after_opening_another_file(app, slow_start):
    unit, answer = slow_start
    other = _Unit(app, "db", [RUNNING])
    other.open(app)
    _status_shows(app, "db.service")
    unit.states = [RUNNING]
    answer()
    app.wait_for_function("() => window.sent.length > 0", timeout=8000)
    assert app.evaluate("window.sent") == ["Success: Quadlet web started successfully"]
