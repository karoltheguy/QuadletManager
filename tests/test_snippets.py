"""Reusable quadlet snippets: table, seed and API (see #576)."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from api import auth
from api import routes
from core import database
from main import app
from tests.accounts import create_user, query, submit_login

pytestmark = pytest.mark.unit

URL = "/api/snippets"
SEED_NAME = "Traefik labels"


def _restart():
    asyncio.run(database.init_db())


@pytest.fixture
def client(monkeypatch):
    create_user("ed", role="editor")
    create_user("vi", role="viewer")
    monkeypatch.setattr(routes.global_config, "dev_auto_login", False)
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def _as(client, username):
    client.cookies.clear()
    response = submit_login(client, username)
    assert response.status_code == 303, response.text
    client.cookies.set(auth.COOKIE_NAME, response.cookies[auth.COOKIE_NAME])
    return client


def _names(client):
    return [s["name"] for s in client.get(URL).json()]


def _seed(client):
    return next(s for s in client.get(URL).json() if s["name"] == SEED_NAME)


def _create(client, name="Proxy", section="Container", content="Label=a=b\n"):
    return client.post(URL, data={"name": name, "section": section, "content": content})


def test_existing_database_upgrades_without_losing_data():
    query("DROP TABLE IF EXISTS snippets")
    query("PRAGMA user_version = 5")
    user_id = create_user("kept")

    _restart()

    assert query("SELECT username FROM users WHERE id = ?", (user_id,)) == [("kept",)]
    assert query("SELECT name FROM snippets") == [(SEED_NAME,)]


def test_seed_is_a_container_snippet_with_placeholders(client):
    seed = _seed(_as(client, "vi"))
    assert seed["section"] == "Container"
    assert "traefik" in seed["content"]
    assert "${1:" in seed["content"]


def test_editor_can_create_update_and_delete(client):
    _as(client, "ed")
    created = _create(client)
    assert created.status_code == 201, created.text
    snippet_id = created.json()["id"]
    assert "Proxy" in _names(client)

    updated = client.put(
        f"{URL}/{snippet_id}", data={"name": "Proxy2", "section": "Service", "content": "Restart=always\n"}
    )
    assert updated.status_code == 200, updated.text
    row = next(s for s in client.get(URL).json() if s["id"] == snippet_id)
    assert (row["name"], row["section"], row["content"]) == ("Proxy2", "Service", "Restart=always\n")

    assert client.delete(f"{URL}/{snippet_id}").status_code == 200
    assert "Proxy2" not in _names(client)


def test_viewer_can_list_but_every_write_is_forbidden(client):
    seed_id = _seed(_as(client, "vi"))["id"]
    form = {"name": "X", "section": "Container", "content": ""}
    assert client.get(URL).status_code == 200
    assert client.post(URL, data=form).status_code == 403
    assert client.put(f"{URL}/{seed_id}", data=form).status_code == 403
    assert client.delete(f"{URL}/{seed_id}").status_code == 403
    assert SEED_NAME in _names(client)


def test_duplicate_name_is_rejected(client):
    _as(client, "ed")
    response = _create(client, name=SEED_NAME)
    assert response.status_code == 409
    assert SEED_NAME in response.json()["detail"]


def test_rename_onto_an_existing_name_is_rejected(client):
    _as(client, "ed")
    snippet_id = _create(client).json()["id"]
    response = client.put(f"{URL}/{snippet_id}", data={"name": SEED_NAME, "section": "Container", "content": ""})
    assert response.status_code == 409


@pytest.mark.parametrize("section", ["Bogus", "container", ""])
def test_unknown_section_is_rejected(client, section):
    _as(client, "ed")
    response = _create(client, section=section)
    assert response.status_code in (400, 422)
    if response.status_code == 400:
        assert "section" in response.json()["detail"].lower()
    assert "Proxy" not in _names(client)


def test_unknown_id_is_not_found(client):
    _as(client, "ed")
    form = {"name": "X", "section": "Container", "content": ""}
    assert client.put(f"{URL}/99999", data=form).status_code == 404
    assert client.delete(f"{URL}/99999").status_code == 404


def test_deleting_the_seed_survives_a_restart(client):
    _as(client, "ed")
    assert client.delete(f"{URL}/{_seed(client)['id']}").status_code == 200
    _restart()
    assert SEED_NAME not in _names(client)


def test_editing_the_seed_survives_a_restart(client):
    _as(client, "ed")
    seed_id = _seed(client)["id"]
    form = {"name": SEED_NAME, "section": "Container", "content": "Label=mine\n"}
    assert client.put(f"{URL}/{seed_id}", data=form).status_code == 200
    _restart()
    assert _seed(client)["content"] == "Label=mine\n"
