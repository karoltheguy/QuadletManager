"""Contract tests for #531: a running container or pod blocks deleting its quadlet.

Removing the file of a running unit orphans it: the container keeps running
and nothing in the app knows it exists. For .container and .pod quadlets the
delete route asks systemd for the unit's state first, and refuses, naming the
unit, unless it is stopped or failed. If the state cannot be read, the delete
is refused too. Other quadlet types are not checked: their units stay
"active" for as long as the volume or network exists.
"""

import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient

from api.routers import quadlets
from main import app
from tests.accounts import create_user, query, submit_login

SERVER = 1
GLOBAL_DIR = "/etc/containers/systemd"
USER_DIR = "/home/user/.config/containers/systemd"


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", False):
        with TestClient(app) as test_client:
            create_user("test-editor")
            submit_login(test_client, "test-editor")
            yield test_client


@pytest.fixture
def remote(monkeypatch):
    run = AsyncMock(return_value="")
    monkeypatch.setattr(quadlets.pool, "execute_command", run)
    return run


def _unit_states(monkeypatch, states=None, error=None):
    mock = AsyncMock(return_value=states or {}, side_effect=error)
    monkeypatch.setattr(quadlets, "fetch_unit_states", mock)
    return mock


def _track(path, scope="global"):
    query("INSERT INTO quadlets (server_id, file_path, scope) VALUES (?, ?, ?)", (SERVER, path, scope))


def _tracked(path):
    return bool(query("SELECT 1 FROM quadlets WHERE server_id = ? AND file_path = ?", (SERVER, path)))


def _delete(client, path, scope="global"):
    return client.delete("/api/files", params={"server_id": SERVER, "path": path, "scope": scope})


def _removed(remote, path):
    return any("rm -f" in call.args[1] and path in call.args[1] for call in remote.await_args_list)


def _state(unit, active_state):
    return {unit: {"load_state": "loaded", "active_state": active_state, "sub_state": "", "n_restarts": 0}}


@pytest.mark.unit
@pytest.mark.parametrize(
    "file_name,unit",
    [("web.container", "web.service"), ("web.pod", "web-pod.service")],
)
def test_running_unit_blocks_the_delete(client, remote, monkeypatch, file_name, unit):
    path = f"{GLOBAL_DIR}/{file_name}"
    _track(path)
    states = _unit_states(monkeypatch, _state(unit, "active"))

    response = _delete(client, path)

    assert unit in response.text
    assert "Deleted" not in response.text
    assert not _removed(remote, path)
    assert _tracked(path)
    states.assert_awaited_once_with(SERVER, [unit], "global")


@pytest.mark.unit
@pytest.mark.parametrize("active_state", ["activating", "reloading", "deactivating"])
def test_a_unit_in_transition_counts_as_running(client, remote, monkeypatch, active_state):
    path = f"{GLOBAL_DIR}/web.container"
    _unit_states(monkeypatch, _state("web.service", active_state))
    _delete(client, path)
    assert not _removed(remote, path)


@pytest.mark.unit
@pytest.mark.parametrize("states", [_state("web.service", "inactive"), _state("web.service", "failed"), {}])
def test_stopped_failed_or_unknown_unit_allows_the_delete(client, remote, monkeypatch, states):
    path = f"{GLOBAL_DIR}/web.container"
    _track(path)
    _unit_states(monkeypatch, states)

    response = _delete(client, path)

    assert "Deleted web.container" in response.text
    assert _removed(remote, path)
    assert not _tracked(path)


@pytest.mark.unit
def test_rootless_unit_is_checked_in_user_scope(client, remote, monkeypatch):
    path = f"{USER_DIR}/web.container"
    states = _unit_states(monkeypatch, _state("web.service", "active"))

    _delete(client, path, scope="user")

    states.assert_awaited_once_with(SERVER, ["web.service"], "user")
    assert not _removed(remote, path)


@pytest.mark.unit
def test_unreadable_state_blocks_the_delete(client, remote, monkeypatch):
    path = f"{GLOBAL_DIR}/web.container"
    _track(path)
    _unit_states(monkeypatch, error=quadlets.SSHCommandError("ssh failed", exit_status=255, stderr=""))

    response = _delete(client, path)

    assert "Deleted" not in response.text
    assert not _removed(remote, path)
    assert _tracked(path)


@pytest.mark.unit
@pytest.mark.parametrize("file_name", ["data.volume", "lan.network"])
def test_other_quadlet_types_are_not_checked(client, remote, monkeypatch, file_name):
    path = f"{GLOBAL_DIR}/{file_name}"
    states = _unit_states(monkeypatch, _state("ignored.service", "active"))

    response = _delete(client, path)

    assert f"Deleted {file_name}" in response.text
    assert _removed(remote, path)
    states.assert_not_called()
