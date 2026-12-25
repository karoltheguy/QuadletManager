import pytest
from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient
from main import app
from services.ssh_manager import SSHCommandError

@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", True):
        with TestClient(app) as test_client:
            yield test_client

@pytest.mark.unit
def test_api_quadlets_db_error(client):
    with patch("api.routers.quadlets.get_db_connection") as mock_conn:
        mock_conn.side_effect = Exception("DB Error")
        
        response = client.get("/api/quadlets/1")
        assert response.status_code == 200
        assert "Error loading files" in response.text

@pytest.mark.unit
def test_api_reorder_servers_invalid_order_format(client):
    response = client.patch("/api/settings/servers/reorder", json={"order": "not a list"})
    assert response.status_code == 422
    assert "'order' must be a list of integer server IDs" in response.text

@pytest.mark.unit
def test_api_reorder_servers_invalid_order_content(client):
    response = client.patch("/api/settings/servers/reorder", json={"order": ["1", "2"]})
    assert response.status_code == 422
    assert "'order' must be a list of integer server IDs" in response.text

@pytest.mark.unit
def test_api_reorder_servers_missing_servers(client):
    with patch("api.routers.servers.get_db_connection") as mock_conn:
        mock_db = AsyncMock()
        mock_cursor = AsyncMock()
        mock_cursor.fetchall.return_value = [(1,), (2,)]
        
        from contextlib import asynccontextmanager
        @asynccontextmanager
        async def _mock_execute(*args):
            yield mock_cursor
            
        mock_db.execute = _mock_execute
        
        @asynccontextmanager
        async def _mock_conn():
            yield mock_db
            
        mock_conn.side_effect = _mock_conn
        
        response = client.patch("/api/settings/servers/reorder", json={"order": [1]})
        assert response.status_code == 422
        assert "'order' must contain every server ID exactly once" in response.text



@pytest.mark.unit
def test_api_file_db_error(client):
    with patch("api.routers.quadlets.get_db_connection") as mock_conn:
        mock_conn.side_effect = Exception("DB Error")
        
        response = client.get("/api/file/1?path=/home/quadlet/.config/containers/systemd/myapp.container&scope=user&name=test")
        assert response.status_code == 200
        assert "Failed to load file content" in response.text

@pytest.mark.unit
def test_api_file_pod_uses_type_suffixed_unit_name(client):
    # Issue #286: unit_name must be type-suffixed for pod quadlets, or the editor's
    # status widget, Start/Stop/Restart buttons, and reload_and_restart target the wrong unit.
    with patch("api.routers.quadlets.pool.execute_command", new_callable=AsyncMock) as mock_exec:
        mock_exec.return_value = "[Pod]\nPodName=web\n"

        response = client.get("/api/file/1?path=/home/quadlet/.config/containers/systemd/web.pod&scope=user&name=web.pod")
        assert response.status_code == 200
        assert "web-pod.service" in response.text
        assert "web.service" not in response.text

@pytest.mark.unit
def test_api_save_exception(client):
    with patch("api.routers.quadlets.pool.execute_command") as mock_exec:
        mock_exec.side_effect = Exception("SSH Error")
        response = client.post("/api/save", data={"server_id": 1, "file_path": "/home/quadlet/.config/containers/systemd/myapp", "scope": "user", "unit_name": "test", "content": "data"}, follow_redirects=False)
        assert response.status_code == 200
        assert "Failed to save" in response.text

@pytest.mark.unit
def test_api_systemctl_status_exception(client):
    with patch("api.routers.units.systemctl_action") as mock_action:
        mock_action.side_effect = Exception("Status Error")
        response = client.get("/api/systemctl/status/1?unit=test&scope=user", follow_redirects=False)
        assert response.status_code == 200
        assert "Status Error" not in response.text
        assert "Failed to get status" in response.text

@pytest.mark.unit
def test_api_systemctl_post_exception(client):
    with patch("api.routers.units.systemctl_action") as mock_action:
        mock_action.side_effect = Exception("Action Error")
        # Action needs to be start/stop/restart/status, role is editor by default for TestClient if we mock it? Wait, we're not mocking auth here, but TestClient with dev_auto_login=True uses 'editor'.
        response = client.post("/api/systemctl/1", params={"action": "start", "unit": "test", "scope": "user"}, follow_redirects=False)
        # 500, not 200: returning 200 on failure was the bug in #343 (htmx:responseError never fired)
        assert response.status_code == 500
        assert "Action Error" not in response.text
        assert "Action failed" in response.text

