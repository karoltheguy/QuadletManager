"""Skip when the podman host is missing, or fail when CI promised one (#572)."""

import os

import pytest


def skip_or_fail(reason: str) -> None:
    """Skip locally; fail where QM_REQUIRE_PODMAN_HOST is set, as in the CI podman job."""
    if os.environ.get("QM_REQUIRE_PODMAN_HOST"):
        pytest.fail(reason)
    pytest.skip(reason)
