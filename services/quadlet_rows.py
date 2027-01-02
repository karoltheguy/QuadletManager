"""Bookkeeping for the ``quadlets`` table after the app itself writes a file."""

import hashlib
import shlex

from core.database import get_db_connection
from services.ssh_manager import pool
from services.sync_engine import parse_mtime


async def record_quadlet_row(server_id: int, file_path: str, scope: str, content: str, use_sudo: bool) -> None:
    """Keep the sync poller from flagging the app's own write as an external modification."""
    stat_cmd = f"stat -c %Y {shlex.quote(file_path)}"
    mtime_str = await pool.execute_command(server_id, stat_cmd, use_sudo=use_sudo)
    new_mtime = parse_mtime(mtime_str)
    content_hash = hashlib.sha256(content.encode()).hexdigest()

    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO quadlets (server_id, file_path, scope, last_known_mtime, last_content_hash) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(server_id, file_path) DO UPDATE SET "
            "last_known_mtime = excluded.last_known_mtime, "
            "last_content_hash = excluded.last_content_hash",
            (server_id, file_path, scope, new_mtime, content_hash)
        )
        await db.commit()
