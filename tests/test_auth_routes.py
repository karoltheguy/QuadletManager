import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient
from main import app
import hashlib
from tests.accounts import create_user, query, submit_login

@pytest.fixture
def client():
    # Make sure DEV_AUTO_LOGIN is disabled for these tests
    with patch("core.config_loader.global_config.dev_auto_login", False):
        with TestClient(app) as test_client:
            yield test_client

@pytest.fixture
def accounts(client):
    create_user("editor", is_admin=True)
    create_user("flagged", role="viewer", must_change_password=True)


@pytest.mark.unit
def test_login_page_unauthenticated(client):
    response = client.get("/login")
    assert response.status_code == 200
    assert "Login" in response.text

@pytest.mark.unit
def test_login_submit_success(client, accounts):
    response = client.post("/login", data={"username": "editor", "password": "password123"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert "qm_session" in response.cookies

@pytest.mark.unit
def test_login_submit_invalid_password(client, accounts):
    response = client.post("/login", data={"username": "editor", "password": "wrong_password"}, follow_redirects=False)
    assert response.status_code == 401
    assert "Invalid username or password" in response.text

@pytest.mark.unit
def test_login_submit_unknown_user(client, accounts):
    response = client.post("/login", data={"username": "unknown", "password": "password123"}, follow_redirects=False)
    assert response.status_code == 401
    assert "Invalid username or password" in response.text

@pytest.mark.unit
def test_logout(client, accounts):
    # Get cookie
    response = client.post("/login", data={"username": "editor", "password": "password123"}, follow_redirects=False)
    cookie = response.cookies["qm_session"]
    
    # Logout
    logout_resp = client.get("/logout", cookies={"qm_session": cookie}, follow_redirects=False)
    assert logout_resp.status_code == 303
    assert logout_resp.headers["location"] == "/login"

@pytest.mark.unit
def test_access_dashboard_unauthenticated(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"

@pytest.mark.unit
def test_login_page_redirects_when_authenticated(client, accounts):
    response = client.post("/login", data={"username": "editor", "password": "password123"}, follow_redirects=False)
    cookie = response.cookies["qm_session"]
    
    # Try accessing /login again
    resp = client.get("/login", cookies={"qm_session": cookie}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"

@pytest.mark.unit
def test_invalid_session_cookie(client):
    # Fake/tampered cookie
    resp = client.get("/", cookies={"qm_session": "bad_cookie"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"

@pytest.mark.unit
def test_login_rejects_legacy_sha256_hash(client):
    # A user row still holding a legacy SHA256 hash (pre-Argon2 migration) must be
    # rejected, not silently upgraded — the SHA256 fallback has been removed.
    create_user("legacy", password_hash=hashlib.sha256(b"password123").hexdigest())

    response = client.post("/login", data={"username": "legacy", "password": "password123"}, follow_redirects=False)
    assert response.status_code == 401
    assert "Invalid username or password" in response.text

@pytest.mark.unit
def test_login_submit_redirects_to_change_password_when_flagged(client, accounts):
    response = client.post("/login", data={"username": "flagged", "password": "password123"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/change-password"


@pytest.mark.unit
def test_change_password_success_clears_flag(client, accounts):
    login_resp = client.post(
        "/login", data={"username": "flagged", "password": "password123"}, follow_redirects=False
    )
    assert login_resp.status_code == 303
    assert login_resp.headers["location"] == "/change-password"
    old_cookie = login_resp.cookies["qm_session"]

    change_resp = client.post(
        "/change-password",
        data={"new_password": "newpassword456", "confirm_password": "newpassword456"},
        cookies={"qm_session": old_cookie},
        follow_redirects=False,
    )

    assert change_resp.status_code == 303
    assert change_resp.headers["location"] == "/"

    assert query("SELECT must_change_password FROM users WHERE username = 'flagged'") == [(0,)]
    assert submit_login(client, "flagged", "newpassword456").headers["location"] == "/"

    assert "qm_session" in change_resp.cookies
    new_cookie = change_resp.cookies["qm_session"]
    assert new_cookie != old_cookie


@pytest.mark.unit
def test_change_password_mismatched_passwords_shows_error(client, accounts):
    login_resp = client.post(
        "/login", data={"username": "flagged", "password": "password123"}, follow_redirects=False
    )
    cookie = login_resp.cookies["qm_session"]

    change_resp = client.post(
        "/change-password",
        data={"new_password": "abc123", "confirm_password": "different"},
        cookies={"qm_session": cookie},
        follow_redirects=False,
    )

    assert change_resp.status_code == 400
    assert "Passwords do not match" in change_resp.text

    assert submit_login(client, "flagged").status_code == 303, "the password must be unchanged"


@pytest.mark.unit
def test_flagged_user_redirected_from_dashboard_not_just_login(client, accounts):
    login_resp = client.post(
        "/login", data={"username": "flagged", "password": "password123"}, follow_redirects=False
    )
    cookie = login_resp.cookies["qm_session"]

    dashboard_resp = client.get("/", cookies={"qm_session": cookie}, follow_redirects=False)
    assert dashboard_resp.status_code == 303
    assert dashboard_resp.headers["location"] == "/change-password"


@pytest.mark.unit
def test_flag_persists_across_logout_login(client, accounts):
    first_login = client.post(
        "/login", data={"username": "flagged", "password": "password123"}, follow_redirects=False
    )
    assert first_login.status_code == 303
    assert first_login.headers["location"] == "/change-password"
    cookie = first_login.cookies["qm_session"]

    logout_resp = client.get("/logout", cookies={"qm_session": cookie}, follow_redirects=False)
    assert logout_resp.status_code == 303
    assert logout_resp.headers["location"] == "/login"

    second_login = client.post(
        "/login", data={"username": "flagged", "password": "password123"}, follow_redirects=False
    )
    assert second_login.status_code == 303
    assert second_login.headers["location"] == "/change-password"
