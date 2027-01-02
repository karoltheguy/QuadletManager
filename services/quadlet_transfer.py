"""Copy a container or pod quadlet from one managed server to another (#532).

``plan_transfer`` reads and checks; ``execute_transfer`` plans again, then
writes. The unit is loaded on the destination but never started.
"""

import asyncio
import logging
import posixpath
import re
import shlex
from collections import defaultdict
from dataclasses import dataclass, field

from core.database import get_db_connection
from services.quadlet_naming import quadlet_type_of, unit_name_for
from services.quadlet_rows import record_quadlet_row
from services.remote_fs import ensure_within_quadlet_dir, is_global_scope, quadlet_dir_for_scope, write_remote_file
from services.ssh_manager import SSHCommandError, pool
from services.systemd_manager import VALID_SCOPES, fetch_unit_states, systemctl_action

logger = logging.getLogger("quadlet-manager.transfer")

TRANSFERABLE_TYPES = frozenset({"container", "pod"})
_FILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]*")
_QUADLET_REF_RE = re.compile(r".+\.(container|volume|network|pod|image|build)")
_LIST_KEYS = frozenset({"Volume", "Mount", "Network"})
_REF_KEYS = _LIST_KEYS | {"Pod", "Image"}

EXISTS_STATUS = 17
# $1 directory, $2 destination, $3 size in bytes; the content comes on stdin.
# `ln` never replaces anything, not even a dangling link. The size check is for
# a dropped connection, which `cat` cannot tell from the end of the file.
PUBLISH_SCRIPT = """
tmp=$(mktemp "$1/.qm-transfer.XXXXXX") || exit 1
trap 'rm -f "$tmp"' EXIT
cat > "$tmp" || exit 1
[ "$(wc -c < "$tmp")" -eq "$3" ] || { echo "upload was cut off" >&2; exit 1; }
chmod =rw "$tmp" || exit 1
ln -T "$tmp" "$2" && exit 0
if [ -e "$2" ] || [ -L "$2" ]; then exit 17; fi
exit 1
"""

# One transfer at a time per destination file: `tee` cannot refuse to overwrite.
_locks: defaultdict[tuple[int, str], asyncio.Lock] = defaultdict(asyncio.Lock)


class InvalidTransferError(ValueError):
    """The request itself is wrong; the UI never offers it."""


class TransferRefusedError(Exception):
    """The transfer could not be done, with a message for the user."""


@dataclass
class References:
    """What a quadlet needs that lives outside its own file."""

    quadlets: list[str] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)
    host_paths: list[str] = field(default_factory=list)


@dataclass
class TransferPlan:
    source_name: str
    dest_name: str
    file_name: str
    scope: str
    content: str
    dest_path: str
    # True, False, or None when the destination did not answer the check.
    exists: bool | None
    references: References
    missing: list[str]


@dataclass
class TransferResult:
    plan: TransferPlan
    unit_name: str
    # True, False, or None when it was not checked: a template, or a failure.
    loaded: bool | None
    is_template: bool = False
    check_failed: bool = False


def _entries(content: str):
    """Yield (section, key, value) for each assignment, in file order."""
    section = ""
    for raw in content.replace("\\\n", " ").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        elif line and line[0] not in "#;":
            key, _, value = line.partition("=")
            yield section, key.strip(), value.strip()


def _assignments(content: str) -> dict[str, list[str]]:
    """Every value of the reference keys. configparser would keep only the last one."""
    values: dict[str, list[str]] = {key: [] for key in _REF_KEYS}
    for section, key, value in _entries(content):
        if section not in ("Container", "Pod") or key not in _REF_KEYS:
            continue
        # An empty value clears a list; other keys keep only their last value.
        if not value or key not in _LIST_KEYS:
            values[key] = []
        if value:
            values[key].append(value)
    return values


def _mount_source(mount: str) -> str:
    """The source of a ``Mount=type=volume|bind,...`` value, or ''."""
    options = dict(option.partition("=")[::2] for option in mount.split(","))
    if options.get("type") not in ("volume", "bind"):
        return ""
    return options.get("source") or options.get("src") or ""


def _names_quadlet(name: str) -> bool:
    return "/" not in name and _QUADLET_REF_RE.fullmatch(name) is not None


