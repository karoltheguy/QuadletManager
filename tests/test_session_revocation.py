"""A session must end when the account behind it changes (see #501).

The cookie is signed, not stored, so on its own it stays valid until it expires.
These tests hold on to a cookie, change the account, and replay the cookie the
way a stolen or forgotten one would be.
"""

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api.routers import websockets
from api import auth
from main import app
from tests.accounts import PASSWORD, create_user, query, submit_login

pytestmark = pytest.mark.unit

NEW_PASSWORD = "battery staple"
USERS_URL = "/api/settings/users"


@pytest.fixture
def alice_id():
    return create_user("alice", is_admin=True)


@pytest.fixture
def client(alice_id, monkeypatch):
    create_user("root", is_admin=True)
    create_user("flagged", must_change_password=True)
    monkeypatch.setattr(auth.global_config, "dev_auto_login", False)
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def _send(client, cookie, method, url, **kwargs):
    """Send exactly this cookie, whatever the client's own jar holds."""
    client.cookies.clear()
    headers = {"Cookie": f"{auth.COOKIE_NAME}={cookie}"}
    return client.request(method, url, headers=headers, **kwargs)


def _login(client, username, password=PASSWORD):
    client.cookies.clear()
    response = submit_login(client, username, password)
    assert response.status_code == 303, response.text
    return response.cookies[auth.COOKIE_NAME]


def _is_live(client, cookie):
    response = _send(client, cookie, "GET", USERS_URL)
    if response.status_code == 303:
        assert response.headers["location"] == "/login"
        return False
    assert response.status_code == 200
    return True


def _change_role(client, root, alice_id):
    return _send(client, root, "PUT", f"{USERS_URL}/{alice_id}", data={"user_role": "viewer"})


def _toggle_admin(client, root, alice_id):
    return _send(
        client, root, "PUT", f"{USERS_URL}/{alice_id}/admin", data={"is_admin_target": "false"}
    )


def _delete(client, root, alice_id):
    return _send(client, root, "DELETE", f"{USERS_URL}/{alice_id}")


@pytest.mark.parametrize("change_account", [_change_role, _toggle_admin, _delete])
def test_changing_an_account_ends_its_sessions(client, alice_id, change_account):
    root, alice = _login(client, "root"), _login(client, "alice")
    assert _is_live(client, alice)

    assert change_account(client, root, alice_id).status_code == 200

    assert not _is_live(client, alice)
    assert _is_live(client, root), "another user's session must survive"


def test_logout_ends_every_session_of_that_user(client):
    root = _login(client, "root")
    laptop, phone = _login(client, "alice"), _login(client, "alice")

    _send(client, laptop, "GET", "/logout")

    assert not _is_live(client, laptop)
    assert not _is_live(client, phone)
    assert _is_live(client, root)


def test_logout_with_a_revoked_cookie_leaves_newer_sessions_alone(client):
    old = _login(client, "alice")
    _send(client, old, "GET", "/logout")
    current = _login(client, "alice")

    response = _send(client, old, "GET", "/logout")

    assert response.headers["location"] == "/login"
    assert _is_live(client, current)


def test_changing_the_password_keeps_only_the_session_that_did_it(client):
    stolen, mine = _login(client, "alice"), _login(client, "alice")

    response = _send(
        client, mine, "POST", "/change-password",
        data={
            "current_password": PASSWORD,
            "new_password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD,
        },
    )

    assert response.status_code == 303
    assert _is_live(client, response.cookies[auth.COOKIE_NAME])
    assert not _is_live(client, stolen)
    assert not _is_live(client, mine)


@pytest.mark.parametrize("current", [{}, {"current_password": "wrong"}], ids=["missing", "wrong"])
def test_changing_the_password_requires_the_current_one(client, current):
    alice = _login(client, "alice")

    response = _send(
        client, alice, "POST", "/change-password",
        data={"new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD, **current},
    )

    assert response.status_code == 400
    assert "Current password is incorrect" in response.text
    _login(client, "alice", PASSWORD)


def test_forced_first_change_does_not_ask_for_the_current_password(client):
    flagged = _login(client, "flagged")
    assert 'name="current_password"' not in _send(client, flagged, "GET", "/change-password").text

    response = _send(
        client, flagged, "POST", "/change-password",
        data={"new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD},
    )

    assert response.status_code == 303
    _login(client, "flagged", NEW_PASSWORD)


def test_password_page_asks_for_the_current_password(client):
    alice = _login(client, "alice")
    assert 'name="current_password"' in _send(client, alice, "GET", "/change-password").text


def test_rights_come_from_the_account_not_the_cookie(client, alice_id):
    alice = _login(client, "alice")
    query("UPDATE users SET is_admin = 0 WHERE id = ?", (alice_id,))

    assert _send(client, alice, "GET", USERS_URL).status_code == 403


def test_a_recreated_username_does_not_revive_old_sessions(client, alice_id):
    alice = _login(client, "alice")
    _delete(client, _login(client, "root"), alice_id)
    create_user("alice", is_admin=True)

    assert not _is_live(client, alice)


def test_a_cookie_from_before_the_upgrade_is_rejected(client):
    """Cookies issued by older releases cannot be revoked, so they must not count."""
    legacy = auth.serializer.dumps(
        {"username": "alice", "role": "editor", "is_admin": True, "must_change_password": False}
    )
    assert not _is_live(client, legacy)


def test_login_page_is_shown_to_a_revoked_session(client):
    """Otherwise / and /login would redirect to each other forever."""
    alice = _login(client, "alice")
    _send(client, alice, "GET", "/logout")

    assert _send(client, alice, "GET", "/login").status_code == 200


@pytest.mark.parametrize("path", ["/ws/logs/1/web.service", "/ws/exec/1/web"])
def test_websockets_reject_a_revoked_session(client, monkeypatch, path):
    async def _must_not_run(websocket, *args, **kwargs):
        await websocket.accept()

    monkeypatch.setattr(websockets, "stream_logs_over_websocket", _must_not_run)
    monkeypatch.setattr(websockets, "exec_terminal_over_websocket", _must_not_run)
    alice = _login(client, "alice")
    _send(client, alice, "GET", "/logout")
    client.cookies.clear()

    with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(
        path, headers={"Cookie": f"{auth.COOKIE_NAME}={alice}"}
    ):
        pass

    assert closed.value.code == 4401
