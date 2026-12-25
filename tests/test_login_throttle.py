"""Failed logins are throttled per client and slowed per account (#597).

POST /login had no rate limit, so passwords could be guessed without bound
(CWE-307). A client that fails too often within the window gets 429. An
account that fails often is slowed down, never locked, so nobody can lock
the admin out. Unknown usernames are treated exactly like known ones.
"""
import asyncio
import logging
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from fastapi.testclient import TestClient

from api.routers import auth_pages
from api import routes
from core.config_loader import AppConfig
from core.login_throttle import LoginThrottle, account_key, account_threshold
from main import app
from tests.accounts import create_user, submit_login
from tests.api_source import iter_api_routes

MAX, WINDOW = 4, 60


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def throttle(clock):
    return LoginThrottle(clock=clock, max_keys=50)


def _fail(throttle, client="1.1.1.1", user="admin", times=1):
    decisions = [throttle.begin(client, user, MAX, WINDOW) for _ in range(times)]
    return decisions[-1]


# --- LoginThrottle ----------------------------------------------------------

@pytest.mark.unit
def test_client_is_refused_once_it_reaches_the_limit(throttle):
    assert _fail(throttle, times=MAX).retry_after == 0
    assert throttle.begin("1.1.1.1", "admin", MAX, WINDOW).retry_after > 0


@pytest.mark.unit
def test_retry_after_is_a_whole_second_or_more(throttle, clock):
    _fail(throttle, times=MAX)
    clock.now += WINDOW - 0.2
    retry_after = throttle.begin("1.1.1.1", "admin", MAX, WINDOW).retry_after
    assert retry_after == 1
    assert isinstance(retry_after, int)


@pytest.mark.unit
def test_a_refused_attempt_does_not_extend_the_block(throttle, clock):
    _fail(throttle, times=MAX)
    for _ in range(5):
        clock.now += 10
        throttle.begin("1.1.1.1", "admin", MAX, WINDOW)
    clock.now = 1000.0 + WINDOW + 0.1
    assert throttle.begin("1.1.1.1", "admin", MAX, WINDOW).retry_after == 0


@pytest.mark.unit
def test_failures_expire_after_the_window(throttle, clock):
    _fail(throttle, times=MAX)
    clock.now += WINDOW + 1
    assert throttle.begin("1.1.1.1", "admin", MAX, WINDOW).retry_after == 0


@pytest.mark.unit
def test_other_clients_are_not_refused(throttle):
    _fail(throttle, times=MAX)
    assert throttle.begin("2.2.2.2", "bob", MAX, WINDOW).retry_after == 0


@pytest.mark.unit
def test_account_delay_starts_after_the_threshold_and_grows_to_a_cap(throttle):
    threshold = account_threshold(MAX)
    delays = [
        throttle.begin(f"10.0.0.{i}", "admin", MAX, WINDOW).delay for i in range(threshold + 6)
    ]
    assert delays[:threshold] == [0] * threshold
    assert delays[threshold:threshold + 4] == [1, 2, 4, 8]
    assert delays[-1] == 10


@pytest.mark.unit
def test_single_failure_limit_never_delays_the_first_try(throttle):
    assert throttle.begin("1.1.1.1", "admin", 1, WINDOW).delay == 0


@pytest.mark.unit
def test_success_clears_only_its_own_account(throttle):
    _fail(throttle, user="admin", times=MAX - 1)
    throttle.begin("1.1.1.1", "viewer", MAX, WINDOW)
    throttle.succeed("1.1.1.1", "viewer")
    # The viewer login does not wipe the failures against admin: one more
    # admin attempt fits under the limit, the next is refused.
    assert throttle.begin("1.1.1.1", "admin", MAX, WINDOW).retry_after == 0
    assert throttle.begin("1.1.1.1", "admin", MAX, WINDOW).retry_after > 0


@pytest.mark.unit
def test_success_resets_the_account_and_its_client_entries(throttle):
    _fail(throttle, times=MAX - 1)
    throttle.succeed("1.1.1.1", "admin")
    assert throttle.begin("1.1.1.1", "admin", MAX, WINDOW).delay == 0
    assert _fail(throttle, times=MAX - 1).retry_after == 0


@pytest.mark.unit
def test_account_keys_are_fixed_size_digests():
    key = account_key("a" * 1_000_000)
    assert len(key) == 32
    assert key != account_key("b")
    assert "a" * 10 not in key


@pytest.mark.unit
def test_a_flood_of_new_clients_never_unblocks_a_blocked_one(throttle):
    _fail(throttle, client="9.9.9.9", times=MAX)
    for i in range(200):
        throttle.begin(f"10.1.{i // 250}.{i % 250}", f"u{i}", MAX, WINDOW)
    assert throttle.begin("9.9.9.9", "admin", MAX, WINDOW).retry_after > 0


@pytest.mark.unit
def test_a_flood_of_usernames_never_drops_a_delayed_account(throttle):
    threshold = account_threshold(MAX)
    for i in range(threshold + 2):
        throttle.begin(f"10.0.0.{i}", "admin", MAX, WINDOW)
    for i in range(200):
        throttle.begin(f"10.2.0.{i % 250}", f"bogus{i}", MAX, WINDOW)
    assert throttle.begin("10.3.0.1", "admin", MAX, WINDOW).delay > 0


@pytest.mark.unit
def test_memory_stays_bounded(throttle):
    for i in range(500):
        throttle.begin(f"10.4.{i // 250}.{i % 250}", f"user{i}", MAX, WINDOW)
    assert throttle.tracked_keys() <= 2 * 50


