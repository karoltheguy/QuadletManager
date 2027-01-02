"""Transfer a quadlet between two real hosts (#532).

Needs a second host: set QM_PODMAN_SECOND_HOST to its host:port. It must accept
the same key as the first. Skipped otherwise, which includes CI today.
"""

import os

import aiosqlite
import pytest

from services.quadlet_transfer import TransferRefusedError, execute_transfer
from services.remote_fs import is_global_scope, quadlet_dir_for_scope
from services.ssh_manager import pool
from services.systemd_manager import fetch_unit_states, systemctl_action
from tests.podman.conftest import assert_safe_to_delete, fixture_content, install_fixture

pytestmark = pytest.mark.podman
FILE = "e2e-sleep.container"


async def _add_second_host(database, first_id, user):
    async with aiosqlite.connect(str(database)) as db:
        cursor = await db.execute(
            "INSERT INTO servers (name, ip_address, ssh_user, ssh_key_id) "
            "SELECT 'Second Host', ?, ?, ssh_key_id FROM servers WHERE id = ?",
            (os.environ["QM_PODMAN_SECOND_HOST"], user, first_id),
        )
        await db.commit()
        return cursor.lastrowid


# `narrow` holds only the published sudoers rules, so it proves they suffice.
@pytest.mark.skipif("QM_PODMAN_SECOND_HOST" not in os.environ, reason="QM_PODMAN_SECOND_HOST is not set")
@pytest.mark.parametrize("scope,user", [("user", "editor"), ("global", "editor"), ("global", "narrow")])
async def test_transfer_between_two_hosts(podman_server, isolated_database, scope, user):
    second = await _add_second_host(isolated_database, podman_server, user)
    path = await install_fixture(podman_server, scope, FILE)
    try:
        result = await execute_transfer(podman_server, second, path, scope)
        copied = await pool.execute_command(second, f"cat {result.plan.dest_path}", use_sudo=is_global_scope(scope))
        states = await fetch_unit_states(second, [result.unit_name], scope)
        assert copied == fixture_content(FILE)
        assert result.loaded is True
        assert states[result.unit_name]["active_state"] == "inactive"

        with pytest.raises(TransferRefusedError, match="already exists"):
            await execute_transfer(podman_server, second, path, scope)
    finally:
        # By name: remove_e2e_files lists the directory, which `narrow` may not do.
        assert_safe_to_delete(FILE)
        copy = f"{await quadlet_dir_for_scope(second, scope)}/{FILE}"
        await pool.execute_command(second, f"rm -f {copy}", use_sudo=is_global_scope(scope))
        await systemctl_action(second, "daemon-reload", "", scope=scope)
