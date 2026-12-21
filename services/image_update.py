"""Update a container quadlet to the latest image (#518).

Only .container files take part: a pod has no image of its own, and an
``Image=`` that names a ``.image`` or ``.build`` quadlet is built or pulled by
that quadlet, not by ``podman pull``.
"""

import re
import shlex

from services.ssh_manager import pool
from services.systemd_manager import ROOTLESS_ENV_PREFIX, VALID_SCOPES

# A large image can take minutes; the pool's 30 s default would cut it off.
PULL_TIMEOUT = 600.0

_SECTION_RE = re.compile(r"^\[(.+)\]$")
# name[:tag][@digest] with an optional registry[:port]/ prefix. The leading
# alphanumeric keeps it from being read as an option, and the character set
# leaves no room for whitespace or shell syntax.
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*\Z")
_QUADLET_REF_SUFFIXES = (".image", ".build")


def container_image(content: str) -> str | None:
    """Return the ``Image=`` of the ``[Container]`` section, or None.

    A later assignment wins, as it does for systemd's single-valued keys.
    """
    section, image = None, None
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        header = _SECTION_RE.match(line)
        if header:
            section = header.group(1)
            continue
        key, sep, value = line.partition("=")
        if section == "Container" and sep and key.strip() == "Image":
            image = value.strip() or None
    return image


def pullable(ref: str | None) -> bool:
    """True for a plain registry reference that ``podman pull`` can take."""
    return bool(ref) and _REF_RE.match(ref) is not None and not ref.endswith(_QUADLET_REF_SUFFIXES)


async def pull_image(server_id: int, ref: str, scope: str) -> str:
    """Pull ``ref`` in ``scope``: through sudo for global, rootless for user."""
    if not pullable(ref):
        raise ValueError(f"Not a pullable image reference: {ref!r}")
    if scope not in VALID_SCOPES:
        raise ValueError(f"Invalid scope: {scope!r}")
    cmd = f"podman pull -- {shlex.quote(ref)}"
    if scope == "user":
        return await pool.execute_command(server_id, f"{ROOTLESS_ENV_PREFIX} {cmd}", use_sudo=False, timeout=PULL_TIMEOUT)
    return await pool.execute_command(server_id, cmd, use_sudo=True, timeout=PULL_TIMEOUT)
