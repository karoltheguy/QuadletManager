import logging

import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient
from api.routers import app_settings
from main import app
from tests.accounts import login as _login, query


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", False):
        with TestClient(app) as test_client:
            yield test_client


@pytest.fixture(autouse=True)
def reset_log_level():
    """Log level is cached in-process; keep tests isolated from each other."""
    original = app_settings._log_level
    yield
    app_settings._log_level = original


@pytest.mark.unit
@pytest.mark.asyncio
async def test_load_log_level_ignores_invalid_stored_value():
    query("INSERT INTO settings (key, value) VALUES ('log_level', 'VERBOSE')")

    logger = logging.getLogger("quadlet-manager")
    original_level = logger.level

    await app_settings._load_log_level_from_db()

    assert logger.level == original_level


@pytest.mark.unit
def test_log_level_persists_and_applies_live(client):
    admin_cookie = _login(client, is_admin=True)

    response = client.put(
        "/api/settings/log-level",
        data={"log_level": "DEBUG"},
        cookies={"qm_session": admin_cookie},
    )
    assert response.status_code == 200
    assert query("SELECT value FROM settings WHERE key = 'log_level'") == [("DEBUG",)]
    assert logging.getLogger("quadlet-manager").level == logging.DEBUG
