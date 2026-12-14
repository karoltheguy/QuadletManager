"""The test environment must only be reachable from loopback (see #500, #573).

The SSH hosts give a test key root through sudo, and the app signs every visitor
in as an admin. Publishing either on every interface hands that access to anyone
who can reach the developer machine or runner.
"""

import os
import re

import pytest
import yaml

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel_path):
    with open(os.path.join(BASE_DIR, rel_path)) as f:
        return f.read()


def _compose_ports():
    compose = yaml.safe_load(_read("docker-compose.test.yml"))
    for name, service in compose["services"].items():
        for mapping in service.get("ports", []):
            yield name, str(mapping)


@pytest.mark.unit
def test_compose_ports_bind_to_loopback():
    ports = list(_compose_ports())
    assert ports, "expected port mappings in docker-compose.test.yml"
    exposed = [(name, m) for name, m in ports if not m.startswith("127.0.0.1:")]
    assert not exposed, f"ports published on all interfaces: {exposed}"


@pytest.mark.unit
def test_podman_e2e_ssh_port_binds_to_loopback():
    mappings = re.findall(r'-p\s+"([^"]*:22)"', _read("scripts/podman-e2e.sh"))
    assert mappings, "expected an SSH -p mapping in scripts/podman-e2e.sh"
    exposed = [m for m in mappings if not m.startswith("127.0.0.1:")]
    assert not exposed, f"SSH port published on all interfaces: {exposed}"


@pytest.mark.unit
def test_remote_systemd_has_no_password_login():
    dockerfile = _read("Dockerfile.test.systemd")
    assert "chpasswd" not in dockerfile, "editor must not have a known password"
    assert "PasswordAuthentication no" in dockerfile, (
        "sshd must refuse password login explicitly"
    )
