"""xterm is served on its own at /embed/terminal, for a same-origin iframe (#486).

xterm injects <style> elements with no nonce hook, so each terminal tab holds
a frame under /embed/, whose policy keeps style-src 'unsafe-inline' (#599)
while the main document never loads xterm. The frame owns the /ws/exec
socket; tests/e2e/test_terminal_framed_e2e.py drives it in a browser.
"""
import pathlib
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from main import app

ROOT = pathlib.Path(__file__).parent.parent
FRAME_JS = ROOT / "static" / "embed" / "terminal_frame.js"
PARENT_JS = ROOT / "static" / "modules" / "terminal.js"


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", True), TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def logged_out_client():
    with patch("core.config_loader.global_config.dev_auto_login", False), TestClient(app) as test_client:
        yield test_client


def _function(source, name):
    start = source.find(f"function {name}(")
    assert start != -1, f"missing function {name}()"
    return source[start:source.find("\n}\n", start) + 2]


@pytest.mark.unit
def test_requires_a_session(logged_out_client):
    assert logged_out_client.get("/embed/terminal", follow_redirects=False).status_code == 303


@pytest.mark.unit
def test_serves_xterm_under_the_embed_policy(client):
    response = client.get("/embed/terminal")
    assert response.status_code == 200
    policy = response.headers["Content-Security-Policy"]
    assert "frame-ancestors 'self'" in policy
    assert "style-src 'self' 'unsafe-inline'" in policy
    html = response.text
    for asset in ("vendor/xterm/xterm.js", "vendor/xterm/xterm-addon-fit.js",
                  "vendor/xterm/xterm.css", "embed_terminal.css", "embed/terminal_frame.js"):
        assert f"/static/{asset}?v=" in html, asset
    assert "<style" not in html
    assert 'id="terminal-root"' in html


@pytest.mark.unit
def test_dashboard_does_not_load_xterm(client):
    assert "vendor/xterm" not in client.get("/").text


@pytest.mark.unit
def test_frame_accepts_only_its_parent_on_this_origin():
    source = FRAME_JS.read_text(encoding="utf-8")
    handler = _function(source, "onMessage")
    assert "event.origin !== location.origin" in handler
    assert "event.source !== window.parent" in handler
    assert "msg.qm !== PROTOCOL" in handler
    assert "msg.v !== VERSION" in handler
    assert "location.origin)" in _function(source, "post")
    assert "'*'" not in source


@pytest.mark.unit
def test_frame_never_sends_a_zero_size_and_records_what_it_sent():
    fit = _function(FRAME_JS.read_text(encoding="utf-8"), "fitAndSend")
    assert "clientWidth === 0 || root.clientHeight === 0" in fit
    assert fit.index("ws.send(") < fit.index("lastSentCols = dims.cols")
    assert "if (!dims" in fit


@pytest.mark.unit
def test_frame_socket_and_teardown():
    source = FRAME_JS.read_text(encoding="utf-8")
    assert "ws.binaryType = 'arraybuffer'" in source
    assert "new ResizeObserver(scheduleFit)" in source
    teardown = _function(source, "teardown")
    assert "observer.disconnect()" in teardown
    assert "ws.close()" in teardown
    assert "term.dispose()" in teardown
    assert "addEventListener('pagehide', teardown)" in source


@pytest.mark.unit
def test_frame_validates_the_connection_details():
    valid = _function(FRAME_JS.read_text(encoding="utf-8"), "validConnect")
    assert "Number.isInteger(msg.serverId) && msg.serverId > 0" in valid
    assert "CONTAINER_NAME.test(msg.containerName)" in valid
    source = FRAME_JS.read_text(encoding="utf-8")
    # The same rule as api/sockets.py's _CONTAINER_NAME_RE.
    assert "const CONTAINER_NAME = /^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/;" in source
    assert "SCOPES.has(msg.scope)" in valid


@pytest.mark.unit
def test_socket_url_stays_on_this_origin():
    """No message value may pick the socket's target (Sonar S8480): the URL is
    built against location.origin, the server id is re-parsed as a number and
    the container name is the match of Podman's naming rule."""
    url = _function(FRAME_JS.read_text(encoding="utf-8"), "socketUrl")
    assert "Number.parseInt(String(msg.serverId), 10)" in url
    assert "CONTAINER_NAME.exec(msg.containerName)" in url
    assert "name[0]" in url
    assert "if (name === null) throw" in url
    assert ", location.origin)" in url
    assert "searchParams.set('scope'" in url
    assert "searchParams.set('cmd'" in url
    assert "msg.serverId +" not in url


@pytest.mark.unit
def test_parent_matches_messages_only_to_live_frames():
    source = PARENT_JS.read_text(encoding="utf-8")
    assert "session.frame?.isConnected && session.frame.contentWindow !== null" in _function(source, "isLive")
    handler = _function(source, "onFrameMessage")
    assert "event.origin !== location.origin" in handler
    assert "event.source !== session.frame.contentWindow" in handler
    assert not re.search(r"frame\.src\s*=\s*[^;]*\?", source), "connection details must not go in the URL"
