"""Contract tests for #532: copy a container or pod quadlet to another server."""

import subprocess
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from main import app
from services import quadlet_transfer as transfer
from services.ssh_manager import SSHCommandError
from tests.accounts import create_user, query, submit_login

GLOBAL_DIR = "/etc/containers/systemd"
HOME_A, HOME_B = "/home/alice", "/home/bob"
USER_DIR = ".config/containers/systemd"
CONTENT = "[Container]\nImage=docker.io/library/nginx\n"


class FakeFleet:
    """Two hosts that answer the commands a transfer sends."""

    def __init__(self, ids):
        self.source, self.dest = ids
        self.homes = {self.source: HOME_A, self.dest: HOME_B}
        self.files = {self.source: {}, self.dest: {}}
        self.commands = []
        self.fail = {}
        self.load_state = "loaded"

    async def execute(self, server_id, command, use_sudo=False, timeout=30.0, *, stdin=None, ok_exit_statuses=frozenset()):
        self.commands.append((server_id, command, use_sudo))
        for part, error in self.fail.items():
            if part in command:
                raise error
        if "$HOME" in command:
            return self.homes[server_id]
        if " show " in command:
            return f"Id={command.split()[-1]}\nLoadState={self.load_state}\nActiveState=inactive\nSubState=dead\n"
        answer = {"cat": self._read, "find": self._read, "stat": self._stat}.get(command.split()[0], self._write)
        return answer(self.files[server_id], command, stdin)

    @staticmethod
    def _read(files, command, _stdin):
        return files[command[4:]] if command.startswith("cat ") else "\n".join(files)

    @staticmethod
    def _stat(files, command, _stdin):
        if command.startswith("stat -c %Y"):
            return "1"
        return "\n".join(f"{p} 1" for p in command.split()[3:] if p.endswith("/.") or p in files)

    @staticmethod
    def _write(files, command, stdin):
        if command.startswith("tee "):
            files[command.split()[1]] = stdin
        elif command.startswith("sh -c "):
            files[command.split()[-2]] = stdin
        elif command.startswith("rm -f "):
            files.pop(command[6:], None)
        return ""

    def ran(self, part, server_id=None):
        return any(part in c for s, c, _ in self.commands if server_id in (None, s))


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", False), TestClient(app) as test_client:
        create_user("test-editor")
        create_user("test-viewer", role="viewer")
        submit_login(test_client, "test-editor")
        yield test_client


def _add_server(name, scope_filter="both"):
    query("INSERT INTO servers (name, ip_address, ssh_user, scope_filter) VALUES (?, 'h', 'u', ?)", (name, scope_filter))
    return query("SELECT id FROM servers WHERE name = ?", (name,))[0][0]


@pytest.fixture
def fleet(client, monkeypatch):
    fake = FakeFleet((_add_server("Alpha"), _add_server("Beta")))
    monkeypatch.setattr(transfer.pool, "execute_command", AsyncMock(side_effect=fake.execute))
    return fake


def _path(scope, home=HOME_A, name="web.container"):
    return f"{GLOBAL_DIR}/{name}" if scope == "global" else f"{home}/{USER_DIR}/{name}"


def _post(client, fleet, scope="global", path=None, **over):
    data = {"source_server_id": fleet.source, "dest_server_id": fleet.dest, "scope": scope,
            "path": path or _path(scope), **over}
    return client.post("/api/transfer", data=data)


@pytest.mark.unit
@pytest.mark.parametrize("scope", ["global", "user"])
def test_transfer_copies_the_file_and_leaves_it_stopped(client, fleet, scope):
    fleet.files[fleet.source][_path(scope)] = CONTENT
    response = _post(client, fleet, scope)
    assert response.status_code == 200
    assert fleet.files[fleet.dest][_path(scope, HOME_B)] == CONTENT
    assert fleet.ran("daemon-reload", fleet.dest)
    assert not fleet.ran("systemctl start") and not fleet.ran("restart")
    assert response.headers["HX-Trigger"] == "reload-servers"
    assert fleet.files[fleet.source][_path(scope)] == CONTENT


