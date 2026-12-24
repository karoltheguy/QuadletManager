"""The dashboard's editor runs in the /embed/editor iframe (#601).

Opening a quadlet mounts `iframe.editor-frame` in #editor-container. The
dashboard talks to it only over the #600 message bridge: edits mark the pane
dirty, Validate places server markers in the frame, Save posts the frame's
content, the theme follows the app, and a drag over the frame still resizes.
The main document has no Monaco globals left to reach.
"""
import json
from urllib.parse import parse_qs

import pytest

from tests.e2e.app_page import goto_app
from tests.e2e.console_errors import app_console_errors
from tests.e2e.editor_frame import (
    editor_markers,
    editor_theme,
    editor_value,
    type_in_editor,
    wait_for_editor,
)
from tests.e2e.test_quadlet_lint_e2e import render_editor_pane

NAME = "web.container"
CONTENT = "[Container]\nImage=nginx\nPublishPort=80\n"


def _open(page, saved=None):
    html = render_editor_pane(NAME, CONTENT)
    page.route("**/api/file/**", lambda route: route.fulfill(
        status=200, headers={"Content-Type": "text/html"}, body=html))
    page.route("**/api/validate/**", lambda route: route.fulfill(
        status=200, headers={"Content-Type": "application/json"},
        body=json.dumps({"valid": False, "issues": [
            {"key": "PublishPort", "level": "error", "message": "port is taken"}]})))

    def _save(route):
        if saved is not None:
            saved.append(parse_qs(route.request.post_data or "").get("content", [""])[0])
        route.fulfill(status=200, headers={"Content-Type": "text/html"}, body="saved")

    page.route("**/api/save", _save)
    goto_app(page)
    page.click("[data-tab='containers']")
    page.evaluate(
        "(name) => htmx.ajax('GET', `/api/file/1?path=/etc/containers/systemd/${name}"
        "&scope=global&name=${name}`, {target: '#editor-pane', swap: 'outerHTML'})",
        NAME,
    )
    return wait_for_editor(page, NAME)


@pytest.mark.e2e
def test_opening_a_file_mounts_the_framed_editor(page):
    frame = _open(page)
    assert page.locator("#editor-container iframe.editor-frame").count() == 1
    assert editor_value(frame) == CONTENT
    assert page.evaluate("() => [typeof window.editor, typeof window.monaco]") == ["undefined", "undefined"]
    # #602: the main document does not load Monaco's AMD loader or quadlet-lint.
    assert page.evaluate("() => [typeof window.require, typeof window.define]") == ["undefined", "undefined"]
    assert page.evaluate(
        "() => performance.getEntriesByType('resource').filter(e => /vendor\\/monaco|quadlet_lint/.test(e.name)).length"
    ) == 0
    assert not app_console_errors(page._console_logs)


@pytest.mark.e2e
def test_an_edit_in_the_frame_marks_the_pane_unsaved(page):
    frame = _open(page)
    assert page.locator("#unsaved-indicator").is_hidden()
    type_in_editor(frame, "# note\n")
    page.wait_for_selector("#unsaved-indicator", state="visible", timeout=5_000)


@pytest.mark.e2e
def test_validate_places_server_markers_in_the_frame(page):
    frame = _open(page)
    page.click("#validate-btn")
    frame.wait_for_function(
        "() => monaco.editor.getModelMarkers({ owner: 'quadlet' }).length > 0", timeout=10_000)
    markers = editor_markers(frame, "quadlet")
    assert [(m["line"], m["message"]) for m in markers] == [(3, "port is taken")]
    assert page.locator("#validation-results").inner_text().strip() == "error: port is taken"


@pytest.mark.e2e
def test_save_posts_the_frame_content(page):
    saved = []
    frame = _open(page, saved)
    type_in_editor(frame, "# edited\n")
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response("**/api/save"):
        page.click("#save-btn")
    assert saved == ["# edited\n" + CONTENT]


@pytest.mark.e2e
def test_the_frame_follows_the_app_theme(page):
    frame = _open(page)
    start = editor_theme(frame)
    assert start in ("vs", "vs-dark")
    page.click("[data-action='toggle-theme']")
    flipped = "vs" if start == "vs-dark" else "vs-dark"
    frame.wait_for_function(
        "(want) => document.querySelector('.monaco-editor').classList.contains(want)"
        " && !document.querySelector('.monaco-editor').classList.contains(want === 'vs' ? 'vs-dark' : 'vs')",
        arg=flipped, timeout=5_000)


@pytest.mark.e2e
def test_a_drag_over_the_frame_still_resizes(page):
    _open(page)
    handle = page.locator("#resize-handle-left").bounding_box()
    frame_box = page.locator("#editor-container iframe.editor-frame").bounding_box()
    target_x = frame_box["x"] + 120
    page.mouse.move(handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2)
    page.mouse.down()
    # Steps put mousemove events over the frame. Chromium keeps a started drag
    # on the parent anyway, so the rule itself is checked mid-drag: other
    # browsers would hand those events to the frame.
    page.mouse.move(target_x, frame_box["y"] + frame_box["height"] / 2, steps=8)
    mid_drag = page.evaluate(
        "() => getComputedStyle(document.querySelector('iframe.editor-frame')).pointerEvents")
    page.mouse.up()
    assert mid_drag == "none"
    assert page.evaluate(
        "() => getComputedStyle(document.querySelector('iframe.editor-frame')).pointerEvents") != "none"
    nav_right = page.locator("#navigator").bounding_box()
    assert abs(nav_right["x"] + nav_right["width"] - target_x) < 30
    height = wait_for_editor(page, NAME).evaluate(
        "() => document.querySelector('.monaco-editor').getBoundingClientRect().height")
    assert height > 0
