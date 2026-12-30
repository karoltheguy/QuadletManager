"""Server-level `podman auto-update` per scope, with a dry-run preview (#519).

podman restarts (and rolls back) the units it updates itself, so the app never
restarts anything here. Command building and parsing live in
services/auto_update.py so the streaming follow-up (#590) can reuse them.
"""
import json
from unittest.mock import patch

import asyncssh
import pytest
from fastapi.testclient import TestClient

from api import auth
from main import app
from services import auto_update
from services.ssh_manager import SSHCommandError, pool
from services.systemd_manager import ROOTLESS_ENV_PREFIX
from tests.accounts import query

pytestmark = pytest.mark.unit


def _row(unit, updated, image="quay.io/quay/busybox:latest"):
    stem = unit.removesuffix(".service")
    return {
        "Unit": unit, "Container": f"52a3479e24a5 (systemd-{stem})", "ContainerName": f"systemd-{stem}",
        "ContainerID": "52a3479e24a5" + "0" * 52, "Image": image, "Policy": "registry", "Updated": updated,
    }


def _json(*rows):
    return json.dumps(list(rows), indent=4)


# ── Service ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("scope, dry_run, expected", [
    ("global", True, ("podman auto-update --dry-run --format json", True)),
    ("global", False, ("podman auto-update --format json", True)),
    ("user", True, (f"{ROOTLESS_ENV_PREFIX} podman auto-update --dry-run --format json", False)),
    ("user", False, (f"{ROOTLESS_ENV_PREFIX} podman auto-update --format json", False)),
])
def test_build_command_per_scope(scope, dry_run, expected):
    assert auto_update.build_command(scope, dry_run=dry_run) == expected


def test_build_command_refuses_an_unknown_scope():
    with pytest.raises(ValueError):
        auto_update.build_command("system", dry_run=True)


@pytest.mark.parametrize("stdout", ["", "  \n"])
def test_no_opted_in_units_prints_nothing_and_parses_to_no_rows(stdout):
    assert auto_update.parse_results(stdout) == []


def test_parse_results_keeps_the_fields_the_table_shows():
    rows = auto_update.parse_results(_json(_row("web.service", "pending")))
    assert rows == [{
        "unit": "web.service", "container": "systemd-web", "image": "quay.io/quay/busybox:latest",
        "policy": "registry", "updated": "pending",
    }]


def test_parse_results_refuses_output_that_is_not_the_json_list():
    with pytest.raises(ValueError):
        auto_update.parse_results("UNIT  CONTAINER  IMAGE")


@pytest.mark.asyncio
async def test_failed_command_keeps_its_stdout_on_the_error():
    """podman exits non-zero when a unit fails but still prints every unit's result."""
    failure = asyncssh.ProcessError(None, "podman auto-update", None, 125, None, 125, _json(_row("a.service", "failed")), "boom")
    with patch.object(pool, "get_connection", return_value=object()), \
         patch.object(pool, "_run", side_effect=failure):
        with pytest.raises(SSHCommandError) as caught:
            await pool.execute_command(1, "podman auto-update --format json")
    assert caught.value.stdout == _json(_row("a.service", "failed"))
    assert caught.value.stderr == "boom"


# ── Routes ───────────────────────────────────────────────────────────────────

class _Remote:
    def __init__(self, stdout="", error=None):
        self.stdout, self.error, self.calls = stdout, error, []

    async def __call__(self, server_id, command, use_sudo=False, timeout=30.0):
        self.calls.append((command, use_sudo, timeout))
        if self.error:
            raise self.error
        return self.stdout


@pytest.fixture
def remote():
    fake = _Remote()
    with patch("api.routers.units.pool.execute_command", new=fake):
        yield fake


def _client(role="editor"):
    app.dependency_overrides[auth.get_current_user_role] = lambda: role
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(auth.get_current_user_role, None)


def _preview(scope="global", role="editor"):
    with _client(role) as client:
        return client.get("/api/auto-update/1/preview", params={"scope": scope})


def _run(scope="global", role="editor"):
    with _client(role) as client:
        return client.post("/api/auto-update/1", params={"scope": scope})


def test_preview_runs_the_dry_run_and_lists_pending_units(remote):
    remote.stdout = _json(_row("web.service", "pending"), _row("db.service", "false"))

    response = _preview()

    assert response.status_code == 200
    command, use_sudo, timeout = remote.calls[0]
    assert (command, use_sudo) == ("podman auto-update --dry-run --format json", True)
    assert timeout >= 300
    assert "web.service" in response.text
    assert "AutoUpdate=" in response.text, "the dialog must say only opted-in units take part"
    assert 'hx-post="/api/auto-update/1?scope=global"' in response.text


