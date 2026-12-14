"""Seed a test database with the servers the browser-driven suites expect.

Four rows, seeded independently:

* "Mock Server": unchanged from the original script, kept exactly as it was so
  the existing e2e suite is unaffected. It has no ssh_key_id and therefore can
  never connect; it exists only to give the server tree something to render.

* "Podman Host": seeded only when QM_SEED_PODMAN is set, and unlike the mock
  server it is meant to actually work. connect_to_server() inner-joins ssh_keys,
  so a server row without a usable ssh_key_id is unreachable no matter what else
  is right; this row gets one.

* "Podman User Scope": seeded alongside "Podman Host", same address,
  ssh user and ssh_key_id, but scope_filter 'user'. It exists so the dropdown,
  lastStatsPerServer and the overview counts see more than one real server id,
  without a second SSH target.

* "Unreachable Host": seeded alongside "Podman Host", same ssh user and
  ssh_key_id but on a dead port. It has a valid ssh_key_id on purpose, so it
  fails at the TCP layer and produces genuine stats_error frames; port 1 is
  privileged and unbound, which makes connection-refused deterministic rather
  than a race against an ephemeral port.

The target address is deliberately not hardcoded. It differs by caller:
  CI (app container -> host container):  podman-host:22
  local, container target:               localhost:2223
  local, loopback target:                localhost:22

Environment (read identically here and in tests/podman/conftest.py):
  QM_PODMAN_HOST   default localhost:2223
  QM_PODMAN_USER   default editor
  QM_PODMAN_KEY    default .cache/test-ssh/id_ed25519
  QM_SEED_PODMAN   when set, seed the Podman Host row too
"""

import asyncio
import os
import sys
from pathlib import Path

import aiosqlite

# Put the repo root on sys.path before importing anything from it.
#
# Every caller runs this as `python scripts/seed_test_db.py`, which puts
# `scripts/` on sys.path and NOT the repo root, so `import core` fails. That is
# not hypothetical: adding the core.crypto import below is what broke the e2e
# job, and it broke it silently. The script died, nothing was seeded, and the
# symptom was twenty browser tests failing on "No servers configured yet"
# with the traceback buried in an earlier step's output.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.crypto import encrypt_private_key  # noqa: E402 - needs the path above

KEY_NAME = "test_key"
MOCK_SERVER_NAME = "Mock Server"
PODMAN_SERVER_NAME = "Podman Host"
PODMAN_USER_SCOPE_NAME = "Podman User Scope"
UNREACHABLE_SERVER_NAME = "Unreachable Host"


async def _ensure_ssh_key(db, key_path: str) -> int:
    """Insert the test private key, encrypted, and return its ssh_keys.id.

    Idempotent on the unique key_name. An existing row is overwritten, because
    the key is regenerated per run and a persistent volume outlives it.
    """
    if not os.path.exists(key_path):
        raise SystemExit(f"SSH key not found at {key_path}; set QM_PODMAN_KEY.")

    # to_thread rather than a plain open(): this function is async, and a
    # synchronous read blocks the event loop. The file is tiny and this script
    # is short-lived, so the cost is theoretical, but the rule is not worth an
    # exception and the stdlib already has the answer.
    private_key = await asyncio.to_thread(
        Path(key_path).read_text, encoding="utf-8"
    )

    encrypted = encrypt_private_key(private_key)

    async with db.execute("SELECT id FROM ssh_keys WHERE key_name = ?", (KEY_NAME,)) as cursor:
        row = await cursor.fetchone()
    if row:
        await db.execute(
            "UPDATE ssh_keys SET encrypted_private_key = ? WHERE id = ?",
            (encrypted, row[0]),
        )
        print(f"Updated SSH key '{KEY_NAME}' from {key_path} (id={row[0]}).")
        return row[0]

    cursor = await db.execute(
        "INSERT INTO ssh_keys (key_name, encrypted_private_key) VALUES (?, ?)",
        (KEY_NAME, encrypted),
    )
    print(f"Seeded SSH key '{KEY_NAME}' from {key_path} (id={cursor.lastrowid}).")
    return cursor.lastrowid


