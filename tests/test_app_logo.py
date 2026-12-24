"""
The app logo (static/img/) is shown on the login page and in the dashboard nav.

Each page carries one <img> per theme: the "for-dark-bg" logo is shown on the
dark theme and the "for-light-bg" logo on the light theme. CSS keyed on
<html data-theme> picks which one is visible, so the theme toggle swaps the
logo with no JS.
"""
import pathlib
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from main import app
from tests.css_source import strip_comments

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "static"

LOGIN_LOGOS = ("img/quadlet-manager-for-dark-bg.svg", "img/quadlet-manager-for-light-bg.svg")
NAV_LOGOS = (
    "img/quadlet-manager-small-for-dark-bg.svg",
    "img/quadlet-manager-small-for-light-bg.svg",
)


@pytest.fixture
def client():
    with patch("core.config_loader.global_config.dev_auto_login", True):
        with TestClient(app) as test_client:
            yield test_client


@pytest.fixture
def login_client():
    with patch("core.config_loader.global_config.dev_auto_login", False):
        with TestClient(app) as test_client:
            yield test_client


def _img_tags(html: str) -> list[str]:
    return re.findall(r"<img\b[^>]*>", html)


def _assert_logo_pair(html: str, logos: tuple[str, str], alt: str) -> None:
    imgs = _img_tags(html)
    for logo, theme_class in zip(logos, ("logo-for-dark-bg", "logo-for-light-bg")):
        matches = [tag for tag in imgs if f"/static/{logo}?v=" in tag]
        assert len(matches) == 1, f"Expected one versioned <img> for {logo}, got {matches}"
        tag = matches[0]
        assert theme_class in tag, f"{logo} <img> must carry class {theme_class!r}: {tag}"
        assert f'alt="{alt}"' in tag, f"{logo} <img> must have alt={alt!r}: {tag}"


@pytest.mark.unit
@pytest.mark.parametrize("logo", LOGIN_LOGOS + NAV_LOGOS)
def test_logo_files_exist(logo):
    assert (STATIC_DIR / logo).is_file()


@pytest.mark.unit
def test_login_page_shows_both_theme_logos(login_client):
    response = login_client.get("/login")
    assert response.status_code == 200
    # The card's <h1> already names the app right below, so the logo is decorative.
    _assert_logo_pair(response.text, LOGIN_LOGOS, alt="")


@pytest.mark.unit
def test_dashboard_nav_shows_both_theme_logos(client):
    response = client.get("/")
    assert response.status_code == 200
    nav = re.search(r'<div class="nav-brand[^"]*">(.*?)</div>', response.text, re.S)
    assert nav, "dashboard must keep its .nav-brand element"
    # Nothing else in the nav names the app: the logo carries the name.
    _assert_logo_pair(nav.group(1), NAV_LOGOS, alt="QuadletManager")


@pytest.mark.unit
def test_login_css_swaps_logo_by_theme(login_client):
    css = strip_comments(login_client.get("/login").text)
    assert re.search(r':root\[data-theme="light"\]\s+\.logo-for-dark-bg\s*\{[^}]*display:\s*none', css)
    assert re.search(r':root\[data-theme="light"\]\s+\.logo-for-light-bg\s*\{[^}]*display:\s*block', css)
    # With no saved override the login page has no data-theme: follow the OS.
    assert re.search(
        r"@media\s*\(prefers-color-scheme:\s*light\)\s*\{\s*:root:not\(\[data-theme\]\)\s+\.logo-for-dark-bg",
        css,
    )


@pytest.mark.unit
def test_dashboard_css_swaps_logo_by_theme():
    css = strip_comments((STATIC_DIR / "layout.css").read_text(encoding="utf-8"))
    assert re.search(r"\.logo-for-light-bg\s*\{[^}]*display:\s*none", css)
    assert re.search(r':root\[data-theme="light"\]\s+\.logo-for-dark-bg\s*\{[^}]*display:\s*none', css)
    assert re.search(r':root\[data-theme="light"\]\s+\.logo-for-light-bg\s*\{[^}]*display:\s*block', css)


APP_ICON = "img/quadlet-manager-app-icon.svg"


def _assert_app_icon_favicon(html: str) -> None:
    links = re.findall(r'<link\b[^>]*rel="icon"[^>]*>', html)
    assert len(links) == 1, f"Expected exactly one favicon link, got {links}"
    assert f"/static/{APP_ICON}?v=" in links[0]
    assert 'type="image/svg+xml"' in links[0]


@pytest.mark.unit
def test_login_links_the_app_icon_as_favicon(login_client):
    response = login_client.get("/login")
    assert response.status_code == 200
    _assert_app_icon_favicon(response.text)


@pytest.mark.unit
def test_dashboard_links_the_app_icon_as_favicon(client):
    response = client.get("/")
    assert response.status_code == 200
    _assert_app_icon_favicon(response.text)