@pytest.mark.unit
@pytest.mark.parametrize("scope", ["global", "user"])
def test_an_existing_file_is_not_overwritten(client, fleet, scope):
    fleet.files[fleet.source][_path(scope)] = CONTENT
    fleet.files[fleet.dest][_path(scope, HOME_B)] = "theirs"
    response = _post(client, fleet, scope)
    assert "already exists" in response.text
    assert fleet.files[fleet.dest][_path(scope, HOME_B)] == "theirs"
    assert not fleet.ran("daemon-reload")


@pytest.mark.unit
def test_a_refused_check_is_not_read_as_absent(client, fleet, monkeypatch):
    """sudo refusing `stat` exits 1 with no output, just like a missing file."""
    fleet.files[fleet.source][_path("global")] = CONTENT
    original = fleet.execute

    async def denied(server_id, command, *args, **kwargs):
        return "" if command.startswith("stat -c '%n %Y'") else await original(server_id, command, *args, **kwargs)

    monkeypatch.setattr(transfer.pool, "execute_command", AsyncMock(side_effect=denied))
    response = _post(client, fleet)
    assert "could not check" in response.text.lower()
    assert not fleet.files[fleet.dest]


@pytest.mark.unit
def test_a_failed_global_write_is_cleaned_up(client, fleet):
    fleet.files[fleet.source][_path("global")] = CONTENT
    fleet.fail["tee "] = SSHCommandError("disk full")
    response = _post(client, fleet)
    assert "nothing was left" in response.text.lower()
    assert fleet.ran(f"rm -f {_path('global')}", fleet.dest)


@pytest.mark.unit
def test_a_failed_reload_still_says_copied(client, fleet):
    fleet.files[fleet.source][_path("user")] = CONTENT
    fleet.fail["daemon-reload"] = SSHCommandError("Failed to connect to bus")
    response = _post(client, fleet, "user")
    assert "Copied" in response.text and "reload" in response.text
    assert response.headers["HX-Trigger"] == "reload-servers"


@pytest.mark.unit
def test_a_unit_that_does_not_load_is_reported(client, fleet):
    fleet.files[fleet.source][_path("global")] = CONTENT
    fleet.load_state = "not-found"
    assert "did not load" in _post(client, fleet).text


@pytest.mark.unit
def test_a_template_unit_is_not_reported_as_failed(client, fleet):
    path = _path("global", name="web@.container")
    fleet.files[fleet.source][path] = CONTENT
    response = _post(client, fleet, path=path)
    assert "did not load" not in response.text and "template" in response.text
    assert not fleet.ran(" show ")


@pytest.mark.unit
@pytest.mark.parametrize("over", [
    {"scope": "system"},
    {"path": f"{GLOBAL_DIR}/../../shadow.container"},
    {"path": f"{GLOBAL_DIR}/data.volume"},
    {"path": f"{GLOBAL_DIR}/we b.container"},
    {"scope": "user", "path": f"/home/mallory/{USER_DIR}/web.container"},
    {"dest_server_id": 9999},
])
def test_bad_requests_write_nothing(client, fleet, over):
    assert _post(client, fleet, **over).status_code == 400
    assert not fleet.files[fleet.dest]


@pytest.mark.unit
def test_source_and_destination_must_differ(client, fleet):
    assert _post(client, fleet, dest_server_id=fleet.source).status_code == 400


@pytest.mark.unit
def test_the_destination_must_manage_the_scope(client, fleet):
    user_only = _add_server("Gamma", "user")
    fleet.files[user_only] = {}
    assert _post(client, fleet, dest_server_id=user_only).status_code == 400
    page = client.get("/api/modal/transfer", params={"server_id": fleet.source, "path": _path("global"), "scope": "global"})
    assert "Beta" in page.text and "Gamma" not in page.text


@pytest.mark.unit
def test_no_destination_shows_an_empty_state(client, fleet):
    query("UPDATE servers SET scope_filter = 'user'")
    page = client.get("/api/modal/transfer", params={"server_id": fleet.source, "path": _path("global"), "scope": "global"})
    assert "No other server" in page.text and "<select" not in page.text


