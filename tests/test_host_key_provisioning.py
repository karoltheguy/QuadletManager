"""Admins can supply a server's host key instead of trusting the first one seen (#510).

Without a pinned key, the first connection pins whatever key is presented, so
an attacker on the path at that moment pins their own. Adding or re-pinning a
server now takes the host's OpenSSH public key line, which is pinned before
any connection, and the server list shows the pinned key's SHA256
fingerprint so a trust-on-first-use pin can be checked against
`ssh-keygen -lf` on the host.
"""
from unittest.mock import MagicMock, patch

import asyncssh
import pytest
from fastapi.testclient import TestClient

from services.ssh_manager import pool
from core.host_keys import host_key_fingerprint, normalize_host_key
from main import app
from tests.accounts import query


@pytest.fixture(scope="module")
def host_key():
    return asyncssh.generate_private_key("ssh-ed25519")


def _line(key, comment="root@host"):
    key = key.convert_to_public()
    key.set_comment(comment)
    return key.export_public_key().decode()


def _bare(key):
    public = key.convert_to_public()
    public.set_comment(None)
    return public.export_public_key().decode().strip()


# --- core.host_keys ---------------------------------------------------------

@pytest.mark.unit
def test_normalize_drops_comment_and_whitespace(host_key):
    assert normalize_host_key("  " + _line(host_key) + "\n") == _bare(host_key)


@pytest.mark.unit
@pytest.mark.parametrize("blank", ["", "   ", "\n"])
def test_normalize_blank_means_no_key(blank):
    assert normalize_host_key(blank) is None


@pytest.mark.unit
def test_normalize_rejects_garbage():
    with pytest.raises(ValueError):
        normalize_host_key("SHA256:abc")


@pytest.mark.unit
def test_normalize_rejects_a_private_key(host_key):
    # asyncssh would quietly derive the public half; a pasted secret is a mistake.
    with pytest.raises(ValueError):
        normalize_host_key(host_key.export_private_key().decode())


@pytest.mark.unit
def test_normalize_rejects_several_keys(host_key):
    other = asyncssh.generate_private_key("ssh-ed25519")
    with pytest.raises(ValueError):
        normalize_host_key(_line(host_key) + "\n" + _line(other))


@pytest.mark.unit
def test_fingerprint_names_type_and_sha256(host_key):
    expected = host_key.convert_to_public().get_fingerprint("sha256")
    assert host_key_fingerprint(_bare(host_key)) == f"ssh-ed25519 {expected}"


@pytest.mark.unit
def test_fingerprint_of_a_corrupt_key():
    assert host_key_fingerprint("not a key") == "unreadable"


# --- routes -----------------------------------------------------------------

@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", True), TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def ssh_key(client):
    query("INSERT INTO ssh_keys (key_name, encrypted_private_key) VALUES ('k', x'00')")
    return query("SELECT id FROM ssh_keys")[0][0]


def _add_server(client, ssh_key, host_key_text):
    return client.post("/api/settings/servers", data={
        "name": "s1", "ip_address": "10.0.0.1", "ssh_user": "u",
        "ssh_key_id": ssh_key, "host_key": host_key_text,
    })


def _stored_keys():
    return [row[0] for row in query("SELECT host_key FROM servers")]


@pytest.mark.unit
def test_add_server_pins_the_supplied_key(client, ssh_key, host_key):
    response = _add_server(client, ssh_key, _line(host_key))

    assert response.status_code == 200
    assert _stored_keys() == [_bare(host_key)]


@pytest.mark.unit
def test_add_server_without_a_key_stays_unpinned(client, ssh_key):
    assert _add_server(client, ssh_key, "").status_code == 200
    assert _stored_keys() == [None]


@pytest.mark.unit
def test_add_server_refuses_a_malformed_key(client, ssh_key):
    assert _add_server(client, ssh_key, "SHA256:abc").status_code == 400
    assert _stored_keys() == []


@pytest.fixture
def server(client, ssh_key, host_key):
    query(
        "INSERT INTO servers (id, name, ip_address, ssh_user, ssh_key_id, host_key) "
        "VALUES (1, 's1', '10.0.0.1', 'u', ?, ?)",
        (ssh_key, _bare(host_key)),
    )
    pool.connections[1] = MagicMock()
    yield 1
    pool.connections.pop(1, None)


def _repin(client, host_key_text):
    return client.post("/api/settings/servers/1/repin-host-key", data={"host_key": host_key_text})


@pytest.mark.unit
def test_repin_with_a_key_pins_it(client, server):
    new_key = asyncssh.generate_private_key("ssh-ed25519")

    assert _repin(client, _line(new_key)).status_code == 200
    assert _stored_keys() == [_bare(new_key)]
    assert 1 not in pool.connections


@pytest.mark.unit
def test_repin_blank_clears_the_key(client, server):
    assert _repin(client, "").status_code == 200
    assert _stored_keys() == [None]
    assert 1 not in pool.connections


@pytest.mark.unit
def test_repin_malformed_changes_nothing(client, server, host_key):
    assert _repin(client, "SHA256:abc").status_code == 400
    assert _stored_keys() == [_bare(host_key)]
    assert 1 in pool.connections


@pytest.mark.unit
def test_server_list_shows_the_pinned_fingerprint(client, server, host_key):
    html = client.get("/api/settings/servers").text
    assert host_key.convert_to_public().get_fingerprint("sha256") in html


@pytest.mark.unit
def test_server_list_says_when_not_pinned(client, server):
    query("UPDATE servers SET host_key = NULL")
    assert "not pinned yet" in client.get("/api/settings/servers").text


@pytest.mark.unit
def test_server_list_flags_a_corrupt_key(client, server):
    query("UPDATE servers SET host_key = 'garbage'")
    assert "unreadable" in client.get("/api/settings/servers").text


@pytest.mark.unit
def test_add_form_has_a_labelled_host_key_field(client):
    html = client.get("/").text
    assert 'for="add-server-host-key"' in html
    assert 'id="add-server-host-key"' in html
