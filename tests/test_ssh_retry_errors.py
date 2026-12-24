"""A command that fails on the reconnect retry is an SSHCommandError too (#596).

The retry ran inside the ChannelOpenError / ConnectionLost handler, so a
non-zero exit on it escaped the sibling ProcessError handler: unlogged, and a
raw asyncssh.ProcessError for callers that catch SSHCommandError.
"""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
import pytest

from services.ssh_manager import SSHCommandError, SSHConnectionPool


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize("first_error", [
    asyncssh.ChannelOpenError(1, "fail"),
    asyncssh.ConnectionLost("lost"),
    asyncssh.DisconnectError(11, "bye"),
])
async def test_failing_retry_raises_ssh_command_error(first_error, caplog):
    pool = SSHConnectionPool()
    stale = MagicMock()
    stale._transport.is_closing.return_value = False
    stale.create_process = AsyncMock(side_effect=first_error)
    pool.connections[1] = stale

    retry_process = MagicMock()
    retry_process.communicate = AsyncMock(return_value=("partial out", "boom"))
    retry_process.exit_status = 1
    fresh = AsyncMock()
    fresh.create_process.return_value = retry_process

    with patch.object(pool, "connect_to_server", new_callable=AsyncMock, return_value=fresh), \
            caplog.at_level(logging.ERROR), pytest.raises(SSHCommandError) as exc_info:
        await pool.execute_command(1, "systemctl start x")

    assert exc_info.value.exit_status == 1
    assert exc_info.value.stderr == "boom"
    assert exc_info.value.stdout == "partial out"
    assert "failed on server 1" in caplog.text