@pytest.mark.unit
def test_viewers_cannot_transfer(client, fleet):
    submit_login(client, "test-viewer")
    params = {"server_id": fleet.source, "path": _path("global"), "scope": "global"}
    assert _post(client, fleet).status_code == 403
    assert client.get("/api/modal/transfer", params=params).status_code == 403
    assert client.get("/api/transfer/plan", params={
        "source_server_id": fleet.source, "dest_server_id": fleet.dest, "path": _path("global"), "scope": "global",
    }).status_code == 403


@pytest.mark.unit
def test_the_plan_warns_without_writing(client, fleet):
    fleet.files[fleet.source][_path("global")] = (
        "[Container]\nVolume=db.volume:/a\nVolume=cache:/b\nVolume=/srv/www:/c\nNetwork=front.network\n")
    fleet.files[fleet.dest][f"{GLOBAL_DIR}/front.network"] = "[Network]\n"
    page = client.get("/api/transfer/plan", params={
        "source_server_id": fleet.source, "dest_server_id": fleet.dest, "path": _path("global"), "scope": "global"}).text
    assert "db.volume" in page and "cache" in page and "/srv/www" in page
    assert "front.network" not in page
    assert not any(c.startswith(("tee", "mkdir", "sh -c")) for _, c, _ in fleet.commands)


@pytest.mark.unit
def test_the_plan_says_when_it_could_not_check_the_name(client, fleet):
    fleet.files[fleet.source][_path("global")] = CONTENT
    params = {"source_server_id": fleet.source, "dest_server_id": fleet.dest, "path": _path("global"), "scope": "global"}
    message = "Could not check whether web.container already exists on Beta"
    assert message not in client.get("/api/transfer/plan", params=params).text
    with patch.object(transfer, "_destination_exists", AsyncMock(return_value=None)):
        assert message in client.get("/api/transfer/plan", params=params).text


@pytest.mark.unit
def test_references_keep_repeated_keys_and_honour_resets():
    refs = transfer.parse_references(
        "[Container]\nVolume=old:/x\nVolume=\nVolume=a.volume:/a\nVolume=b:/b:Z\nVolume=/anon\nVolume=%h/c:/c\n"
        "# Volume=no:/no\nMount=type=volume,source=m.volume,destination=/m\nMount=type=bind,src=/etc/x,dst=/x\n"
        "Pod=app.pod\nImage=app.build\nNetwork=host\nNetwork=n.network:ip=10.0.0.2\n"
        "[Service]\nVolume=wrong:/w\n")
    assert refs.quadlets == ["a.volume", "m.volume", "n.network", "app.pod", "app.build"]
    assert refs.volumes == ["b"]
    assert refs.host_paths == ["%h/c", "/etc/x"]


@pytest.fixture
def quadlet_dir(tmp_path):
    # tmp_path itself holds the suite's database.
    path = tmp_path / "systemd"
    path.mkdir()
    return path


def _publish(directory, content, size=None):
    dest = directory / "web.container"
    return dest, subprocess.run(
        ["sh", "-c", transfer.PUBLISH_SCRIPT, "sh", str(directory), str(dest), str(size or len(content))],
        input=content.encode(), capture_output=True, check=False)


@pytest.mark.unit
def test_the_publish_script_writes_the_file(quadlet_dir):
    dest, done = _publish(quadlet_dir, CONTENT)
    assert done.returncode == 0, done.stderr
    assert dest.read_text() == CONTENT
    assert list(quadlet_dir.iterdir()) == [dest]


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["file", "dangling link", "directory"])
def test_the_publish_script_never_replaces_anything(quadlet_dir, kind):
    dest = quadlet_dir / "web.container"
    if kind == "file":
        dest.write_text("theirs")
    elif kind == "directory":
        dest.mkdir()
    else:
        dest.symlink_to(quadlet_dir / "gone")
    _, done = _publish(quadlet_dir, CONTENT)
    assert done.returncode == transfer.EXISTS_STATUS
    assert list(quadlet_dir.iterdir()) == [dest]


@pytest.mark.unit
def test_the_publish_script_rejects_a_cut_off_upload(quadlet_dir):
    _, done = _publish(quadlet_dir, CONTENT, size=len(CONTENT) + 5)
    assert done.returncode not in (0, transfer.EXISTS_STATUS)
    assert not list(quadlet_dir.iterdir())
