"""The inspector shows a unit's real status and follows it until it settles (#651)."""
import asyncio
import logging
from unittest.mock import AsyncMock, patch

import asyncssh
import pytest
from fastapi.testclient import TestClient

from main import app
from services import systemd_manager
from services.ssh_manager import SSHTimeoutError, pool

pytestmark = pytest.mark.unit

STATUS_URL = "/api/systemctl/status/1?unit=web.service&scope=user"
POLL = 'hx-trigger="every 2s"'


def status_text(active, log="Dec 29 04:36:03 host web[1]: hello"):
    return f"● web.service - web\n     Loaded: loaded (/run/web.service; generated)\n     Active: {active}\n\n{log}\n"


STARTING = status_text("activating (start) since Tue 2026-12-29 04:27:04 UTC; 1s ago")
RUNNING = status_text("active (running) since Tue 2026-12-29 04:27:04 UTC; 1s ago")
STOPPED = status_text("inactive (dead)")
FAILED = status_text("failed (Result: exit-code) since Tue 2026-12-29 04:36:03 UTC; 1s ago")
CRASH_LOOP = status_text("activating (auto-restart) (Result: exit-code) since Tue 2026-12-29 04:36:03 UTC")


class _Host:
    """Answers systemctl the way a real host does, below the SSH error handling."""

    def __init__(self):
        self.status = RUNNING
        self.action_error = None
        self.commands = []

    async def __call__(self, conn, command, server_id, stdin):
        self.commands.append(command)
        if " status " not in command:
            if self.action_error:
                raise self.action_error
            return ""
        if self.status is None:
            raise _exit(command, 4, stderr="Unit <web>.service could not be found.")
        if "Active: active" in self.status:
            return self.status
        raise _exit(command, 3, stdout=self.status)


def _exit(command, code, stdout="", stderr=""):
    return asyncssh.ProcessError(
        env=None, command=command, subsystem=None, exit_status=code,
        exit_signal=None, returncode=code, stdout=stdout, stderr=stderr,
    )


@pytest.fixture
def host():
    fake = _Host()
    with patch.object(pool, "get_connection", new=AsyncMock()), patch.object(pool, "_run_with_reconnect", new=fake):
        yield fake


@pytest.fixture
def client(host):
    with patch("core.config_loader.global_config.dev_auto_login", True), \
         patch("api.routers.units.record_container_event", new_callable=AsyncMock), TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("status", "state", "polls"),
    [
        pytest.param(STARTING, "activating", True, id="starting"),
        pytest.param(status_text("deactivating (stop) since x"), "deactivating", True, id="stopping"),
        pytest.param(RUNNING, "active", False, id="running"),
        pytest.param(STOPPED, "inactive", False, id="stopped"),
        pytest.param(FAILED, "failed", False, id="failed"),
        pytest.param(CRASH_LOOP, "failed", False, id="crash-loop"),
    ],
)
def test_status_is_shown_and_polled_only_until_it_settles(client, host, caplog, status, state, polls):
    host.status = status
    with caplog.at_level(logging.ERROR):
        response = client.get(STATUS_URL)

    assert "Active: " in response.text
    assert "Failed to get status" not in response.text
    assert response.headers["X-Unit-State"] == state
    assert (POLL in response.text) is polls
    assert not caplog.records, "a stopped or starting unit is not an error"


def test_container_log_lines_cannot_add_markup(client, host):
    host.status = status_text("active (running)", log='<div hx-post="/api/x" hx-trigger="load"></div> Active: activating (start)')
    response = client.get(STATUS_URL)
    assert "<div" not in response.text
    assert "&lt;div hx-post=" in response.text
    assert response.headers["X-Unit-State"] == "active", "the state must not be read from log lines"


def test_an_unknown_unit_shows_systemctls_message_escaped(client, host):
    host.status = None
    assert "Unit &lt;web&gt;.service could not be found." in client.get(STATUS_URL).text


@pytest.mark.parametrize("url", [
    pytest.param("/api/systemctl/1?action=start&unit=web.service&scope=user", id="start"),
    pytest.param("/api/systemctl/1?action=restart&unit=web.service&scope=user", id="restart"),
    pytest.param("/api/systemctl/1?action=stop&unit=web.service&scope=user", id="stop"),
    pytest.param("/api/pod-action/1?action=start&pod_name=web&scope=user", id="pod-start"),
])
def test_a_slow_action_switches_to_the_live_status(client, host, url):
    host.action_error = TimeoutError()
    host.status = STARTING
    response = client.post(url)
    assert response.status_code == 200
    assert "Active: activating" in response.text
    assert POLL in response.text


def test_a_slow_restart_after_an_image_update_switches_to_the_live_status(client, host):
    async def systemctl(server_id, action, unit, scope="global", allow_failure=False):
        if action == "restart":
            raise SSHTimeoutError("Command timed out")
        return STARTING

    with patch("api.routers.units.pool.execute_command", new=AsyncMock(return_value="[Container]\nImage=docker.io/library/nginx:1\n")), \
         patch("api.routers.units.systemctl_action", new=systemctl):
        response = client.post("/api/update-image/1?path=/etc/containers/systemd/web.container&scope=global")
    assert response.status_code == 200
    assert POLL in response.text


def test_a_start_that_fails_fast_still_reports_the_failure(client, host):
    host.action_error = _exit("systemctl start", 1, stderr="Job for web.service failed.")
    response = client.post("/api/systemctl/1?action=start&unit=web.service&scope=user")
    assert response.status_code == 502
    assert "Job for web.service failed." in response.text


def test_pod_buttons_show_the_status_of_the_pod_unit(client, host):
    response = client.post("/api/pod-action/1?action=start&pod_name=web&scope=user")
    assert "Active: active (running)" in response.text
    assert "web-pod.service" in host.commands[-1]


async def test_actions_wait_ten_seconds_but_status_keeps_the_default(host):
    with patch.object(pool, "execute_command", new_callable=AsyncMock) as execute:
        await systemd_manager.systemctl_action(1, "start", "web.service")
        await systemd_manager.systemctl_action(1, "status", "web.service")
    start, status = execute.await_args_list
    assert start.kwargs["timeout"] == 10
    assert "timeout" not in status.kwargs


async def test_status_is_polled_while_a_save_is_still_restarting_the_unit(host):
    """Right after a save the unit can still look stopped: its restart hasn't got that far."""
    from api.routers.units import api_systemctl_status

    host.status = STOPPED
    reached, release = asyncio.Event(), asyncio.Event()

    async def slow_action(*args, **kwargs):
        reached.set()
        await release.wait()

    with patch("services.systemd_manager.systemctl_action", new=slow_action):
        restart = asyncio.create_task(systemd_manager.reload_and_restart(1, "web.service", "user"))
        await reached.wait()
        during = await api_systemctl_status(1, "web.service", "user", "editor")
        release.set()
        await restart
    after = await api_systemctl_status(1, "web.service", "user", "editor")

    assert (during.headers["X-Unit-State"], after.headers["X-Unit-State"]) == ("activating", "inactive")
    assert POLL in during.body.decode()
    assert POLL not in after.body.decode()