def _unique(names) -> list[str]:
    return list(dict.fromkeys(names))


def _is_host_path(source: str) -> bool:
    return source.startswith(("/", ".", "%", "~"))


def _storage_sources(volumes: list[str], mounts: list[str]) -> list[str]:
    """What ``Volume=`` and ``Mount=`` read from. ``Volume=/data`` alone is anonymous: nothing to report."""
    named = [value.split(":", 1)[0] for value in volumes if ":" in value]
    return named + [source for source in map(_mount_source, mounts) if source]


def parse_references(content: str) -> References:
    """Sort what the quadlet refers to into other quadlets, named volumes and host paths."""
    values = _assignments(content)
    storage = _storage_sources(values["Volume"], values["Mount"])
    others = [value.split(":", 1)[0] for value in values["Network"]] + values["Pod"] + values["Image"]
    plain = [source for source in storage if not _names_quadlet(source)]
    return References(
        quadlets=_unique(filter(_names_quadlet, storage + others)),
        volumes=_unique(source for source in plain if not _is_host_path(source)),
        host_paths=_unique(filter(_is_host_path, plain)),
    )


def _check_file(path: str, scope: str) -> str:
    """Return the normalized path of a transferable file, or raise InvalidTransferError."""
    if scope not in VALID_SCOPES:
        raise InvalidTransferError("Invalid scope")
    try:
        normalized = ensure_within_quadlet_dir(path, scope)
    except ValueError as exc:
        raise InvalidTransferError(f"Path is outside the quadlet directory for scope {scope!r}") from exc
    name = posixpath.basename(normalized)
    if quadlet_type_of(name) not in TRANSFERABLE_TYPES or not _FILE_NAME_RE.fullmatch(name):
        raise InvalidTransferError("Only container and pod quadlets can be transferred.")
    return normalized


async def eligible_destinations(source_id: int, path: str, scope: str) -> tuple[str, list[tuple[int, str]]]:
    """The source's name, and the (id, name) of each server that manages ``scope``."""
    _check_file(path, scope)
    async with get_db_connection() as db, db.execute("SELECT id, name, scope_filter FROM servers ORDER BY name") as cursor:
        servers = await cursor.fetchall()
    source_name = next((name for server_id, name, _ in servers if server_id == source_id), None)
    if source_name is None:
        raise InvalidTransferError("Unknown source server")
    return source_name, [
        (server_id, name) for server_id, name, scopes in servers
        if server_id != source_id and scopes in ("both", scope)
    ]


async def _destination_exists(server_id: int, directory: str, path: str, scope: str) -> bool | None:
    """Whether ``path`` exists, or None if that could not be established.

    `stat` exits 1 for a missing file and sudo exits 1 when it refuses, so the
    directory is asked for as well: "absent" only counts when it was printed.
    """
    probe = f"{directory}/."
    output = await pool.execute_command(
        server_id, f"stat -c '%n %Y' {shlex.quote(probe)} {shlex.quote(path)}",
        use_sudo=is_global_scope(scope), ok_exit_statuses=frozenset({1}),
    )
    printed = {line.rsplit(" ", 1)[0] for line in output.splitlines()}
    if path in printed:
        return True
    return False if probe in printed else None


async def _missing_quadlets(server_id: int, directory: str, names: list[str], scope: str) -> list[str]:
    if not names:
        return []
    # Exit 1 means the directory is not there yet, so nothing in it is either.
    listing = await pool.execute_command(
        server_id, f"find {shlex.quote(directory)} -type f -maxdepth 1",
        use_sudo=is_global_scope(scope), ok_exit_statuses=frozenset({1}),
    )
    present = {posixpath.basename(line) for line in listing.splitlines()}
    return [name for name in names if name not in present]


