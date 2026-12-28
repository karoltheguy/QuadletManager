"""A missing podman host must fail CI, not skip its way to a green job (#572).

Locally the podman suite skips when no host is running. In CI that same skip
would report success for a job that tested nothing, which is how the old
`integration` job stayed green while its only test never ran. The CI leg sets
QM_REQUIRE_PODMAN_HOST to turn those skips into failures.
"""

import socket
from pathlib import Path

import pytest
import yaml

from tests.e2e import podman_ui
from tests.podman import conftest as podman_conftest

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "tests.yml"
REQUIRE = "QM_REQUIRE_PODMAN_HOST"


@pytest.fixture
def no_podman_host(monkeypatch):
    """Point the suite at a port nothing listens on, and at an unseeded app."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("QM_PODMAN_HOST", f"127.0.0.1:{port}")
    monkeypatch.delenv("PYTEST_XDIST_WORKER_COUNT", raising=False)
    monkeypatch.setattr(podman_ui, "podman_host_is_seeded", lambda base_url: False)


def _reach_host():
    podman_conftest.find_podman_target()


def _read_missing_key():
    podman_conftest.read_podman_key("/nonexistent/key")


def _check_seeded():
    podman_ui.skip_unless_seeded("http://localhost:1")


def _outcome(gate):
    """Name the outcome: a skip that escapes would skip the test checking for it."""
    try:
        gate()
    except pytest.skip.Exception:
        return "skipped"
    except pytest.fail.Exception:
        return "failed"
    return "passed"


GATES = [_reach_host, _read_missing_key, _check_seeded]


@pytest.mark.unit
@pytest.mark.parametrize("gate", GATES)
def test_missing_host_fails_when_required(gate, no_podman_host, monkeypatch):
    monkeypatch.setenv(REQUIRE, "1")
    assert _outcome(gate) == "failed"


@pytest.mark.unit
@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("value", [None, ""])
def test_missing_host_skips_when_not_required(gate, value, no_podman_host, monkeypatch):
    if value is None:
        monkeypatch.delenv(REQUIRE, raising=False)
    else:
        monkeypatch.setenv(REQUIRE, value)
    assert _outcome(gate) == "skipped"


@pytest.mark.unit
def test_ci_requires_the_host_for_the_podman_suite():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    checked = 0
    for job in workflow["jobs"].values():
        suites = job.get("strategy", {}).get("matrix", {}).get("include", [])
        if not any(entry.get("suite") == "podman" for entry in suites):
            continue
        run = next(s for s in job["steps"] if "pytest tests/" in s.get("run", ""))
        assert run["env"][REQUIRE] == "${{ matrix.suite == 'podman' && '1' || '' }}"
        checked += 1
    assert checked, "no job runs the podman suite"
