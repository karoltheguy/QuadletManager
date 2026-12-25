"""Contract tests for #503: viewers only see the units the app manages.

`journalctl -u` and `systemctl status` run as root through sudo, so a viewer
who could name any unit could read the journal of sshd or any other system
service. A viewer may only read units generated from a quadlet in the app's
inventory for that server and scope; editors are not restricted here. Every
caller gets a validated scope and a unit name that cannot be read as an option.
"""

import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api.routers import units
from api.routers import websockets
from api import auth
from services import systemd_manager
from main import app
from tests.accounts import create_user, query, submit_login

SERVER = 1


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", False):
        with TestClient(app) as test_client:
            yield test_client


@pytest.fixture
def systemctl(monkeypatch):
    mock = AsyncMock(return_value="● web.service - active")
    monkeypatch.setattr(units, "systemctl_action", mock)
    return mock


@pytest.fixture
def stream(monkeypatch):
    async def _stream(websocket, *args, **kwargs):
        await websocket.accept()
        await websocket.send_text("streaming")

    mock = AsyncMock(side_effect=_stream)
    monkeypatch.setattr(websockets, "stream_logs_over_websocket", mock)
    return mock


def _manage(file_name, scope="global"):
    directory = "/etc/containers/systemd" if scope == "global" else "/home/agent/.config/containers/systemd"
    query(
        "INSERT INTO quadlets (server_id, file_path, scope) VALUES (?, ?, ?)",
        (SERVER, f"{directory}/{file_name}", scope),
    )


def _login(client, role):
    username = f"test-{role}"  # "viewer" and "admin" are seeded accounts
    create_user(username, role=role)
    cookie = submit_login(client, username).cookies[auth.COOKIE_NAME]
    client.cookies.clear()
    return {"Cookie": f"{auth.COOKIE_NAME}={cookie}"}


def _status(client, headers, unit, scope="global"):
    return client.get(f"/api/systemctl/status/{SERVER}", params={"unit": unit, "scope": scope}, headers=headers)


# --- HTTP status -----------------------------------------------------------

@pytest.mark.unit
def test_viewer_cannot_read_status_of_an_unmanaged_unit(client, systemctl):
    _manage("web.container")
    response = _status(client, _login(client, "viewer"), "sshd.service")
    assert response.status_code == 404
    systemctl.assert_not_called()


@pytest.mark.unit
def test_viewer_cannot_read_a_managed_unit_in_the_other_scope(client, systemctl):
    _manage("web.container", scope="user")
    response = _status(client, _login(client, "viewer"), "web.service", scope="global")
    assert response.status_code == 404
    systemctl.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    "file_name,unit",
    [
        ("web.container", "web.service"),
        ("web.pod", "web-pod.service"),
        ("data.volume", "data-volume.service"),
        ("worker@.container", "worker@1.service"),
    ],
)
def test_viewer_can_read_status_of_a_managed_unit(client, systemctl, file_name, unit):
    _manage(file_name)
    response = _status(client, _login(client, "viewer"), unit)
    assert response.status_code == 200
    systemctl.assert_awaited_once_with(SERVER, "status", unit, "global")


@pytest.mark.unit
def test_viewer_cannot_use_the_post_route_to_read_an_unmanaged_unit(client, systemctl):
    response = client.post(
        f"/api/systemctl/{SERVER}",
        params={"action": "status", "unit": "sshd.service", "scope": "global"},
        headers=_login(client, "viewer"),
    )
    assert response.status_code == 404
    systemctl.assert_not_called()


@pytest.mark.unit
def test_editor_is_not_limited_to_managed_units(client, systemctl):
    response = _status(client, _login(client, "editor"), "sshd.service")
    assert response.status_code == 200
    systemctl.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_status_rejects_an_unknown_scope(client, systemctl, role):
    _manage("web.container")
    response = _status(client, _login(client, role), "web.service", scope="system")
    assert response.status_code == 400
    systemctl.assert_not_called()


# --- WebSocket logs --------------------------------------------------------

def _open_logs(client, headers, unit, scope="global"):
    return client.websocket_connect(f"/ws/logs/{SERVER}/{unit}?scope={scope}", headers=headers)


@pytest.mark.unit
def test_viewer_cannot_stream_logs_of_an_unmanaged_unit(client, stream):
    _manage("web.container")
    with pytest.raises(WebSocketDisconnect) as closed, _open_logs(client, _login(client, "viewer"), "sshd.service"):
        pass
    assert closed.value.code == 4404
    stream.assert_not_called()


@pytest.mark.unit
def test_viewer_can_stream_logs_of_a_managed_unit(client, stream):
    _manage("web.container")
    with _open_logs(client, _login(client, "viewer"), "web.service") as ws:
        assert ws.receive_text() == "streaming"


@pytest.mark.unit
def test_editor_can_stream_logs_of_any_unit(client, stream):
    with _open_logs(client, _login(client, "editor"), "sshd.service") as ws:
        assert ws.receive_text() == "streaming"


@pytest.mark.unit
def test_logs_reject_an_unknown_scope(client, stream):
    _manage("web.container")
    with pytest.raises(WebSocketDisconnect) as closed, \
            _open_logs(client, _login(client, "editor"), "web.service", scope="system"):
        pass
    assert closed.value.code == 4400
    stream.assert_not_called()


# --- Unit names that look like options -------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize("unit", ["-x.service", "--help", "web.service\n"])
async def test_systemctl_refuses_a_unit_name_that_is_not_a_name(unit):
    with patch.object(systemd_manager.pool, "execute_command", AsyncMock()) as run, \
            pytest.raises(ValueError):
        await systemd_manager.systemctl_action(SERVER, "status", unit, "global")
    run.assert_not_called()


@pytest.mark.unit
async def test_systemctl_ends_option_parsing_before_the_unit():
    with patch.object(systemd_manager.pool, "execute_command", AsyncMock(return_value="")) as run:
        await systemd_manager.systemctl_action(SERVER, "status", "web.service", "global")
    assert run.await_args.args[1] == "systemctl status -- web.service"


@pytest.mark.unit
async def test_systemctl_refuses_an_unknown_scope():
    with patch.object(systemd_manager.pool, "execute_command", AsyncMock()) as run, \
            pytest.raises(ValueError):
        await systemd_manager.systemctl_action(SERVER, "status", "web.service", "system")
    run.assert_not_called()


@pytest.mark.unit
def test_journal_refuses_a_unit_name_that_starts_with_a_dash():
    from api import sockets
    assert sockets._UNIT_NAME_RE.match("-x.service") is None
