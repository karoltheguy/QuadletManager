"""`browser-e2e.sh test` and `podman-e2e.sh test` run only the tests they are given (#642).

Each script runs for real, with a stand-in `python` that points pytest at a tiny
test tree and lists the selected tests. No browser or Podman host is needed.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

TEST_FILE = """
import pytest

@pytest.mark.{marker}
def test_one(): pass

@pytest.mark.{marker}
def test_two(): pass

def test_from_another_suite(): pass
"""

FIRST_FILE = {"tests/test_first.py::test_one", "tests/test_first.py::test_two"}
SECOND_FILE = {"tests/test_second.py::test_one", "tests/test_second.py::test_two"}


@pytest.fixture(params=[("browser-e2e.sh", "e2e"), ("podman-e2e.sh", "podman")], ids=["browser", "podman"])
def selected(request, tmp_path):
    """Return a function giving the tests that `<script> test <args>` would run."""
    script, marker = request.param
    (tmp_path / "pytest.ini").write_text(f"[pytest]\nmarkers =\n    {marker}: the suite the script runs\n")
    (tmp_path / "tests").mkdir()
    for name in ("test_first.py", "test_second.py"):
        (tmp_path / "tests" / name).write_text(TEST_FILE.format(marker=marker))

    stand_in = tmp_path / "bin" / "python"
    stand_in.parent.mkdir()
    stand_in.write_text(f'#!/bin/sh\ncd "{tmp_path}"\nexec "{sys.executable}" "$@" --collect-only -q\n')
    stand_in.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}",
        "QM_PYTHON": str(stand_in),
        # Already set, so the scripts don't start an app of their own.
        "QM_APP_URL": "http://localhost:1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }

    def run(*args):
        command = ["bash", str(REPO_ROOT / "scripts" / script), "test", *args]
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        return {line for line in result.stdout.splitlines() if "::" in line}

    return run


@pytest.mark.unit
def test_a_named_file_runs_alone(selected):
    assert selected("tests/test_first.py") == FIRST_FILE


@pytest.mark.unit
def test_a_named_test_runs_alone(selected):
    assert selected("tests/test_first.py::test_two") == {"tests/test_first.py::test_two"}


@pytest.mark.unit
def test_without_a_path_the_whole_suite_runs(selected):
    assert selected() == FIRST_FILE | SECOND_FILE


@pytest.mark.unit
def test_options_alone_still_cover_the_whole_suite(selected):
    assert selected("-k", "test_two") == {"tests/test_first.py::test_two", "tests/test_second.py::test_two"}
