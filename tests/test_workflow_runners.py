"""Workflow jobs must run on GitHub-hosted runners (see #504).

This repository is public and its workflows run on pull requests, so a job on
any other runner lets a fork's code run on that machine.
"""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
GITHUB_HOSTED = {"ubuntu-latest"}


def _runners():
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, job in workflow["jobs"].items():
            # A job that calls a reusable workflow has no runner of its own.
            if "uses" not in job:
                yield f"{path.name}:{name}", job["runs-on"]


@pytest.mark.unit
def test_every_job_runs_on_a_github_hosted_runner():
    runners = dict(_runners())
    assert runners, "expected jobs in .github/workflows"
    other = {
        job: runner
        for job, runner in runners.items()
        if not isinstance(runner, str) or runner not in GITHUB_HOSTED
    }
    assert other == {}
