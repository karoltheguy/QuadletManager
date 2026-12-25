"""An unknown username costs the same Argon2 verify as a wrong password (#508).

Returning 401 before any hashing for a missing account makes the response
time reveal which usernames exist, despite the identical error message.
"""
from unittest.mock import patch

import pytest
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi.testclient import TestClient

from api.routers import auth_pages
from main import app
from tests.accounts import create_user, submit_login


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", False), TestClient(app) as test_client:
        yield test_client


def _verify_calls(client, username):
    """Log in as ``username`` with a wrong password; return (response, verify outcomes)."""
    real_verify = PasswordHasher.verify
    outcomes = []

    def _recording_verify(self, stored_hash, password):
        try:
            result = real_verify(self, stored_hash, password)
        except Exception as exc:
            outcomes.append((stored_hash, type(exc)))
            raise
        outcomes.append((stored_hash, None))
        return result

    with patch.object(PasswordHasher, "verify", _recording_verify):
        response = submit_login(client, username, password="not-the-password")
    return response, outcomes


@pytest.mark.unit
def test_dummy_hash_is_a_real_argon2_hash():
    # An invalid hash fails in microseconds with InvalidHashError: no KDF runs.
    with pytest.raises(VerifyMismatchError):
        PasswordHasher().verify(auth_pages._DUMMY_PASSWORD_HASH, "anything")


@pytest.mark.unit
def test_unknown_username_runs_a_full_verify(client):
    response, outcomes = _verify_calls(client, "nobody")

    assert outcomes == [(auth_pages._DUMMY_PASSWORD_HASH, VerifyMismatchError)]
    assert response.status_code == 401


@pytest.mark.unit
def test_unknown_username_looks_like_a_wrong_password(client):
    create_user("alice")
    known, _ = _verify_calls(client, "alice")
    unknown, _ = _verify_calls(client, "nobody")

    assert unknown.status_code == known.status_code == 401
    assert "Invalid username or password" in unknown.text
    assert "Invalid username or password" in known.text
    assert "qm_session" not in unknown.cookies