@pytest.mark.unit
def test_api_systemctl_post_ssh_command_error(client):
    with patch("api.routers.units.systemctl_action") as mock_action:
        mock_action.side_effect = SSHCommandError(
            "Command execution failed: unit not found", exit_status=1, stderr="Unit test.service not found."
        )
        response = client.post("/api/systemctl/1", params={"action": "start", "unit": "test", "scope": "user"}, follow_redirects=False)
        assert response.status_code == 502
        assert "Unit test.service not found." in response.text

@pytest.mark.unit
def test_api_systemctl_post_status_fetch_failure_not_misreported(client):
    with patch("api.routers.units.systemctl_action") as mock_action, \
         patch("api.routers.units.record_container_event", new_callable=AsyncMock):
        # systemctl status exits 3 for an inactive unit; the action call itself
        # succeeded, so this must not be reported as an action failure.
        mock_action.side_effect = [
            "done",
            SSHCommandError("Command execution failed: ", exit_status=3, stderr=""),
        ]
        response = client.post("/api/systemctl/1", params={"action": "stop", "unit": "test", "scope": "user"}, follow_redirects=False)
        assert response.status_code == 200
        # The blanket handler this replaces also answered 200 here, so the body
        # is what separates the fix from the bug: the stop worked.
        assert "Action failed" not in response.text

@pytest.mark.unit
def test_api_pod_action_exception(client):
    with patch("api.routers.units.pool.execute_command") as mock_exec:
        mock_exec.side_effect = Exception("Pod Error")
        response = client.post("/api/pod-action/1", params={"action": "start", "pod_name": "test", "scope": "user"}, follow_redirects=False)
        # 500, not 200: returning 200 on failure was the bug in #339 (htmx:responseError never fired)
        assert response.status_code == 500
        assert "Pod Error" not in response.text
        assert "Pod action failed" in response.text

@pytest.mark.unit
def test_api_activity_exception(client):
    with patch("api.routers.overview.get_container_activity") as mock_act:
        mock_act.side_effect = Exception("Activity Error")
        response = client.get("/api/activity/1?container=test", follow_redirects=False)
        assert response.status_code == 500
        assert "Activity Error" not in response.text
        assert "Failed to fetch activity" in response.text

@pytest.mark.unit
def test_api_create_exception(client):
    with patch("api.routers.quadlets.pool.execute_command") as mock_exec:
        mock_exec.side_effect = Exception("Create Error")
        response = client.post("/api/create", data={"server_id": 1, "scope": "user", "type": "container", "name": "test"}, follow_redirects=False)
        assert response.status_code == 200
        assert "Creation Failed" in response.text

@pytest.mark.unit
def test_api_save_exception_no_stack_trace_leak(client):
    with patch("api.routers.quadlets.pool.execute_command") as mock_exec:
        mock_exec.side_effect = Exception("SENTINEL_LEAK_/etc/secret/path")
        response = client.post("/api/save", data={"server_id": 1, "file_path": "/home/quadlet/.config/containers/systemd/myapp", "scope": "user", "unit_name": "test", "content": "data"}, follow_redirects=False)
        assert response.status_code == 200
        assert "SENTINEL_LEAK_/etc/secret/path" not in response.text
        assert "Failed to save" in response.text

@pytest.mark.unit
def test_api_create_exception_no_stack_trace_leak(client):
    with patch("api.routers.quadlets.pool.execute_command") as mock_exec:
        mock_exec.side_effect = Exception("SENTINEL_LEAK_/etc/secret/path")
        response = client.post("/api/create", data={"server_id": 1, "scope": "user", "type": "container", "name": "test"}, follow_redirects=False)
        assert response.status_code == 200
        assert "SENTINEL_LEAK_/etc/secret/path" not in response.text
        assert "Creation Failed" in response.text

@pytest.mark.unit
def test_api_delete_exception_no_stack_trace_leak(client):
    with patch("api.routers.quadlets.pool.execute_command") as mock_exec:
        mock_exec.side_effect = Exception("SENTINEL_LEAK_/etc/secret/path")
        response = client.request(
            "DELETE",
            "/api/files",
            params={"server_id": 1, "path": "/home/quadlet/.config/containers/systemd/test.container", "scope": "user"},
            follow_redirects=False,
        )
        assert response.status_code == 200
        assert "SENTINEL_LEAK_/etc/secret/path" not in response.text
        assert "Failed to delete" in response.text

