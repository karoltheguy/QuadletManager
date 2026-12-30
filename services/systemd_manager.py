import logging
import re
import shlex
from collections import Counter
from core.database import get_db_connection
from services.quadlet_naming import unit_name_for
from services.ssh_manager import pool
from services.remote_fs import is_global_scope


logger = logging.getLogger("quadlet-manager.systemd")

# Allowlist for systemd unit names (supports template instances like foo@bar.service).
# Anything outside this set is rejected before the value ever reaches a shell.
# The first character must be alphanumeric so a name is never read as an
# option, and \Z rather than $ so a trailing newline is not accepted.
_UNIT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_@\-\.:\\]*\Z")
VALID_SCOPES = frozenset({"global", "user"})

# Rootless podman (and rootless `systemctl --user`) over non-interactive SSH
# needs XDG_RUNTIME_DIR so it can locate the user session (socket, cgroup
# delegates, etc.).  Without this the command either hangs or silently
# returns nothing.
ROOTLESS_ENV_PREFIX = 'XDG_RUNTIME_DIR=/run/user/$(id -u)'

# How long to wait for a start, stop or restart. systemd carries on with the job
# after that, so a slow one (an image download) is followed through its status.
ACTION_TIMEOUT = 10.0

# `systemctl status` exits 3 for any unit that isn't active, starting ones included.
STATUS_NOT_ACTIVE = 3

# The allowed systemctl actions, and how execute_command runs each one.
_ACTION_OPTIONS = {
    "start": {"timeout": ACTION_TIMEOUT},
    "stop": {"timeout": ACTION_TIMEOUT},
    "restart": {"timeout": ACTION_TIMEOUT},
    "status": {"ok_exit_statuses": frozenset({STATUS_NOT_ACTIVE})},
    "daemon-reload": {},
}

TRANSITIONAL_STATES = frozenset({"activating", "deactivating", "reloading"})

_ACTIVE_LINE_RE = re.compile(r"\s*Active: (\S+)(?: \(([^)]*)\))?")

# Restarts started by a save, by (server_id, unit, scope). A count, because two
# quick saves overlap.
_restarts_in_progress: Counter[tuple[int, str, str]] = Counter()

_UNIT_SHOW_PROPERTIES = "Id,LoadState,ActiveState,SubState,NRestarts"


def build_unit_state_command(unit_names: list[str], scope: str) -> str:
    """Build the `systemctl show` command for a batch of unit names.

    Validates every name against _UNIT_NAME_RE and shell-quotes each before
    interpolation. Does NOT include `sudo`; callers apply their own sudo
    convention (either literally embedding `sudo ` or passing use_sudo=True
    to pool.execute_command).

    :param unit_names: The names of the systemd units to query.
    :param scope: Systemd scope ('global' or 'user').
    :return: The command string (without sudo).
    """
    for unit_name in unit_names:
        if not _UNIT_NAME_RE.match(unit_name):
            raise ValueError(f"Invalid unit name: {unit_name!r}")

    quoted_names = " ".join(shlex.quote(unit_name) for unit_name in unit_names)

    if scope == 'user':
        return f"{ROOTLESS_ENV_PREFIX} systemctl --user show --property={_UNIT_SHOW_PROPERTIES} -- {quoted_names}"
    return f"systemctl show --property={_UNIT_SHOW_PROPERTIES} -- {quoted_names}"


def parse_systemctl_show(output: str) -> dict:
    """Parse the stdout of `systemctl show ... --property=...` into a dict keyed by unit Id.

    Blocks are separated by a blank line; each block has one Key=Value pair per line.

    :param output: Raw stdout from `systemctl show`.
    :return: Dict mapping unit Id to a dict of load_state, active_state, sub_state, n_restarts.
    """
    result = {}
    blocks = output.split("\n\n")
    for block in blocks:
        fields = {}
        for line in block.splitlines():
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            fields[key.strip()] = value.strip()

        unit_id = fields.get("Id")
        if not unit_id:
            continue

        try:
            n_restarts = int(fields.get("NRestarts", 0))
        except (TypeError, ValueError):
            n_restarts = 0

        result[unit_id] = {
            "load_state": fields.get("LoadState"),
            "active_state": fields.get("ActiveState"),
            "sub_state": fields.get("SubState"),
            "n_restarts": n_restarts,
        }

    return result


async def fetch_unit_states(server_id: int, unit_names: list[str], scope: str = 'global') -> dict:
    """Fetch load/active/sub state and restart count for a list of systemd units.

    :param server_id: The server ID.
    :param unit_names: The names of the systemd units to query.
    :param scope: Systemd scope ('global' or 'user'). Defaults to 'global'.
    :return: Dict mapping unit Id to its parsed state, as returned by parse_systemctl_show.
    """
    if not unit_names:
        return {}

    cmd = build_unit_state_command(unit_names, scope)

    if scope == 'user':
        stdout = await pool.execute_command(server_id, cmd)
    else:
        stdout = await pool.execute_command(server_id, cmd, use_sudo=True)

    return parse_systemctl_show(stdout)


