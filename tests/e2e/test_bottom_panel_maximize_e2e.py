"""Maximizing the Terminal/Logs panel vertically (issue #581).

▲ makes the bottom panel take the full height of the Containers workspace,
hiding the editor and inspector; ▼ restores the previous height. It combines
with ◀ (full width) and is left by minimizing.
"""
import pytest
from playwright.sync_api import Page, expect

from tests.e2e.app_page import goto_app
from tests.e2e.editor_frame import editor_value, wait_for_editor
from tests.e2e.test_expandable_inspector import MOCK_EDITOR_HTML

pytestmark = pytest.mark.e2e

MAXIMIZE = "#bottom-panel-maximize-btn"
EXPAND = "#bottom-panel-expand-btn"
MINIMIZE = "#bottom-panel-minimize-btn"
PANEL = "#bottom-panel"
TOLERANCE = 2

def _goto(page: Page):
    goto_app(page)
    page.click("button.nav-item:has-text('Containers')")
    page.wait_for_selector("#inspector", state="visible")
    page.evaluate("openBottomPanel('terminal')")
    expect(page.locator(PANEL)).to_be_visible()


def _box(page: Page, selector: str) -> dict:
    box = page.locator(selector).bounding_box()
    assert box is not None, f"{selector} has no bounding box"
    return box


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= TOLERANCE


def _load_editor(page: Page):
    page.route(
        "**/api/file/**",
        lambda route: route.fulfill(status=200, headers={"Content-Type": "text/html"}, body=MOCK_EDITOR_HTML),
    )
    page.evaluate(
        "() => htmx.ajax('GET',"
        " '/api/file/1?path=/etc/containers/systemd/test.container&scope=global&name=test.container',"
        " {target: '#editor-pane', swap: 'outerHTML'})"
    )
    return wait_for_editor(page)


def test_maximize_button_starts_in_restore_state(page: Page):
    _goto(page)
    btn = page.locator(MAXIMIZE)
    expect(btn).to_be_visible()
    expect(btn).to_have_attribute("title", "Maximize panel")
    expect(btn).to_have_attribute("aria-label", "Maximize panel")
    assert btn.get_attribute("onclick") is None


def test_maximize_fills_the_workspace_and_keeps_the_sidebar(page: Page):
    _goto(page)
    nav, before = _box(page, "#navigator"), _box(page, PANEL)

    page.click(MAXIMIZE)

    expect(page.locator(".workspace-row")).not_to_be_visible()
    expect(page.locator("#navigator")).to_be_visible()
    expect(page.locator("#bottom-panel-resize-handle")).not_to_be_visible()
    after = _box(page, PANEL)
    assert _close(after["y"], nav["y"]), f"panel top {after['y']} != workspace top {nav['y']}"
    assert _close(after["y"] + after["height"], before["y"] + before["height"])
    assert _close(after["x"], before["x"]), "maximize alone must not widen the panel"
    btn = page.locator(MAXIMIZE)
    expect(btn).to_have_attribute("title", "Restore panel height")
    expect(btn).to_have_attribute("aria-label", "Restore panel height")


def test_restore_brings_back_the_previous_height(page: Page):
    _goto(page)
    before = _box(page, PANEL)

    page.click(MAXIMIZE)
    page.click(MAXIMIZE)

    expect(page.locator(".workspace-row")).to_be_visible()
    expect(page.locator("#bottom-panel-resize-handle")).to_be_visible()
    after = _box(page, PANEL)
    assert _close(after["height"], before["height"]), f"{after['height']} != {before['height']}"
    expect(page.locator(MAXIMIZE)).to_have_attribute("title", "Maximize panel")