# --- config -----------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize("raw", [True, 1.5, "ten", -1, None, "", "\u00b2"])
def test_bad_config_values_keep_the_default(raw, caplog):
    config = AppConfig.__new__(AppConfig)
    config.login_max_failures, config.login_failure_window = 10, 900
    with caplog.at_level(logging.WARNING):
        config._apply_config_data({"login_max_failures": raw, "poll_frequency": 3})
    assert config.login_max_failures == 10
    assert config.poll_frequency == 3, "a bad value must not abort the rest of the file"


@pytest.mark.unit
def test_config_values_and_env(monkeypatch):
    monkeypatch.setenv("QUADLET_LOGIN_MAX_FAILURES", "5")
    monkeypatch.setenv("QUADLET_LOGIN_FAILURE_WINDOW", "")
    monkeypatch.setenv("QUADLET_CONFIG_PATH", "/nonexistent/config.yaml")
    config = AppConfig()
    assert (config.login_max_failures, config.login_failure_window) == (5, 900)
    config._apply_config_data({"login_failure_window": 120})
    assert config.login_failure_window == 120


# --- POST /login ------------------------------------------------------------

@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", False), \
            patch("core.config_loader.global_config.login_max_failures", MAX), \
            patch("core.config_loader.global_config.login_failure_window", WINDOW), \
            patch("api.routers.auth_pages.asyncio.sleep", new_callable=AsyncMock) as sleep, \
            TestClient(app) as test_client:
        test_client.sleep = sleep
        yield test_client


@pytest.mark.unit
@pytest.mark.parametrize("username", ["alice", "nobody"])
def test_route_refuses_after_the_limit(client, username):
    create_user("alice")
    for _ in range(MAX):
        assert submit_login(client, username, password="wrong").status_code == 401
    refused = submit_login(client, username, password="wrong")
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) >= 1
    assert "Too many failed login attempts" in refused.text
    assert "qm_session" not in refused.cookies


@pytest.mark.unit
def test_route_refuses_even_the_right_password_once_blocked(client):
    create_user("alice")
    for _ in range(MAX):
        submit_login(client, "alice", password="wrong")
    assert submit_login(client, "alice").status_code == 429


@pytest.mark.unit
def test_route_success_resets_the_count(client):
    create_user("alice")
    for _ in range(MAX - 1):
        submit_login(client, "alice", password="wrong")
    assert submit_login(client, "alice").status_code == 303
    for _ in range(MAX):
        assert submit_login(client, "alice", password="wrong").status_code == 401


@pytest.mark.unit
def test_route_viewer_login_does_not_reset_admin_failures(client):
    create_user("boss", is_admin=True)
    create_user("watcher", role="viewer")
    for _ in range(MAX - 1):
        submit_login(client, "boss", password="wrong")
    assert submit_login(client, "watcher").status_code == 303
    assert submit_login(client, "boss", password="wrong").status_code == 401
    assert submit_login(client, "boss", password="wrong").status_code == 429


@pytest.mark.unit
@pytest.mark.parametrize("username", ["alice", "nobody"])
def test_route_delays_a_repeatedly_failed_account(client, username):
    create_user("alice")
    threshold = account_threshold(MAX)
    for i in range(threshold + 1):
        with patch("api.routers.auth_pages._login_client", return_value=f"10.0.0.{i}"):
            submit_login(client, username, password="wrong")
    assert [call.args[0] for call in client.sleep.await_args_list] == [1]


@pytest.mark.unit
def test_route_zero_disables_throttling(client):
    with patch("core.config_loader.global_config.login_max_failures", 0):
        for _ in range(MAX + 3):
            assert submit_login(client, "nobody", password="wrong").status_code == 401
    assert client.sleep.await_count == 0


@pytest.mark.unit
def test_login_documents_429():
    login = next(r for r in iter_api_routes(routes.router) if r.path == "/login" and "POST" in r.methods)
    assert 429 in login.responses


@pytest.mark.unit
def test_client_key_without_a_peer():
    class _Request:
        client = None

    assert auth_pages._login_client(_Request()) == "unknown"


@pytest.mark.unit
def test_a_concurrent_burst_cannot_exceed_the_limit():
    async def _burst():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as http:
            responses = await asyncio.gather(*(
                http.post("/login", data={"username": "nobody", "password": "wrong"})
                for _ in range(MAX * 3)
            ))
        return sorted(r.status_code for r in responses)

    with patch("core.config_loader.global_config.dev_auto_login", False), \
            patch("core.config_loader.global_config.login_max_failures", MAX), \
            patch("core.config_loader.global_config.login_failure_window", WINDOW), \
            patch("api.routers.auth_pages.asyncio.sleep", new_callable=AsyncMock):
        statuses = asyncio.run(_burst())

    assert statuses.count(401) == MAX
    assert statuses.count(429) == MAX * 2


@pytest.mark.unit
def test_expired_attempts_do_not_protect_a_client_from_eviction(clock):
    # The table holds one client. Its block has expired except for one recent
    # attempt, so it no longer counts as blocked and must make room.
    throttle = LoginThrottle(clock=clock, max_keys=1)
    _fail(throttle, client="old", times=MAX - 1)
    clock.now += WINDOW / 2
    _fail(throttle, client="old", times=1)
    assert throttle.begin("old", "admin", MAX, WINDOW).retry_after > 0
    clock.now += WINDOW / 2 + 1
    _fail(throttle, client="new", user="x", times=MAX)
    assert throttle.begin("new", "x", MAX, WINDOW).retry_after > 0