def parse_active_state(status_output: str) -> str | None:
    """Read systemd's ActiveState from the header of `systemctl status` output.

    Only the header counts: log lines follow it after a blank line, and a
    container writes those. A crash loop is reported as failed, since systemd
    calls the pause between two attempts "activating".
    """
    for line in status_output.splitlines():
        if not line.strip():
            break
        match = _ACTIVE_LINE_RE.match(line)
        if match:
            state, sub_state = match.groups()
            return "failed" if sub_state == "auto-restart" else state
    return None


def current_state(server_id: int, unit_name: str, scope: str, status_output: str) -> str | None:
    """The unit's state, or "activating" while a save is still restarting it."""
    if _restarts_in_progress[(server_id, unit_name, scope)]:
        return "activating"
    return parse_active_state(status_output)


async def systemctl_action(server_id: int, action: str, unit_name: str, scope: str = 'global', allow_failure: bool = False):
    """Execute a systemctl action (start, stop, restart, status) on a unit.

    Applies user-level systemctl if scope is 'user', otherwise global.

    A start, stop or restart that outlasts ACTION_TIMEOUT raises SSHTimeoutError,
    but systemd still finishes the job. `status` returns its text for a unit that
    isn't active too.

    :param server_id: The server ID.
    :param action: The action (start, stop, restart, status, daemon-reload).
    :param unit_name: The name of the systemd unit.
    :param scope: Systemd scope ('global' or 'user'). Defaults to 'global'.
    :param allow_failure: When True, non-zero exit codes are logged and returned
                       as an error string rather than raising an exception.
                       Useful for daemon-reload / restart in the save flow,
                       where the file was already written successfully and we
                       don't want a restart hiccup to show as a save failure.
                       Defaults to False.
    """
    if action not in _ACTION_OPTIONS:
        raise ValueError(f"Invalid systemctl action: {action}")
    # Anything but 'user' would otherwise fall through to sudo.
    if scope not in VALID_SCOPES:
        raise ValueError(f"Invalid scope: {scope!r}")
        
    use_sudo = is_global_scope(scope)
    cmd_prefix = "systemctl"
    if scope == 'user':
        cmd_prefix = f"{ROOTLESS_ENV_PREFIX} systemctl --user"
        
    cmd = f"{cmd_prefix} {action}"
    if action != 'daemon-reload' and unit_name:
        if not _UNIT_NAME_RE.match(unit_name):
            raise ValueError(f"Invalid unit name: {unit_name!r}")
        cmd += f" -- {shlex.quote(unit_name)}"

    try:
        logger.info(f"Running '{cmd}' on server_id={server_id} (sudo={use_sudo})")
        return await pool.execute_command(server_id, cmd, use_sudo=use_sudo, **_ACTION_OPTIONS[action])
    except Exception as e:
        if allow_failure:
            logger.warning(f"Systemctl action '{action}' finished with non-zero exit (allow_failure=True): {e}")
            return "(warning: action did not complete cleanly, see server logs)"
        logger.exception("Systemctl action failed")
        # Re-raise to let the API handle the HTTP 500
        raise

def _template_of(unit_name: str) -> str:
    """Map an instance such as ``web@1.service`` to its template ``web@.service``."""
    prefix, at, rest = unit_name.partition("@")
    if not at:
        return unit_name
    return f"{prefix}@.{rest.rsplit('.', 1)[-1]}"


async def is_managed_unit(server_id: int, unit_name: str, scope: str) -> bool:
    """True if a quadlet in the inventory for this server and scope generates the unit (#503)."""
    async with get_db_connection() as db, db.execute(
        "SELECT file_path FROM quadlets WHERE server_id = ? AND scope = ?",
        (server_id, scope),
    ) as cursor:
        rows = await cursor.fetchall()
    managed = {unit_name_for(row[0].rsplit("/", 1)[-1]) for row in rows}
    return unit_name in managed or _template_of(unit_name) in managed


async def reload_and_restart(server_id: int, unit_name: str, scope: str = 'global'):
    """Trigger daemon-reload then restart a unit.

    This is typically done after a file is saved. Both steps use
    allow_failure=True so that a non-zero exit code from systemctl
    (e.g., if the unit fails to start after config changes) is logged
    as a warning instead of raising an exception that masks the successful
    file save.
    """
    key = (server_id, unit_name, scope)
    _restarts_in_progress[key] += 1
    try:
        await systemctl_action(server_id, 'daemon-reload', "", scope=scope, allow_failure=True)
        await systemctl_action(server_id, 'restart', unit_name, scope=scope, allow_failure=True)
    finally:
        _restarts_in_progress[key] -= 1
        if not _restarts_in_progress[key]:
            del _restarts_in_progress[key]
