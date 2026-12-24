"""Parse and describe SSH host keys that an admin supplies (#510).

A server with no pinned key trusts whatever key its first connection presents.
Admins can instead paste the host's OpenSSH public key line (for example from
/etc/ssh/ssh_host_ed25519_key.pub, read on the host's console). It is pinned
before any connection, so the existing pinned-key path verifies it during the
handshake. A bare fingerprint would not do: it carries no key type, and
asyncssh offers RSA before ed25519, so a multi-key host would present a
different key from the one fingerprinted.
"""
import asyncssh


def normalize_host_key(text: str) -> str | None:
    """Return the key as one ``<type> <base64>`` line, or None when blank.

    Raises ValueError for anything but exactly one public key line. asyncssh
    would accept a private key (deriving its public half) and ignore extra
    lines, so both are refused here instead of being silently pinned.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    if len(lines) > 1 or "PRIVATE KEY" in text:
        raise ValueError("Paste exactly one public key line, such as the host's ssh_host_ed25519_key.pub.")
    try:
        key = asyncssh.import_public_key(lines[0])
    except (asyncssh.KeyImportError, ValueError) as exc:
        raise ValueError("Not an OpenSSH public key line.") from exc
    key.set_comment(None)
    return key.export_public_key().decode().strip()


def host_key_fingerprint(stored: str) -> str:
    """Describe a pinned key as ``<type> SHA256:<hash>``, as ``ssh-keygen -lf`` prints it."""
    try:
        key = asyncssh.import_public_key(stored)
    except (asyncssh.KeyImportError, ValueError):
        return "unreadable"
    return f"{key.get_algorithm()} {key.get_fingerprint('sha256')}"
