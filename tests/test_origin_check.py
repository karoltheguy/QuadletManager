"""Contract tests for the Origin check on state-changing requests (#502).

The session cookie is SameSite=Lax, so a page on a same-site origin (another
port on the host, a sibling subdomain) still gets it attached. Every unsafe
HTTP request and every WebSocket handshake whose Origin is not the app's own
is refused before it reaches a route. A request with no Origin is let through:
browsers always send one on these requests, so its absence means a script or
curl, which holds no victim's cookie.
"""

import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api.routers import websockets
from api import auth
from core.config_loader import AppConfig
from main import app
from tests.accounts import PASSWORD, create_user

FOREIGN = "http://testserver:9999"


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", False), \
            patch("core.config_loader.global_config.allowed_origins", [], create=True):
        with TestClient(app) as test_client:
            yield test_client


def _login(client, headers=None):
    create_user("someone")
    return client.post(
        "/login",
        data={"username": "someone", "password": PASSWORD},
        headers=headers or {},
        follow_redirects=False,
    )


def _logged_in(response):
    return response.status_code == 303 and auth.COOKIE_NAME in response.cookies


@pytest.mark.unit
@pytest.mark.parametrize("origin", [FOREIGN, "http://evil.example", "https://evil.testserver", "null"])
def test_unsafe_request_from_another_origin_is_refused(client, origin):
    response = _login(client, {"Origin": origin})
    assert response.status_code == 403
    assert auth.COOKIE_NAME not in response.cookies


@pytest.mark.unit
@pytest.mark.parametrize(
    "origin,host",
    [
        ("http://testserver", "testserver"),
        ("http://TestServer", "testserver"),
        ("http://testserver", "testserver:80"),
        ("https://testserver", "testserver:443"),
        # A TLS proxy that passes Host through: the app sees no port.
        ("https://testserver", "testserver"),
        ("http://testserver:8000", "testserver:8000"),
        ("http://[::1]:8000", "[::1]:8000"),
    ],
)
def test_unsafe_request_from_the_app_itself_passes(client, origin, host):
    assert _logged_in(_login(client, {"Origin": origin, "Host": host}))


@pytest.mark.unit
def test_unsafe_request_without_origin_passes(client):
    assert _logged_in(_login(client))


@pytest.mark.unit
def test_safe_request_from_another_origin_passes(client):
    assert client.get("/login", headers={"Origin": FOREIGN}).status_code == 200


@pytest.mark.unit
def test_allowed_origins_admits_a_proxy_origin(client):
    """nginx rewrites Host to the upstream, so the browser's origin must be listed."""
    with patch("core.config_loader.global_config.allowed_origins", ["https://qm.example.com"]):
        response = _login(client, {"Origin": "https://qm.example.com:443", "Host": "127.0.0.1:8000"})
    assert _logged_in(response)


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/ws/logs/1/web.service", "/ws/exec/1/web"])
def test_websocket_from_another_origin_is_refused(client, monkeypatch, path):
    async def _must_not_run(websocket, *args, **kwargs):
        await websocket.accept()

    monkeypatch.setattr(websockets, "stream_logs_over_websocket", _must_not_run)
    monkeypatch.setattr(websockets, "exec_terminal_over_websocket", _must_not_run)
    cookie = _login(client).cookies[auth.COOKIE_NAME]
    client.cookies.clear()

    with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(
        path, headers={"Cookie": f"{auth.COOKIE_NAME}={cookie}", "Origin": FOREIGN}
    ):
        pass

    assert closed.value.code == 1008


@pytest.mark.unit
def test_websocket_from_the_app_itself_is_accepted(client, monkeypatch):
    async def _accept(websocket, *args, **kwargs):
        await websocket.accept()
        await websocket.send_text("ok")

    monkeypatch.setattr(websockets, "stream_logs_over_websocket", _accept)
    cookie = _login(client).cookies[auth.COOKIE_NAME]
    client.cookies.clear()

    with client.websocket_connect(
        "/ws/logs/1/web.service",
        headers={"Cookie": f"{auth.COOKIE_NAME}={cookie}", "Origin": "http://testserver"},
    ) as ws:
        assert ws.receive_text() == "ok"


@pytest.mark.unit
def test_allowed_origins_defaults_to_empty(monkeypatch):
    monkeypatch.delenv("QUADLET_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("QUADLET_CONFIG_PATH", "/nonexistent/config.yaml")
    assert AppConfig().allowed_origins == []


@pytest.mark.unit
def test_allowed_origins_reads_a_comma_separated_env(monkeypatch):
    monkeypatch.setenv("QUADLET_ALLOWED_ORIGINS", "https://a.example, https://b.example")
    monkeypatch.setenv("QUADLET_CONFIG_PATH", "/nonexistent/config.yaml")
    assert AppConfig().allowed_origins == ["https://a.example", "https://b.example"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "value,expected",
    [
        (["https://a.example"], ["https://a.example"]),
        ("https://a.example,https://b.example", ["https://a.example", "https://b.example"]),
    ],
)
def test_allowed_origins_from_yaml(value, expected):
    config = AppConfig.__new__(AppConfig)
    config.allowed_origins = []
    config._apply_config_data({"allowed_origins": value})
    assert config.allowed_origins == expected
