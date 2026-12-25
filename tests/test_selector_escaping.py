"""Values built into a CSS selector are escaped; quadlet names are restricted (#509).

`restoreQuadletSelection` concatenated a saved quadlet stem into a
querySelector string and clicked the match. A file named
`x"],a.profile-menu-item,[x="` added its own selector and clicked logout on
every login. Every interpolated operand of a selector must go through
CSS.escape(), and /api/create refuses names that could carry such a payload.
"""
import re
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from main import app
from tests.js_source import static_js_files

_CALL = re.compile(r"querySelector(?:All)?\s*(?:\?\.)?\s*\(")
_QUOTES = "'\"`"


def _skip_string(src: str, i: int) -> int:
    """Return the index just past the string literal starting at ``src[i]``."""
    quote = src[i]
    i += 1
    while src[i] != quote:
        i += 2 if src[i] == "\\" else 1
    return i + 1


def _call_argument(src: str, start: int) -> str:
    """Text between the parenthesis at ``start - 1`` and its balanced closer."""
    depth, i = 1, start
    while depth:
        if src[i] in _QUOTES:
            i = _skip_string(src, i)
            continue
        depth += {"(": 1, ")": -1}.get(src[i], 0)
        i += 1
    return src[start:i - 1]


def _operands(argument: str) -> list[str]:
    """Split ``argument`` on top-level ``+``, outside strings and parentheses."""
    parts, depth, i, begin = [], 0, 0, 0
    while i < len(argument):
        char = argument[i]
        if char in _QUOTES:
            i = _skip_string(argument, i)
            continue
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "+" and depth == 0:
            parts.append(argument[begin:i])
            begin = i + 1
        i += 1
    parts.append(argument[begin:])
    return [part.strip() for part in parts]


def _is_safe(operand: str) -> bool:
    if operand[:1] in "'\"" and _skip_string(operand, 0) == len(operand):
        return True
    if operand[:1] == "`":
        return "${" not in operand
    return operand.startswith("CSS.escape(") and operand.endswith(")")


def _unsafe_selectors():
    for path in static_js_files():
        src = path.read_text(encoding="utf-8")
        for match in _CALL.finditer(src):
            argument = _call_argument(src, match.end())
            bad = [op for op in _operands(argument) if not _is_safe(op)]
            if bad:
                line = src.count("\n", 0, match.start()) + 1
                yield f"{path.name}:{line}: {bad}"


@pytest.mark.unit
def test_every_interpolated_selector_value_is_escaped():
    unsafe = list(_unsafe_selectors())
    assert not unsafe, "wrap these selector values in CSS.escape():\n" + "\n".join(unsafe)


@pytest.mark.unit
@pytest.mark.parametrize("argument, safe", [
    ("'.a'", True),
    ("'[data-x=\"' + CSS.escape(String(v)) + '\"]'", True),
    ("'[data-x=\"' + v + '\"]'", False),
    ("sel", False),
    ("`[data-x=\"${v}\"]`", False),
    ("'.a:not([b])'", True),
])
def test_the_checker_itself(argument, safe):
    assert all(_is_safe(op) for op in _operands(argument)) is safe


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", True), TestClient(app) as test_client:
        yield test_client


def _create(client, name, quadlet_type="container"):
    with patch("api.routers.quadlets.pool.execute_command", new_callable=AsyncMock) as mock_exec, \
         patch("api.routers.quadlets.quadlet_dir_for_scope", new_callable=AsyncMock,
               return_value="/home/q/.config/containers/systemd") as mock_dir, \
         patch("api.routers.quadlets.write_remote_file", new_callable=AsyncMock) as mock_write, \
         patch("api.routers.quadlets._record_quadlet_row", new_callable=AsyncMock):
        response = client.post(
            "/api/create",
            data={"server_id": 1, "scope": "user", "type": quadlet_type, "name": name},
            follow_redirects=False,
        )
    touched_remote = mock_exec.called or mock_dir.called or mock_write.called
    return response, touched_remote


@pytest.mark.unit
@pytest.mark.parametrize("name", [
    'x"],a.profile-menu-item,[x="',
    '"',
    ".",
    "..",
    ".hidden",
    "-app",
    "web\n",
    "a b",
])
def test_create_refuses_unsafe_names(client, name):
    response, touched_remote = _create(client, name)
    assert response.status_code == 400
    assert not touched_remote


@pytest.mark.unit
@pytest.mark.parametrize("quadlet_type", ['x"],a.profile-menu-item,[x=.container', "service", "kube"])
def test_create_refuses_unknown_types(client, quadlet_type):
    response, touched_remote = _create(client, "web", quadlet_type)
    assert response.status_code == 400
    assert not touched_remote


@pytest.mark.unit
@pytest.mark.parametrize("name, quadlet_type", [
    ("web@", "container"),
    ("my-app_1.2", "container"),
    ("data", "volume"),
    ("net", "network"),
    ("stack", "pod"),
])
def test_create_accepts_ordinary_names(client, name, quadlet_type):
    response, touched_remote = _create(client, name, quadlet_type)
    assert response.status_code == 200
    assert touched_remote
