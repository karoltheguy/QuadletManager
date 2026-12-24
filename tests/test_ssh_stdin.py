"""File contents travel over SSH stdin, never in argv or logs (#507).

A remote command line is world-readable in /proc/*/cmdline on the managed
host, and execute_command logs the command when it fails or times out. So any
payload that may hold secrets is fed through the process's stdin instead.
"""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
import pytest

from services.ssh_manager import SSHCommandError, SSHConnectionPool, SSHTimeoutError

SECRET = "Environment=TOKEN=TOPSECRET"


def _process(stdout="", stderr="", exit_status=0):
    process = MagicMock()
    process.communicate = AsyncMock(return_value=(stdout, stderr))
    process.exit_status = exit_status
    return process


def _conn(process):
    conn = AsyncMock()
    conn.create_process.return_value = process
    return conn


async def _run(pool, conn, **kwargs):
    with patch.object(pool, "get_connection", new_callable=AsyncMock, return_value=conn):
        return await pool.execute_command(1, "tee /x > /dev/null", **kwargs)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_stdin_is_written_then_closed():
    process = _process()
    conn = _conn(process)
    await _run(SSHConnectionPool(), conn, stdin=SECRET)

    process.stdin.write.assert_called_once_with(SECRET)
    process.stdin.write_eof.assert_called_once()
    assert SECRET not in conn.create_process.call_args[0][0]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_empty_stdin_still_sends_eof():
    # asyncssh's communicate("") skips write_eof, which would hang `tee`.
    process = _process()
    await _run(SSHConnectionPool(), _conn(process), stdin="")

    process.stdin.write_eof.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.unit
async def test_no_stdin_writes_nothing():
    process = _process()
    await _run(SSHConnectionPool(), _conn(process))

    process.stdin.write.assert_not_called()
    process.stdin.write_eof.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.unit
async def test_broken_pipe_still_reports_the_remote_error():
    # sudo or tee can exit before the write; the real stderr must surface.
    process = _process(stderr="tee: Permission denied", exit_status=1)
    process.stdin.write.side_effect = BrokenPipeError("Channel not open for sending")

    with pytest.raises(SSHCommandError) as exc_info:
        await _run(SSHConnectionPool(), _conn(process), stdin=SECRET)

    assert exc_info.value.stderr == "tee: Permission denied"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_failure_keeps_stdin_out_of_logs_and_error(caplog):
    process = _process(stderr="boom", exit_status=1)

    with caplog.at_level(logging.DEBUG), pytest.raises(SSHCommandError) as exc_info:
        await _run(SSHConnectionPool(), _conn(process), stdin=SECRET)

    assert "TOPSECRET" not in caplog.text
    assert "TOPSECRET" not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_timeout_keeps_stdin_out_of_logs_and_error(caplog):
    process = MagicMock()

    async def _slow():
        await asyncio.sleep(0.1)
        return ("", "")

    process.communicate = _slow

    with caplog.at_level(logging.DEBUG), pytest.raises(SSHTimeoutError) as exc_info:
        await _run(SSHConnectionPool(), _conn(process), stdin=SECRET, timeout=0.01)

    assert "TOPSECRET" not in caplog.text
    assert "TOPSECRET" not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize("error", [
    asyncssh.ChannelOpenError(1, "fail"),
    asyncssh.ConnectionLost("lost"),
])
async def test_reconnect_retry_resends_stdin(error):
    pool = SSHConnectionPool()
    stale = MagicMock()
    stale._transport.is_closing.return_value = False
    stale.create_process = AsyncMock(side_effect=error)
    pool.connections[1] = stale
    process = _process()

    with patch.object(pool, "connect_to_server", new_callable=AsyncMock, return_value=_conn(process)):
        await pool.execute_command(1, "tee /x > /dev/null", stdin=SECRET)

    process.stdin.write.assert_called_once_with(SECRET)
    process.stdin.write_eof.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.unit
async def test_failure_log_escapes_the_command(caplog):
    process = _process(stderr="boom", exit_status=1)
    pool = SSHConnectionPool()

    with caplog.at_level(logging.ERROR), pytest.raises(SSHCommandError), \
            patch.object(pool, "get_connection", new_callable=AsyncMock, return_value=_conn(process)):
        await pool.execute_command(1, "echo a\nFORGED LINE")

    assert "\nFORGED LINE" not in caplog.text
    assert "\\nFORGED LINE" in caplog.text


@pytest.mark.asyncio
@pytest.mark.unit
async def test_timeout_log_escapes_the_command(caplog):
    process = MagicMock()

    async def _slow():
        await asyncio.sleep(0.1)
        return ("", "")

    process.communicate = _slow
    pool = SSHConnectionPool()

    with caplog.at_level(logging.ERROR), pytest.raises(SSHTimeoutError), \
            patch.object(pool, "get_connection", new_callable=AsyncMock, return_value=_conn(process)):
        await pool.execute_command(1, "echo a\nFORGED LINE", timeout=0.01)

    assert "\nFORGED LINE" not in caplog.text
    assert "\\nFORGED LINE" in caplog.text
