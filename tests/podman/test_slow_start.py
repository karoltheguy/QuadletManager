"""A start slower than the app's own wait is followed, not reported as failed (#651)."""
import time

import pytest

from services.ssh_manager import pool
from services.systemd_manager import systemctl_action
from tests.podman.conftest import install_fixture
from tests.podman.test_pod_and_exec import _editor_client

pytestmark = pytest.mark.podman

FIXTURE = "e2e-slow-start.container"
UNIT = "e2e-slow-start.service"


@pytest.mark.timeout(300)
@pytest.mark.parametrize("scope", ["user", "global"])
async def test_a_slow_start_is_followed_until_the_container_runs(podman_server, scope):
    await install_fixture(podman_server, scope, FIXTURE)
    await systemctl_action(podman_server, "daemon-reload", "", scope=scope)
    await pool.close_all()  # hand the connection over to the app's loop

    params = {"unit": UNIT, "scope": scope}
    with _editor_client() as client:
        response = client.post(f"/api/systemctl/{podman_server}", params={"action": "start", **params})
        assert response.status_code == 200, response.text
        assert response.headers["X-Unit-State"] == "activating", response.text
        assert "Active: activating" in response.text

        deadline = time.monotonic() + 60
        while response.headers["X-Unit-State"] == "activating" and time.monotonic() < deadline:
            time.sleep(2)
            response = client.get(f"/api/systemctl/status/{podman_server}", params=params)
            assert "X-Unit-State" in response.headers, response.text

        assert response.headers["X-Unit-State"] == "active", response.text
        stopped = client.post(f"/api/systemctl/{podman_server}", params={"action": "stop", **params})
        assert stopped.headers["X-Unit-State"] == "inactive", stopped.text