async def _ensure_server(
    db,
    name: str,
    ip_address: str,
    ssh_user: str,
    ssh_key_id,
    scope_filter: str = "both",
):
    """Insert one server row if a row with that name is not already there.

    host_key is left NULL on purpose. Host keys are TOFU-pinned on first
    connect, and a rebuilt container presents a new one; a stale pin raises
    HostKeyMismatchError against a reused database.
    """
    async with db.execute(
        "SELECT id, host_key FROM servers WHERE name = ?", (name,)
    ) as cursor:
        existing = await cursor.fetchone()

    if existing:
        # Clear any pinned host key on re-seed.
        #
        # Host keys are TOFU-pinned on first connect. The test host is
        # disposable and gets a brand new key every time its image is rebuilt,
        # so a pin from a previous container makes every later connection fail
        # with HostKeyMismatchError. The symptom is misleading: the app looks
        # healthy, the host is reachable over ssh from a terminal, and only the
        # app cannot talk to it.
        #
        # Safe here precisely because this is a seeder for a throwaway test
        # host. Never do this to a real server; that is what "Re-pin host key"
        # in Settings is for.
        if existing[1] is not None:
            await db.execute(
                "UPDATE servers SET host_key = NULL WHERE id = ?", (existing[0],)
            )
            print(f"Server '{name}' already seeded; cleared its stale pinned host key.")
        else:
            print(f"Server '{name}' already seeded. Skipping.")
        return

    await db.execute(
        "INSERT INTO servers (name, ip_address, ssh_user, ssh_key_id, scope_filter) "
        "VALUES (?, ?, ?, ?, ?)",
        (name, ip_address, ssh_user, ssh_key_id, scope_filter),
    )
    print(f"Seeded server '{name}' at {ssh_user}@{ip_address}.")


async def main():
    db_path = os.environ.get("QUADLET_DB_PATH", "/data/quadlets.db")
    seed_podman = bool(os.environ.get("QM_SEED_PODMAN"))

    if seed_podman and not os.environ.get("QUADLET_MASTER_KEY"):
        # Not fatal: core.crypto falls back to a persisted dev key. But the app
        # has to decrypt with the same key it was encrypted under, so a mismatch
        # here surfaces much later as an unexplained decryption failure.
        print(
            "warning: QUADLET_MASTER_KEY is unset; the key will be encrypted "
            "with a generated dev key, which must match the app's.",
            file=sys.stderr,
        )

    async with aiosqlite.connect(db_path) as db:
        # Unchanged behaviour for the mock server: only seeded into an empty
        # servers table, and still without an ssh_key_id.
        async with db.execute("SELECT COUNT(*) FROM servers") as cursor:
            is_empty = (await cursor.fetchone())[0] == 0
        if is_empty:
            await db.execute(
                "INSERT INTO servers (name, ip_address, ssh_user) VALUES (?, ?, ?)",
                (MOCK_SERVER_NAME, "localhost", "root"),
            )
            print("Database seeded with mock server.")
        else:
            print("Mock server already seeded. Skipping.")

        if seed_podman:
            key_id = await _ensure_ssh_key(
                db, os.environ.get("QM_PODMAN_KEY", ".cache/test-ssh/id_ed25519")
            )
            podman_host = os.environ.get("QM_PODMAN_HOST", "localhost:2223")
            podman_user = os.environ.get("QM_PODMAN_USER", "editor")
            await _ensure_server(
                db,
                PODMAN_SERVER_NAME,
                podman_host,
                podman_user,
                key_id,
            )

            # Second row on the same host: gives the dropdown, lastStatsPerServer
            # and the overview counts more than one real server id to see,
            # without standing up a second SSH target. Named without "Podman
            # Host" as a substring: Playwright's get_by_role(name=...) is a
            # substring match, so a name containing another server's name
            # makes locators ambiguous.
            await _ensure_server(
                db,
                PODMAN_USER_SCOPE_NAME,
                podman_host,
                podman_user,
                key_id,
                scope_filter="user",
            )

            # Same key, dead port: fails at the TCP layer rather than the ssh_key
            # join, so it produces genuine stats_error frames. Port 1 is
            # privileged and unbound, making connection-refused deterministic
            # rather than a race against an ephemeral port.
            unreachable_host = podman_host.split(":")[0]
            await _ensure_server(
                db,
                UNREACHABLE_SERVER_NAME,
                f"{unreachable_host}:1",
                podman_user,
                key_id,
            )

        await db.commit()


if __name__ == "__main__":
    asyncio.run(main())
