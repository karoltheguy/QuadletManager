"""PR test runs must not hold a write-scoped token (see #505).

`test-github` runs freshly bumped dependencies on Dependabot PRs. Only the
badge update needs `contents: write`, so it lives in its own job that runs no
repository code, and the test job's checkout keeps no token in git config.
"""

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "tests.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
BADGE_JOB = "update-badges"


def _steps(job):
    return JOBS[job].get("steps", [])


def _checkouts(job):
    return [s for s in _steps(job) if str(s.get("uses", "")).startswith("actions/checkout@")]


def test_test_job_token_is_read_only():
    assert JOBS["test-github"]["permissions"] == {"contents": "read"}


def test_test_job_checkout_keeps_no_token():
    checkouts = _checkouts("test-github")
    assert checkouts, "expected test-github to check out the repository"
    assert all(s.get("with", {}).get("persist-credentials") is False for s in checkouts)


def test_test_job_never_uses_the_token():
    assert "secrets.GITHUB_TOKEN" not in yaml.safe_dump(JOBS["test-github"])


def test_only_the_badge_job_can_write():
    writers = sorted(name for name, job in JOBS.items() if job.get("permissions", {}).get("contents") == "write")
    assert writers == [BADGE_JOB]


def test_badge_job_runs_after_the_tests_on_main_only():
    job = JOBS[BADGE_JOB]
    assert job["needs"] == "test-github"
    assert "refs/heads/main" in job["if"]
    assert "always()" in job["if"], "a failing suite must still turn its badge red"


def test_badge_job_runs_no_repository_code():
    assert _checkouts(BADGE_JOB) == []


def test_each_leg_records_its_outcome_before_uploading_results():
    names = [s.get("name", "") for s in _steps("test-github")]
    record = next(i for i, s in enumerate(_steps("test-github")) if "steps.run_tests.outcome" in str(s.get("run", "")) + str(s.get("env", "")))
    upload = names.index("Upload test results")
    assert record < upload
    assert "test-results/outcome" in _steps("test-github")[record]["run"]
    assert "always()" in _steps("test-github")[record]["if"]
