"""Update a container quadlet to the latest image: pull, then restart (#518).

Only .container files get the action. The image comes from the file as read on
the server, never from the client, and a failed pull never restarts the unit.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from api.routers import units
from api import auth
from main import app
from services.image_update import container_image, pull_image, pullable
from services.ssh_manager import SSHCommandError
from services.systemd_manager import ROOTLESS_ENV_PREFIX

pytestmark = pytest.mark.unit

GLOBAL_PATH = "/etc/containers/systemd/web.container"
USER_PATH = "/home/alice/.config/containers/systemd/web.container"
IMAGE = "docker.io/library/nginx:1.27"
CONTAINER = f"[Unit]\nDescription=web\n\n[Container]\nImage={IMAGE}\n\n[Install]\nWantedBy=default.target\n"


# ── Parsing ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("content, expected", [
    (CONTAINER, IMAGE),
    ("[Container]\nImage = nginx \n", "nginx"),
    ("[Container]\nImage=old\nImage=new\n", "new"),
    ("[Unit]\nImage=not-here\n[Container]\nExec=sleep\n", None),
    ("[Container]\n# Image=commented\n", None),
    ("", None),
])
def test_container_image_reads_image_from_the_container_section(content, expected):
    assert container_image(content) == expected


@pytest.mark.parametrize("ref", [
    "nginx",
    "docker.io/library/nginx:1.27",
    "ghcr.io/org/app@sha256:" + "a" * 64,
    "localhost:5000/team/app:v1.2.3",
])
def test_registry_references_are_pullable(ref):
    assert pullable(ref)


@pytest.mark.parametrize("ref", [
    None, "", "web.image", "web.build", "-q", "nginx latest", "nginx;id", "$(id)", "a`b`", "nginx\n",
])
def test_quadlet_references_and_unsafe_values_are_not_pullable(ref):
    assert not pullable(ref)


# ── Route ────────────────────────────────────────────────────────────────────

class _Remote:
    """Answers remote commands by their shape and records each call."""

    def __init__(self, content=CONTAINER, pull_error=None):
        self.content, self.pull_error, self.calls = content, pull_error, []

    async def __call__(self, server_id, command, use_sudo=False, timeout=30.0, **_options):
        self.calls.append((command, use_sudo, timeout))
        if command.startswith("cat "):
            return self.content
        if " pull " in f" {command} ":
            if self.pull_error:
                raise self.pull_error
            return "Writing manifest to image destination\n"
        if " status " in command:
            return "● web.service - web\n   Active: active (running)\n"
        return ""

    def commands(self, word):
        return [c for c in self.calls if word in c[0].split()]


@pytest.fixture
def remote():
    fake = _Remote()
    with patch("api.routers.units.pool.execute_command", new=fake):
        yield fake


@pytest.fixture
def events():
    with patch("api.routers.units._get_session", new_callable=AsyncMock, return_value={"username": "ed"}), \
         patch("api.routers.units.record_container_event", new_callable=AsyncMock) as record:
        yield record


async def _update(path=GLOBAL_PATH, scope="global", role="editor"):
    return await units.api_update_image(request=MagicMock(), server_id=1, path=path, scope=scope, role=role)


@pytest.mark.asyncio
async def test_update_pulls_the_image_from_the_file_through_sudo(remote, events):
    response = await _update()

    assert response.status_code == 200, response.body
    command, use_sudo, timeout = remote.commands("pull")[0]
    assert command == f"podman pull -- {IMAGE}"
    assert use_sudo is True
    assert timeout >= 300, "a large image takes minutes to pull"


@pytest.mark.asyncio
async def test_update_restarts_after_the_pull_and_shows_status(remote, events):
    response = await _update()

    order = [c[0] for c in remote.calls if c in remote.commands("pull") + remote.commands("restart")]
    assert order == [f"podman pull -- {IMAGE}", "systemctl restart -- web.service"]
    assert b"active (running)" in response.body


@pytest.mark.asyncio
async def test_update_is_recorded_as_a_restart_naming_the_image(remote, events):
    await _update()

    events.assert_awaited_once()
    args, kwargs = events.call_args
    assert args[:3] == (1, "web", "restart")
    assert kwargs["triggered_by"] == "ed"
    assert IMAGE in kwargs["details"]


@pytest.mark.asyncio
async def test_user_scope_pulls_rootless_without_sudo(remote, events):
    response = await _update(path=USER_PATH, scope="user")

    assert response.status_code == 200, response.body
    command, use_sudo, _ = remote.commands("pull")[0]
    assert command == f"{ROOTLESS_ENV_PREFIX} podman pull -- {IMAGE}"
    assert use_sudo is False


@pytest.mark.asyncio
async def test_pull_refuses_an_unknown_scope_before_running_anything(remote):
    with pytest.raises(ValueError, match="Invalid scope"):
        await pull_image(1, IMAGE, "system")
    assert remote.calls == []


@pytest.mark.asyncio
async def test_failed_pull_is_reported_and_does_not_restart(remote, events):
    remote.pull_error = SSHCommandError("pull failed", exit_status=125, stderr="manifest unknown")

    response = await _update()

    assert response.status_code == 502
    assert b"manifest unknown" in response.body
    assert remote.commands("restart") == []
    events.assert_not_awaited()


@pytest.mark.asyncio
async def test_viewer_is_refused_before_anything_runs(remote, events):
    response = await _update(role="viewer")
    assert response.status_code == 403
    assert remote.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/etc/containers/systemd/web.pod", "/etc/containers/systemd/web.image"])
async def test_only_container_files_can_be_updated(remote, events, path):
    response = await _update(path=path)
    assert response.status_code == 400
    assert remote.calls == []


@pytest.mark.asyncio
async def test_path_outside_the_quadlet_dir_is_refused(remote, events):
    response = await _update(path="/etc/containers/systemd/../../shadow.container")
    assert response.status_code == 400
    assert remote.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["[Container]\nImage=web.image\n", "[Container]\nExec=sleep\n"])
async def test_file_without_a_pullable_image_is_refused_without_pulling(remote, events, content):
    remote.content = content
    response = await _update()
    assert response.status_code == 400
    assert remote.commands("pull") == []
    assert remote.commands("restart") == []


# ── Button ───────────────────────────────────────────────────────────────────

def _editor_pane(content, name="web.container", role="editor"):
    app.dependency_overrides[auth.get_current_user_role] = lambda: role
    try:
        with patch("api.routers.quadlets.pool.execute_command", new=_Remote(content)), \
             patch("core.config_loader.global_config.dev_auto_login", True), \
             TestClient(app) as client:
            response = client.get(
                "/api/file/1",
                params={"path": f"/etc/containers/systemd/{name}", "scope": "global", "name": name},
            )
    finally:
        app.dependency_overrides.pop(auth.get_current_user_role, None)
    assert response.status_code == 200
    return response.text


def _update_button(html):
    start = html.find('id="update-image-btn"')
    if start == -1:
        return None
    return html[html.rfind("<button", 0, start):html.find(">", start) + 1]


def test_editor_sees_an_enabled_update_button_with_a_confirm():
    button = _update_button(_editor_pane(CONTAINER))
    assert button is not None
    assert 'hx-post="/api/update-image/1?' in button
    assert "hx-confirm=" in button
    assert IMAGE in button
    assert "web.service" in button
    assert "disabled" not in button
    assert 'hx-target="#systemd-status"' in button


@pytest.mark.parametrize("content", ["[Container]\nImage=web.image\n", "[Container]\nExec=sleep\n"])
def test_button_is_disabled_with_a_reason_when_there_is_nothing_to_pull(content):
    button = _update_button(_editor_pane(content))
    assert button is not None
    assert "disabled" in button
    assert "title=" in button
    assert "hx-post" not in button


@pytest.mark.parametrize("name, content", [
    ("web.pod", "[Pod]\nPodName=web\n"),
    ("data.volume", "[Volume]\n"),
    ("web.image", f"[Image]\nImage={IMAGE}\n"),
])
def test_other_quadlet_types_get_no_update_button(name, content):
    assert _update_button(_editor_pane(content, name=name)) is None


def test_viewer_gets_no_update_button():
    assert _update_button(_editor_pane(CONTAINER, role="viewer")) is None
