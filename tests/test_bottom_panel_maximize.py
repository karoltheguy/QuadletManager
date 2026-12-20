"""Static wiring for the ▲ maximize button on the bottom panel (issue #581).

Behaviour is covered by tests/e2e/test_bottom_panel_maximize_e2e.py; these pin
the CSP-safe wiring and the restore points that run without a browser.
"""
import pathlib
import re

import pytest

from tests.js_source import read_static_js

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).parent.parent
TEMPLATE = (ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _function_body(source: str, name: str) -> str:
    match = re.search(rf"function\s+{name}\s*\([^)]*\)\s*\{{", source)
    assert match, f"{name} not found"
    depth, end = 1, match.end()
    while depth:
        depth += {"{": 1, "}": -1}.get(source[end], 0)
        end += 1
    return source[match.end():end - 1]


def test_button_sits_in_the_header_actions_with_a_data_action():
    actions = re.search(r'<div class="bottom-panel-header-actions">(.*?)</div>', TEMPLATE, re.DOTALL)
    assert actions, "header actions block not found"
    button = re.search(r"<button[^>]*id=\"bottom-panel-maximize-btn\"[^>]*>", actions.group(1))
    assert button, "maximize button missing from .bottom-panel-header-actions"
    assert 'data-action="toggle-bottom-panel-maximize"' in button.group(0)
    assert "onclick" not in button.group(0)


def test_action_is_dispatched_through_delegated_actions():
    assert re.search(r"'toggle-bottom-panel-maximize':\s*function\s*\(\)\s*\{\s*toggleBottomPanelMaximize\(\);", read_static_js())


def test_tab_activation_restores_the_maximized_body_class():
    body = _function_body(read_static_js(), "handleContainersTabActivation")
    assert "bottom-panel-maximized" in body


def test_maximized_state_is_persisted():
    assert "qm-bottom-panel-maximized" in read_static_js()