async def plan_transfer(source_id: int, dest_id: int, path: str, scope: str) -> TransferPlan:
    """Read the source file and check the destination. Writes nothing."""
    source_name, destinations = await eligible_destinations(source_id, path, scope)
    dest_name = dict(destinations).get(dest_id)
    if dest_name is None:
        raise InvalidTransferError("The destination must be another server that manages this scope.")
    source_path = _check_file(path, scope)
    if posixpath.dirname(source_path) != await quadlet_dir_for_scope(source_id, scope):
        raise InvalidTransferError("Path is outside the source server's quadlet directory")

    content = await pool.execute_command(source_id, f"cat {shlex.quote(source_path)}", use_sudo=is_global_scope(scope))
    directory = await quadlet_dir_for_scope(dest_id, scope)
    file_name = posixpath.basename(source_path)
    dest_path = f"{directory}/{file_name}"
    references = parse_references(content)
    return TransferPlan(
        source_name=source_name, dest_name=dest_name, file_name=file_name, scope=scope, content=content,
        dest_path=dest_path, exists=await _destination_exists(dest_id, directory, dest_path, scope),
        references=references, missing=await _missing_quadlets(dest_id, directory, references.quadlets, scope),
    )


def _already_exists(plan: TransferPlan) -> TransferRefusedError:
    return TransferRefusedError(f"{plan.file_name} already exists on {plan.dest_name}. Nothing was changed.")


async def _write_global(dest_id: int, plan: TransferPlan) -> None:
    exists = await _destination_exists(dest_id, posixpath.dirname(plan.dest_path), plan.dest_path, plan.scope)
    if exists:
        raise _already_exists(plan)
    if exists is None:
        raise TransferRefusedError(
            f"Could not check whether {plan.file_name} already exists on {plan.dest_name}. Nothing was changed.")
    try:
        await write_remote_file(dest_id, plan.dest_path, plan.content, use_sudo=True)
    except Exception as exc:
        logger.exception("Transfer write failed")
        try:
            await pool.execute_command(dest_id, f"rm -f {shlex.quote(plan.dest_path)}", use_sudo=True)
        except Exception as cleanup_exc:
            logger.exception("Transfer cleanup failed")
            raise TransferRefusedError(
                f"The copy failed, and {plan.dest_name} may hold an incomplete {plan.dest_path}. "
                "Delete it before trying again.") from cleanup_exc
        raise TransferRefusedError(f"The copy to {plan.dest_name} failed. Nothing was left behind.") from exc


async def _write_user(dest_id: int, plan: TransferPlan) -> None:
    args = (posixpath.dirname(plan.dest_path), plan.dest_path, str(len(plan.content.encode())))
    command = f"sh -c {shlex.quote(PUBLISH_SCRIPT)} sh {' '.join(map(shlex.quote, args))}"
    try:
        await pool.execute_command(dest_id, command, stdin=plan.content)
    except SSHCommandError as exc:
        if exc.exit_status == EXISTS_STATUS:
            raise _already_exists(plan) from exc
        logger.exception("Transfer write failed")
        raise TransferRefusedError(f"The copy to {plan.dest_name} failed. Nothing was left behind.") from exc


async def _load_unit(dest_id: int, plan: TransferPlan) -> TransferResult:
    """Reload systemd and look at the unit. The file is in place, so nothing here raises."""
    result = TransferResult(plan, unit_name_for(plan.file_name), loaded=None, is_template="@." in plan.file_name)
    try:
        await systemctl_action(dest_id, "daemon-reload", "", scope=plan.scope)
        if not result.is_template:
            states = await fetch_unit_states(dest_id, [result.unit_name], plan.scope)
            result.loaded = states.get(result.unit_name, {}).get("load_state") == "loaded"
    except Exception:
        logger.exception("Reload after transfer failed")
        result.check_failed = True
    return result


async def execute_transfer(source_id: int, dest_id: int, path: str, scope: str) -> TransferResult:
    """Copy the file, then reload the destination. Raises TransferRefusedError if nothing was copied."""
    plan = await plan_transfer(source_id, dest_id, path, scope)
    if plan.exists:
        raise _already_exists(plan)
    use_sudo = is_global_scope(scope)
    async with _locks[(dest_id, plan.dest_path)]:
        await pool.execute_command(dest_id, f"mkdir -p {shlex.quote(posixpath.dirname(plan.dest_path))}", use_sudo=use_sudo)
        await (_write_global if use_sudo else _write_user)(dest_id, plan)
    try:
        await record_quadlet_row(dest_id, plan.dest_path, scope, plan.content, use_sudo)
    except Exception as exc:
        logger.warning(f"Quadlet row bookkeeping failed (transfer was OK): {exc}")
    return await _load_unit(dest_id, plan)
