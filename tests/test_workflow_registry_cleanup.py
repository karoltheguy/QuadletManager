"""The registry cleanup may only ever delete old, untagged images.

A looser setting would delete published releases, and nothing else would
notice until someone tried to pull one.
"""

import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "registry-cleanup.yml"


def _job():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["cleanup"]


def test_only_old_untagged_images_are_deleted():
    settings = dict(_job()["steps"][0]["with"])
    settings.pop("dry-run")
    assert settings == {
        "package": "quadletmanager",
        "delete-untagged": True,
        "older-than": "7 days",
        "validate": True,
    }


def test_the_job_can_only_write_packages():
    assert _job()["permissions"] == {"packages": "write"}


def test_the_action_is_pinned_to_a_commit():
    # It holds a token that can delete releases, so a moved tag must not reach it.
    assert re.fullmatch(r"dataaxiom/ghcr-cleanup-action@[0-9a-f]{40}", _job()["steps"][0]["uses"])
