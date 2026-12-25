"""Adding a user reports a duplicate name, and only that, as a duplicate name."""
from unittest.mock import patch

import aiosqlite
import pytest

from api.routers.users import settings_add_user
from core.database import get_db_connection, init_db


async def _add(username):
    return await settings_add_user(
        request=None, username=username, password="pass", user_role="viewer",
        new_is_admin=False, role="editor", is_admin=True,
    )


@pytest.mark.unit
async def test_duplicate_username_is_reported_as_a_conflict():
    await init_db()

    response = await _add("admin")

    assert response.status_code == 409
    assert b"Username already exists" in response.body


@pytest.mark.unit
async def test_other_database_errors_are_not_reported_as_a_duplicate():
    await init_db()
    async with get_db_connection() as db:
        with patch.object(db, "execute", side_effect=aiosqlite.OperationalError("database is locked")), \
             patch("api.routers.users.get_db_connection") as connection:
            connection.return_value.__aenter__.return_value = db
            connection.return_value.__aexit__.return_value = False
            with pytest.raises(aiosqlite.OperationalError, match="locked"):
                await _add("someone-new")
