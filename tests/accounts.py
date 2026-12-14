"""Real accounts in the per-test database, for tests that need a session.

A cookie only counts while its row exists in `users` (#501), so a mocked
connection or a made-up username can no longer stand in for one.
"""

import sqlite3
from contextlib import closing

from argon2 import PasswordHasher

from core import database

PASSWORD = "password123"
# Cheap parameters: no caller is testing hashing strength.
_HASHER = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)


def query(sql, params=()):
    with closing(sqlite3.connect(database.DATABASE_PATH)) as conn, conn:
        return conn.execute(sql, params).fetchall()


def create_user(username, role="editor", is_admin=False, must_change_password=False, password_hash=None) -> int:
    """Insert a user whose password is PASSWORD and return its id."""
    query(
        "INSERT INTO users (username, password_hash, role, is_admin, must_change_password) "
        "VALUES (?, ?, ?, ?, ?)",
        (username, password_hash or _HASHER.hash(PASSWORD), role, int(is_admin), int(must_change_password)),
    )
    return query("SELECT id FROM users WHERE username = ?", (username,))[0][0]


def submit_login(client, username, password=PASSWORD, base_url=""):
    return client.post(
        f"{base_url}/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )


def login(client, is_admin: bool) -> str:
    """Create a user, log in through the real route and return the cookie."""
    create_user("someone", is_admin=is_admin)
    return submit_login(client, "someone").cookies["qm_session"]
