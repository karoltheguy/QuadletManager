"""Server-level `podman auto-update` per scope (#519).

podman pulls, restarts and (by default) rolls back the units it updates, so
nothing here restarts anything. Only units whose quadlet sets ``AutoUpdate=``
take part.

`build_command` and `parse_results` are kept apart from `run` so a streaming
caller (#590) can run the same command over its own channel and parse the
same output: podman writes the JSON result to stdout and pull progress to
stderr.
"""

import json

from services.ssh_manager import SSHCommandError, pool
from services.systemd_manager import ROOTLESS_ENV_PREFIX

SCOPES = ("global", "user")
# The dry run contacts every registry too, and a real run pulls images.
TIMEOUT = 600.0


def build_command(scope: str, *, dry_run: bool) -> tuple[str, bool]:
    """Return the command for ``scope`` and whether it runs through sudo."""
    if scope not in SCOPES:
        raise ValueError(f"Invalid scope: {scope!r}")
    cmd = "podman auto-update" + (" --dry-run" if dry_run else "") + " --format json"
    if scope == "user":
        return f"{ROOTLESS_ENV_PREFIX} {cmd}", False
    return cmd, True


def parse_results(stdout: str) -> list[dict]:
    """Turn podman's JSON into table rows. No opted-in units prints nothing."""
    if not stdout.strip():
        return []
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("podman auto-update did not print JSON") from exc
    if not isinstance(data, list):
        raise ValueError("podman auto-update did not print a JSON list")
    return [
        {
            "unit": entry.get("Unit", ""),
            "container": entry.get("ContainerName") or entry.get("Container", ""),
            "image": entry.get("Image", ""),
            "policy": entry.get("Policy", ""),
            "updated": entry.get("Updated", ""),
        }
        for entry in data
    ]


async def run(server_id: int, scope: str, *, dry_run: bool) -> tuple[list[dict], str | None]:
    """Run auto-update and return (rows, stderr of a partial failure or None).

    podman exits non-zero when any unit fails yet still prints every unit's
    result; those rows are returned with its stderr. A failure with no result
    re-raises.
    """
    cmd, use_sudo = build_command(scope, dry_run=dry_run)
    try:
        stdout = await pool.execute_command(server_id, cmd, use_sudo=use_sudo, timeout=TIMEOUT)
    except SSHCommandError as exc:
        if exc.stdout and exc.stdout.strip():
            return parse_results(exc.stdout), exc.stderr
        raise
    return parse_results(stdout), None