def test_preview_with_nothing_pending_offers_no_confirm(remote):
    remote.stdout = _json(_row("db.service", "false"))
    response = _preview()
    assert response.status_code == 200
    assert "up to date" in response.text.lower()
    assert "hx-post" not in response.text


def test_preview_with_no_opted_in_units_says_so(remote):
    response = _preview()
    assert response.status_code == 200
    assert "AutoUpdate=" in response.text
    assert "hx-post" not in response.text


def test_dry_run_failure_shows_the_error_and_offers_no_confirm(remote):
    remote.error = SSHCommandError("failed", exit_status=125, stderr="registry unreachable")
    response = _preview()
    assert response.status_code == 502
    assert "registry unreachable" in response.text
    assert "hx-post" not in response.text


def test_user_scope_preview_is_rootless(remote):
    _preview(scope="user")
    command, use_sudo, _ = remote.calls[0]
    assert command == f"{ROOTLESS_ENV_PREFIX} podman auto-update --dry-run --format json"
    assert use_sudo is False


def test_run_updates_without_restarting_anything_itself(remote):
    remote.stdout = _json(_row("web.service", "true"))

    response = _run()

    assert response.status_code == 200
    assert [c[0] for c in remote.calls] == ["podman auto-update --format json"]
    assert remote.calls[0][2] >= 300
    assert "web.service" in response.text and "true" in response.text


def test_run_result_offers_no_second_run(remote):
    remote.stdout = _json(_row("web.service", "true"))
    assert "hx-post" not in _run().text


@pytest.mark.parametrize("call", [_preview, _run])
def test_answers_only_fill_the_window_that_asked(remote, call):
    """An out-of-band swap could land in a window opened later for another scope (#630)."""
    remote.stdout = _json(_row("web.service", "pending"))
    html = call().text
    assert "hx-swap-oob" not in html
    assert "modal-overlay" not in html


@pytest.mark.parametrize("call", [_preview, _run])
def test_podman_errors_are_sent_as_plain_text(remote, call):
    """The window shows the text as is, so escaping it would garble the quotes (#630)."""
    remote.error = SSHCommandError("failed", exit_status=125, stderr='pinging "quay.io": <timeout>')
    response = call()
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == 'pinging "quay.io": <timeout>'


def test_run_shows_per_unit_results_when_podman_exits_non_zero(remote):
    rows = _json(_row("web.service", "true"), _row("db.service", "rolled back"))
    remote.error = SSHCommandError("failed", exit_status=125, stderr="db failed to start")
    remote.error.stdout = rows

    response = _run()

    assert response.status_code == 200
    assert "web.service" in response.text
    assert "rolled back" in response.text
    assert "db failed to start" in response.text


def test_run_failure_without_results_reports_the_error(remote):
    remote.error = SSHCommandError("failed", exit_status=1, stderr="sudo: a password is required")
    response = _run()
    assert response.status_code == 502
    assert "a password is required" in response.text


@pytest.mark.parametrize("call", [_preview, _run])
def test_viewer_is_refused_before_anything_runs(remote, call):
    assert call(role="viewer").status_code == 403
    assert remote.calls == []


@pytest.mark.parametrize("call", [_preview, _run])
def test_unknown_scope_is_refused(remote, call):
    assert call(scope="system").status_code == 400
    assert remote.calls == []


# ── Sidebar icon ─────────────────────────────────────────────────────────────

def _tree(role):
    query("INSERT INTO servers (id, name, ip_address, ssh_user) VALUES (1, 's1', '10.0.0.1', 'root')")
    query("INSERT INTO quadlets (server_id, file_path, scope) VALUES (1, '/etc/containers/systemd/web.container', 'global')")
    query("INSERT INTO quadlets (server_id, file_path, scope) VALUES (1, '/home/a/.config/containers/systemd/db.container', 'user')")
    with _client(role) as client:
        return client.get("/api/quadlets/1").text


def test_editor_gets_an_auto_update_icon_on_each_scope_header():
    html = _tree("editor")
    for scope in ("global", "user"):
        assert f'data-action="open-auto-update" data-server-id="1" data-scope="{scope}"' in html
    assert html.count('class="scope-auto-update-btn"') == 2


def test_viewer_gets_no_auto_update_icon():
    assert "auto-update" not in _tree("viewer")
