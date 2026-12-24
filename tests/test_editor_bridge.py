"""The dashboard's side of the /embed/editor frame (#601).

static/modules/editor_bridge.js is the only owner of the frame. It must only
believe messages from the frame it mounted, while that frame is attached
(a detached frame's contentWindow is null, and `null === null` would match
any closed frame), and must only post to this origin.
"""
import re

import pytest

from tests.js_source import STATIC_DIR

BRIDGE = STATIC_DIR / "modules" / "editor_bridge.js"


def _source():
    return BRIDGE.read_text(encoding="utf-8")


def _function(name):
    source = _source()
    start = source.find(f"function {name}(")
    assert start != -1, f"editor_bridge.js must define {name}()"
    return source[start:source.find("\n}\n", start) + 2]


@pytest.mark.unit
def test_bridge_imports_nothing():
    """A leaf module, so theme.js, panel.js and main.js may all import it."""
    assert not re.search(r"^\s*import\b", _source(), re.MULTILINE)


@pytest.mark.unit
def test_messages_are_accepted_only_from_the_live_frame_on_this_origin():
    live = _function("isLive")
    assert "isConnected" in live and "contentWindow !== null" in live
    handler = _function("onMessage")
    assert "event.origin !== location.origin" in handler
    assert "event.source !== current.iframe.contentWindow" in handler
    assert "msg.qm !== PROTOCOL" in handler and "msg.v !== VERSION" in handler


@pytest.mark.unit
def test_posts_go_to_this_origin_only():
    source = _source()
    assert "postMessage(" in source
    assert "location.origin)" in _function("post")
    assert "'*'" not in source and '"*"' not in source


@pytest.mark.unit
def test_listener_is_added_by_init_not_at_import():
    assert "window.addEventListener('message', onMessage)" in _function("initEditorBridge")
    assert _source().count("addEventListener(") == 1


@pytest.mark.unit
def test_pending_requests_live_in_a_map():
    source = _source()
    assert "const pending = new Map();" in source
    assert not re.search(r"pending\[", source)


@pytest.mark.unit
def test_replacing_the_frame_rejects_what_waited_on_the_old_one():
    mount = _function("mountEditorFrame")
    assert mount.index("retire(current") < mount.index("createElement('iframe')")
    retire = _function("retire")
    assert "rejectLoaded" in retire and "request.reject" in retire
    assert "state.loaded.catch(function () {});" in mount


@pytest.mark.unit
def test_get_value_rejects_without_an_editor():
    """saveQuadlet must never submit an empty file because no frame answered."""
    get_value = _function("getEditorValue")
    assert "Promise.reject(new Error(NO_EDITOR))" in get_value
    assert "setTimeout(" in get_value
