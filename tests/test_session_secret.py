import os
import sys
import secrets
import stat

import pytest
import pytest_asyncio
import aiosqlite
import itsdangerous

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))


# ── Fixture: isolated DB for ensure_session_secret tests ─────────────────────

@pytest_asyncio.fixture
async def fresh_db(tmp_path):
    """Run init_db() against a temp database and restore DATABASE_PATH afterwards."""
    import core.database as db_module
    db_path = str(tmp_path / "test.db")
    original = db_module.DATABASE_PATH
    db_module.DATABASE_PATH = db_path
    try:
        await db_module.init_db()
        yield db_path
    finally:
        db_module.DATABASE_PATH = original


@pytest_asyncio.fixture
async def saved_routes_state():
    """Save/restore api.routes.SESSION_SECRET and api.routes.serializer, and clean the env var."""
    import api.routes as routes
    original_secret = routes.SESSION_SECRET
    original_serializer = routes.serializer
    original_env = os.environ.pop("QUADLET_SESSION_SECRET", None)
    try:
        yield routes
    finally:
        routes.SESSION_SECRET = original_secret
        routes.serializer = original_serializer
        if original_env is not None:
            os.environ["QUADLET_SESSION_SECRET"] = original_env
        else:
            os.environ.pop("QUADLET_SESSION_SECRET", None)


# ── ensure_session_secret tests ───────────────────────────────────────────────

async def _settings_row(db_path):
    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'session_secret'"
        ) as cursor:
            return await cursor.fetchone()


def _key_file(db_path):
    return os.path.join(os.path.dirname(db_path), "session.key")


@pytest.mark.asyncio
@pytest.mark.unit
async def test_generates_and_persists_secret(fresh_db, saved_routes_state):
    """With no env var, the generated secret goes to a 0600 session.key file
    next to the database, never to the settings table (issue #506)."""
    routes = saved_routes_state
    await routes.ensure_session_secret()

    key_file = _key_file(fresh_db)
    assert os.path.isfile(key_file)
    assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600
    with open(key_file, encoding="utf-8") as f:
        assert routes.SESSION_SECRET == f.read().strip()
    assert await _settings_row(fresh_db) is None


@pytest.mark.asyncio
@pytest.mark.unit
async def test_reuses_persisted_secret(fresh_db, saved_routes_state):
    """Calling ensure_session_secret twice reuses the secret in session.key."""
    routes = saved_routes_state
    await routes.ensure_session_secret()
    first_secret = routes.SESSION_SECRET

    await routes.ensure_session_secret()

    assert routes.SESSION_SECRET == first_secret
    assert await _settings_row(fresh_db) is None


@pytest.mark.asyncio
@pytest.mark.unit
async def test_migrates_legacy_db_secret_to_file(fresh_db, saved_routes_state):
    """A secret already in the settings table moves to session.key and the row
    is deleted, so existing cookies stay valid after the upgrade (issue #506)."""
    routes = saved_routes_state
    legacy = "legacy-session-secret"
    async with aiosqlite.connect(fresh_db) as db:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('session_secret', ?)", (legacy,)
        )
        await db.commit()

    await routes.ensure_session_secret()

    assert routes.SESSION_SECRET == legacy
    with open(_key_file(fresh_db), encoding="utf-8") as f:
        assert f.read().strip() == legacy
    assert stat.S_IMODE(os.stat(_key_file(fresh_db)).st_mode) == 0o600
    assert await _settings_row(fresh_db) is None


# ── init_db file permissions (issue #506) ─────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.unit
async def test_init_db_creates_database_file_0600(tmp_path, monkeypatch):
    """A database created by init_db is readable by its owner only."""
    import core.database as db_module
    db_path = str(tmp_path / "new.db")
    monkeypatch.setattr(db_module, "DATABASE_PATH", db_path)

    await db_module.init_db()

    for path in (db_path, db_path + "-wal", db_path + "-shm"):
        if os.path.exists(path):
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, path


@pytest.mark.asyncio
@pytest.mark.unit
async def test_init_db_tightens_existing_database_file(tmp_path, monkeypatch):
    """An existing world-readable database becomes 0600 when init_db runs."""
    import core.database as db_module
    db_path = str(tmp_path / "old.db")
    monkeypatch.setattr(db_module, "DATABASE_PATH", db_path)
    await db_module.init_db()
    os.chmod(db_path, 0o644)

    await db_module.init_db()

    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600


@pytest.mark.unit
def test_restrict_db_files_tightens_wal_and_shm(tmp_path):
    """Leftover -wal/-shm files are tightened too. They are created by hand
    because SQLite deletes them when its last connection closes."""
    from core.database import _restrict_db_files
    db_path = str(tmp_path / "old.db")
    paths = (db_path, db_path + "-wal", db_path + "-shm")
    for path in paths:
        open(path, "ab").close()
        os.chmod(path, 0o644)

    _restrict_db_files(db_path)

    for path in paths:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, path


@pytest.mark.asyncio
@pytest.mark.unit
async def test_env_var_wins_and_is_not_persisted(fresh_db, saved_routes_state, monkeypatch):
    """If QUADLET_SESSION_SECRET is set, it must be used and never written to the DB."""
    import core.database as db_module
    routes = saved_routes_state
    original_db = db_module.DATABASE_PATH
    db_module.DATABASE_PATH = fresh_db
    try:
        known_value = "known-session-secret-value"
        monkeypatch.setenv("QUADLET_SESSION_SECRET", known_value)

        await routes.ensure_session_secret()

        assert routes.SESSION_SECRET == known_value

        async with aiosqlite.connect(fresh_db) as db:
            async with db.execute(
                "SELECT value FROM settings WHERE key = 'session_secret'"
            ) as cursor:
                row = await cursor.fetchone()

        assert row is None
    finally:
        db_module.DATABASE_PATH = original_db


@pytest.mark.asyncio
@pytest.mark.unit
async def test_cookie_survives_restart(fresh_db, saved_routes_state):
    """A cookie created before a simulated restart must still be readable after
    ensure_session_secret restores the persisted secret."""
    import core.database as db_module
    routes = saved_routes_state
    original_db = db_module.DATABASE_PATH
    db_module.DATABASE_PATH = fresh_db
    try:
        os.environ.pop("QUADLET_SESSION_SECRET", None)

        await routes.ensure_session_secret()
        cookie = routes._create_session_cookie(7, 3)

        # Simulate a process restart: fresh random SESSION_SECRET/serializer,
        # as would happen at import time before ensure_session_secret runs.
        routes.SESSION_SECRET = secrets.token_hex(32)
        routes.serializer = itsdangerous.URLSafeTimedSerializer(routes.SESSION_SECRET)

        await routes.ensure_session_secret()

        data = routes._read_session_cookie(cookie)

        assert data == {"uid": 7, "sv": 3}
    finally:
        db_module.DATABASE_PATH = original_db
