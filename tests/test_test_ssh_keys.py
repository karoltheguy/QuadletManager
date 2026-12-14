"""Test SSH hosts must trust a key generated per run, never a committed one (#500).

Every test host grants its account root through sudo, so whoever holds the
private key holds root on that host. A key in a public repository is held by
everyone.
"""

import re
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
KEYGEN = "scripts/gen-test-ssh-key.sh"
PUBLIC_KEY = ".cache/test-ssh/id_ed25519.pub"
# Split so this file does not match its own search.
COMMITTED_KEY = "fixtures/" + "test_key"

HOST_DOCKERFILES = ["Dockerfile.test.systemd", "Dockerfile.podman-host"]
SSH_SERVICES = ["remote-systemd", "podman-host"]


def _read(rel_path):
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


def _code(text):
    """Drop comment lines: the contract is what a file does, not what it says."""
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _shell_function(name):
    match = re.search(
        rf"^{name}\(\) \{{\n(.*?)^\}}\n",
        _read("scripts/podman-e2e.sh"),
        re.DOTALL | re.MULTILINE,
    )
    assert match, f"{name}() not found in scripts/podman-e2e.sh"
    return _code(match.group(1))


def _generate(key_path):
    subprocess.run(
        ["bash", str(REPO_ROOT / KEYGEN), str(key_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return key_path.read_text(encoding="utf-8")


@pytest.mark.unit
def test_no_key_pair_is_committed_or_referenced():
    tracked = subprocess.run(
        ["git", "grep", "-lF", COMMITTED_KEY],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert tracked.returncode in (0, 1), tracked.stderr
    assert tracked.stdout.split() == []
    assert not list((REPO_ROOT / "tests" / "fixtures").glob("test_key*"))


@pytest.mark.unit
def test_generated_key_is_private_to_the_invoking_user(tmp_path):
    key = tmp_path / "ssh" / "id_ed25519"
    _generate(key)

    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700
    assert key.with_suffix(".pub").read_text().startswith("ssh-ed25519 ")


@pytest.mark.unit
def test_each_run_generates_a_different_key(tmp_path):
    key = tmp_path / "ssh" / "id_ed25519"
    first = _generate(key)
    second = _generate(key)
    assert first != second


@pytest.mark.unit
@pytest.mark.parametrize("dockerfile", HOST_DOCKERFILES)
def test_host_images_contain_no_key(dockerfile):
    code = _code(_read(dockerfile))
    assert "authorized_keys" not in code, "a key is baked into the image"
    assert "AuthorizedKeysCommand " in code, "sshd must read the mounted key"


@pytest.mark.unit
@pytest.mark.parametrize("service", SSH_SERVICES)
def test_compose_mounts_the_generated_public_key(service):
    compose = yaml.safe_load(_read("docker-compose.test.yml"))
    mounts = [
        volume
        for volume in compose["services"][service].get("volumes", [])
        if isinstance(volume, dict) and volume["source"].endswith(PUBLIC_KEY)
    ]
    assert len(mounts) == 1, f"{service} does not mount {PUBLIC_KEY}"
    assert mounts[0]["read_only"] is True
    # Otherwise a missing key silently becomes an empty directory.
    assert mounts[0]["bind"]["create_host_path"] is False


@pytest.mark.unit
def test_every_ci_compose_up_generates_a_key_first():
    workflow = yaml.safe_load(_read(".github/workflows/tests.yml"))
    starts = [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "up -d --build" in step.get("run", "")
    ]
    assert starts, "expected CI steps that start the compose environment"
    for script in starts:
        assert KEYGEN in script
        assert script.index(KEYGEN) < script.index("up -d --build")


@pytest.mark.unit
def test_podman_e2e_up_generates_and_mounts_a_key():
    body = _shell_function("cmd_up")
    assert "gen-test-ssh-key.sh" in body
    assert re.search(r"(-v|--volume|--mount)\s+\S*\.pub", body)


@pytest.mark.unit
def test_loopback_setup_revokes_the_previous_key():
    """Appending would leave an older, possibly public, key authorized."""
    body = _shell_function("cmd_setup_local")
    assert "gen-test-ssh-key.sh" in body
    assert not re.search(r'>>\s*"\$authkeys"', body)