def test_maximize_with_expand_fills_everything_below_the_top_bar(page: Page):
    _goto(page)
    nav = _box(page, "#navigator")

    page.click(EXPAND)
    page.click(MAXIMIZE)

    expect(page.locator("#navigator")).not_to_be_visible()
    box = _box(page, PANEL)
    assert _close(box["x"], nav["x"]) and _close(box["y"], nav["y"])

    page.click(MAXIMIZE)
    expect(page.locator("#navigator")).to_be_visible()
    expect(page.locator(".workspace-row")).to_be_visible()


def test_minimize_leaves_maximized_mode(page: Page):
    _goto(page)
    page.click(MAXIMIZE)

    page.click(MINIMIZE)

    expect(page.locator(".workspace-row")).to_be_visible()
    assert not page.evaluate("document.body.classList.contains('bottom-panel-maximized')")
    page.click(MINIMIZE)  # reopen
    expect(page.locator(".workspace-row")).to_be_visible()
    expect(page.locator(MAXIMIZE)).to_have_attribute("title", "Maximize panel")


def test_maximized_state_survives_reload_and_a_monitor_round_trip(page: Page):
    _goto(page)
    page.click(MAXIMIZE)

    page.reload()
    page.wait_for_selector(PANEL, state="visible")
    expect(page.locator(".workspace-row")).not_to_be_visible()

    page.click("button.nav-item:has-text('Monitor')")
    page.click("button.nav-item:has-text('Containers')")
    expect(page.locator(".workspace-row")).not_to_be_visible()
    expect(page.locator(MAXIMIZE)).to_have_attribute("title", "Restore panel height")


def test_other_views_are_unaffected(page: Page):
    _goto(page)
    page.click("button.nav-item:has-text('Monitor')")
    plain = _box(page, ".monitoring-pane")

    page.click("button.nav-item:has-text('Containers')")
    page.click(MAXIMIZE)
    page.click("button.nav-item:has-text('Monitor')")

    box = _box(page, ".monitoring-pane")
    assert all(_close(box[k], plain[k]) for k in ("x", "y", "width", "height")), (box, plain)


def test_terminal_refits_on_maximize_and_restore(page: Page):
    _goto(page)
    # A terminal session stand-in whose fit addon counts calls. fitActiveTerminal()
    # fits the active tab's addon; a real session needs a live container.
    page.evaluate("""async () => {
        const { state, _terminalTabs } = await import('@qm/state');
        window._fitCalls = 0;
        state._activeTerminalTabKey = 'probe';
        _terminalTabs.set('probe', { fitAddon: { fit() { window._fitCalls += 1; } } });
    }""")

    page.click(MAXIMIZE)
    maximized = page.evaluate("window._fitCalls")
    page.click(MAXIMIZE)

    assert maximized > 0, "terminal was not refit on maximize"
    assert page.evaluate("window._fitCalls") > maximized, "terminal was not refit on restore"


def test_editor_keeps_unsaved_changes_and_relayouts_on_restore(page: Page):
    _goto(page)
    frame = _load_editor(page)
    frame.evaluate("() => monaco.editor.getModels()[0].setValue('[Container]\\nImage=unsaved\\n')")
    # The editor lives in the frame (#601): count the layout requests it receives.
    frame.evaluate("""() => {
        window._layoutCalls = 0;
        window.addEventListener('message', (e) => {
            if (e.data && e.data.type === 'layout') window._layoutCalls += 1;
        });
    }""")

    page.click(MAXIMIZE)
    page.click(MAXIMIZE)

    assert editor_value(frame) == "[Container]\nImage=unsaved\n"
    frame.wait_for_function("() => window._layoutCalls > 0", timeout=5_000)
    assert _box(page, "#editor-container")["height"] > 0
    assert frame.evaluate(
        "() => document.querySelector('.monaco-editor').getBoundingClientRect().height") > 0


def test_loading_a_file_keeps_the_panel_maximized(page: Page):
    _goto(page)
    page.click(MAXIMIZE)

    _load_editor(page)

    expect(page.locator(".workspace-row")).not_to_be_visible()
    expect(page.locator(MAXIMIZE)).to_have_attribute("title", "Restore panel height")
