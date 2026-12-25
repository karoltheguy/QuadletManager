"""Monaco is served on its own at /embed/editor, for a same-origin iframe (#600).

Monaco injects <style> elements with no nonce hook, so it moves into a frame
under /embed/, whose policy keeps style-src 'unsafe-inline' (#599) while the
main document can drop it. The frame talks to the dashboard over a
postMessage bridge; tests/e2e/test_embed_editor_e2e.py drives it in a browser.
"""
import json
import pathlib
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from main import app

FRAME_JS = pathlib.Path(__file__).parent.parent / "static" / "embed" / "editor_frame.js"


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", True), TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def logged_out_client():
    with patch("core.config_loader.global_config.dev_auto_login", False), TestClient(app) as test_client:
        yield test_client


@pytest.mark.unit
def test_requires_a_session(logged_out_client):
    response = logged_out_client.get("/embed/editor", follow_redirects=False)
    assert response.status_code == 303


@pytest.mark.unit
def test_serves_the_page_under_the_embed_policy(client):
    response = client.get("/embed/editor")
    assert response.status_code == 200
    assert "frame-ancestors 'self'" in response.headers["Content-Security-Policy"]
    assert 'id="editor-root"' in response.text


@pytest.mark.unit
def test_import_map_is_nonced_and_holds_only_quadlet_lint(client):
    response = client.get("/embed/editor")
    header_nonce = re.search(r"'nonce-([^']+)'", response.headers["Content-Security-Policy"]).group(1)
    match = re.search(r'<script type="importmap" nonce="([^"]+)">(.*?)</script>', response.text, re.S)
    assert match, "no nonced import map"
    assert match.group(1) == header_nonce
    assert list(json.loads(match.group(2))["imports"]) == ["@qm/quadlet_lint"]


@pytest.mark.unit
def test_no_inline_script_or_style(client):
    html = client.get("/embed/editor").text
    for tag in re.findall(r"<script\b[^>]*>", html, re.IGNORECASE):
        assert "src=" in tag or 'type="importmap"' in tag, tag
    assert "<style" not in html.lower()
    assert " style=" not in html.lower()


@pytest.mark.unit
def test_static_urls_are_cache_busted(client):
    html = client.get("/embed/editor").text
    urls = re.findall(r'(?:src|href)="(/static/[^"]+)"', html)
    assert urls
    for url in urls:
        assert "?v=" in url, url


@pytest.mark.unit
def test_frame_checks_who_sends_and_never_posts_to_any_origin():
    src = FRAME_JS.read_text(encoding="utf-8")
    assert "event.origin !== location.origin" in src
    assert "event.source !== window.parent" in src
    assert "postMessage(" in src
    assert "'*'" not in src and '"*"' not in src
    for call in re.findall(r"postMessage\(([^;]*)\)", src):
        assert "location.origin" in call, call
