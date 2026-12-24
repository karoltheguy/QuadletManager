"""/embed/ documents get their own Content-Security-Policy (#599).

Monaco (#485) and xterm (#486) inject <style> elements with no nonce hook, so
they will run in same-origin iframes under /embed/ whose policy keeps
style-src 'unsafe-inline' and may be framed by the app itself. Every other
path keeps today's header byte for byte.
"""
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from core.security_headers import build_csp, is_embed_path
from main import app

NONCE = "n0nce"

# #602: Monaco runs framed, so the main document drops its data: font and
# blob: worker allowances; the /embed/ policy keeps them. #487: with xterm
# framed too, its style-src takes the nonce instead of 'unsafe-inline'.
DEFAULT_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'nonce-n0nce'; "
    "style-src 'self' 'nonce-n0nce' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "worker-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

EMBED_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'nonce-n0nce'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'none'; "
    "frame-ancestors 'self'"
)


def _directives(policy):
    return {part.split()[0]: part.split()[1:] for part in policy.split("; ")}


@pytest.mark.unit
def test_default_policy_is_unchanged():
    assert build_csp(NONCE) == DEFAULT_POLICY


@pytest.mark.unit
def test_embed_policy():
    assert build_csp(NONCE, embed=True) == EMBED_POLICY


@pytest.mark.unit
def test_embed_policy_keeps_scripts_strict():
    script_src = _directives(build_csp(NONCE, embed=True))["script-src"]
    assert "'nonce-n0nce'" in script_src
    assert "'unsafe-inline'" not in script_src
    assert "'unsafe-eval'" not in script_src


@pytest.mark.unit
@pytest.mark.parametrize("path, expected", [
    ("/embed/", True),
    ("/embed/a/b", True),
    ("/embed", False),
    ("/embedded", False),
    ("/foo/embed/x", False),
    ("/EMBED/x", False),
])
def test_is_embed_path(path, expected):
    assert is_embed_path(path) is expected


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", True), TestClient(app) as test_client:
        yield test_client


def _header_with_fixed_nonce(response):
    header = response.headers["Content-Security-Policy"]
    return re.sub(r"'nonce-[^']+'", f"'nonce-{NONCE}'", header)


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/", "/embed", "/embedded"])
def test_other_paths_get_the_default_header(client, path):
    assert _header_with_fixed_nonce(client.get(path, follow_redirects=False)) == DEFAULT_POLICY


@pytest.mark.unit
def test_embed_paths_get_the_embed_header(client):
    response = client.get("/embed/x", follow_redirects=False)
    assert _header_with_fixed_nonce(response) == EMBED_POLICY
