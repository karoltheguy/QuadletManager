"""The /embed/editor frame answers its postMessage bridge (#600).

A harness on the dashboard page appends <iframe src="/embed/editor"> and
drives the frame the way #601's editor.js will: wait for `ready`, then
`load`, `getValue`, `setMarkers`, `setTheme` and `layout`, and listen for
`change`. Messages from anything but the parent window are ignored.
"""
import re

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

CONTENT = "[Container]\nImage=nginx\n"

_MOUNT = """() => {
    window.__qmMessages = [];
    window.addEventListener('message', (event) => {
        if (event.source === document.getElementById('qm-embed-test')?.contentWindow
                && event.data && event.data.qm === 'editor') {
            window.__qmMessages.push(event.data);
        }
    });
    const frame = document.createElement('iframe');
    frame.id = 'qm-embed-test';
    frame.src = '/embed/editor';
    frame.width = '800';
    frame.height = '400';
    document.body.appendChild(frame);
}"""

_SEND = """(msg) => document.getElementById('qm-embed-test').contentWindow
    .postMessage(Object.assign({ qm: 'editor', v: 1 }, msg), location.origin)"""


class Harness:
    def __init__(self, page):
        self.page = page
        page.evaluate(_MOUNT)
        page.wait_for_function("() => window.__qmMessages.some(m => m.type === 'ready')", timeout=20000)
        self.frame = page.frame(url=re.compile(r"/embed/editor"))

    def send(self, **msg):
        self.page.evaluate(_SEND, msg)

    def messages(self, kind):
        return self.page.evaluate("(kind) => window.__qmMessages.filter(m => m.type === kind)", kind)

    def value(self, request_id):
        self.send(type="getValue", id=request_id)
        self.page.wait_for_function(
            "(id) => window.__qmMessages.some(m => m.type === 'value' && m.id === id)", arg=request_id,
        )
        return [m for m in self.messages("value") if m["id"] == request_id][0]["content"]

    def load(self, file_name="web.container", content=CONTENT, theme="vs-dark"):
        self.send(type="load", fileName=file_name, content=content, language="ini", theme=theme)
        self.frame.wait_for_function(
            "(fileName) => monaco.editor.getModels().some(m => m.uri.path.endsWith('/' + fileName))",
            arg=file_name,
        )

    def markers(self, owner):
        return self.frame.evaluate(
            "(owner) => monaco.editor.getModelMarkers({ owner }).map(m => "
            "({ code: (m.code && m.code.value) || m.code, message: m.message }))",
            owner,
        )


@pytest.fixture
def harness(page: Page):
    goto_app(page)
    return Harness(page)


def test_load_then_get_value_round_trips(harness):
    harness.load()
    assert harness.value(1) == CONTENT


def test_get_value_before_load_answers_empty(harness):
    assert harness.value(7) == ""


def test_typing_reports_a_change(harness):
    harness.load()
    harness.frame.click(".monaco-editor .view-lines")
    harness.page.keyboard.type("x")
    harness.page.wait_for_function("() => window.__qmMessages.some(m => m.type === 'change')")
    assert "x" in harness.value(2)


def test_reloading_the_same_file_replaces_the_model(harness):
    harness.load()
    harness.load(content="[Container]\nImage=redis\n")
    assert harness.value(3) == "[Container]\nImage=redis\n"
    assert harness.frame.evaluate("() => monaco.editor.getModels().length") == 1

    harness.frame.click(".monaco-editor .view-lines")
    harness.page.keyboard.type("y")
    harness.page.wait_for_timeout(300)
    assert len(harness.messages("change")) == 1, "one listener, however many loads"


def test_quadlet_lint_sees_the_real_file_name(harness):
    harness.load(content="[Container]\nImage=nginx\n\n[Volume]\n")
    harness.frame.wait_for_function(
        "() => monaco.editor.getModelMarkers({ owner: 'quadlet-lint' }).length > 0", timeout=10000,
    )
    codes = [m["code"] for m in harness.markers("quadlet-lint")]
    assert "QL050" in codes, codes


def test_set_markers_only_for_the_quadlet_owner(harness):
    harness.load(content="[Container]\nImag=nginx\n")
    harness.frame.wait_for_function(
        "() => monaco.editor.getModelMarkers({ owner: 'quadlet-lint' }).length > 0", timeout=10000,
    )
    lint_before = harness.markers("quadlet-lint")
    marker = {"severity": "error", "message": "server says no", "startLineNumber": 2,
              "startColumn": 1, "endLineNumber": 2, "endColumn": 11}

    harness.send(type="setMarkers", owner="quadlet", markers=[marker])
    harness.send(type="setMarkers", owner="quadlet-lint", markers=[])
    harness.page.wait_for_timeout(300)

    assert [m["message"] for m in harness.markers("quadlet")] == ["server says no"]
    assert harness.markers("quadlet-lint") == lint_before


def test_set_theme_switches_monaco(harness):
    harness.load(theme="vs-dark")
    harness.frame.wait_for_selector(".monaco-editor.vs-dark")
    harness.send(type="setTheme", theme="vs")
    harness.frame.wait_for_selector(".monaco-editor.vs")
    harness.send(type="setTheme", theme="hc-black")
    harness.send(type="layout")
    harness.page.wait_for_timeout(300)
    assert harness.frame.locator(".monaco-editor.vs").count() == 1


def test_messages_not_from_the_parent_are_ignored(harness):
    harness.load()
    # Posted by the frame to itself: the source is not window.parent.
    harness.frame.evaluate(
        "() => window.postMessage({ qm: 'editor', v: 1, type: 'load', fileName: 'evil.container',"
        " content: 'self' }, location.origin)"
    )
    harness.page.wait_for_timeout(300)
    assert harness.value(4) == CONTENT


def test_messages_from_another_origin_are_ignored(harness):
    harness.load()
    helper = (
        "<!DOCTYPE html><script>parent.frames[0].postMessage({ qm: 'editor', v: 1, type: 'load',"
        " fileName: 'evil.container', content: 'forged' }, '*');"
        " parent.postMessage({ qmHelperDone: true }, '*');</script>"
    )
    harness.page.route("**/qm-forged-origin-helper", lambda route: route.fulfill(
        status=200, content_type="text/html", body=helper,
        headers={"Content-Security-Policy": "script-src 'unsafe-inline'"},
    ))
    harness.page.evaluate("""() => new Promise((resolve) => {
        window.addEventListener('message', (e) => { if (e.data && e.data.qmHelperDone) resolve(); });
        const helper = document.createElement('iframe');
        helper.setAttribute('sandbox', 'allow-scripts');
        helper.src = '/qm-forged-origin-helper';
        document.body.appendChild(helper);
    })""")
    harness.page.wait_for_timeout(300)
    assert harness.value(5) == CONTENT


def test_no_console_errors(harness):
    harness.load()
    harness.send(type="layout")
    harness.page.wait_for_timeout(300)
    errors = app_console_errors(harness.page._console_logs)
    assert not errors, "\n".join(errors)
