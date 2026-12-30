"""Playwright E2E tests for the Overview tab (issue #79).

Requires the backend running at QM_APP_URL.
Unit tests (no browser required) live in tests/test_overview.py.
"""
import pytest
from jinja2 import Environment, FileSystemLoader

from tests.e2e.app_page import goto_app

try:
    from playwright.sync_api import Page, expect
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False
    import typing
    Page = typing.Any

    def expect(x: typing.Any) -> typing.Any:
        pass

pytestmark = pytest.mark.skipif(
    not HAS_PLAYWRIGHT, reason="Playwright not installed"
)


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="Playwright not installed")
@pytest.mark.e2e
def test_overview_tab_exists_in_nav(page: Page):
    """An 'Overview' nav button must be present."""
    goto_app(page)

    expect(page.locator("button.nav-item:has-text('Overview')")).to_be_visible()


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="Playwright not installed")
@pytest.mark.e2e
def test_overview_pane_is_default_tab(page: Page):
    """#overview-pane must be visible on initial page load (default tab)."""
    goto_app(page)

    expect(page.locator("#overview-pane")).to_be_visible()


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="Playwright not installed")
@pytest.mark.e2e
def test_overview_stat_tiles_present(page: Page):
    """Overview must render stat tiles with data-stat attributes."""
    goto_app(page)

    page.click("button.nav-item:has-text('Overview')")
    expect(page.locator("[data-stat='servers']")).to_be_visible()
    expect(page.locator("[data-stat='running']")).to_be_visible()
    expect(page.locator("[data-stat='stopped']")).to_be_visible()


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason="Playwright not installed")
@pytest.mark.e2e
def test_dashboard_tab_removed_from_nav(page: Page):
    """The old 'Dashboard' nav tab must no longer exist."""
    goto_app(page)

    expect(page.locator("button.nav-item:has-text('Dashboard')")).to_have_count(0)


# ── Card layout (issue #633) ─────────────────────────────────────────────────

LONG_NAME = "nextcloud-aio-collaborative-office-postgresql-database"

MEASURE = """() => {
    const box = (selector) => [...document.querySelectorAll(selector)].map(e => e.getBoundingClientRect());
    const cards = box('.overview-server-card'), pane = document.getElementById('overview-pane');
    const content = document.querySelector('.overview-content');
    const style = getComputedStyle(content);
    return {
        perRow: cards.filter(c => c.top === cards[0].top).length,
        cardWidth: cards[0].width,
        rowWidth: Math.max(...cards.map(c => c.right)) - cards[0].left,
        available: pane.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
        scrollsSideways: pane.scrollWidth > pane.clientWidth,
        cutOff: [...document.querySelectorAll('.overview-server-card')].filter(e => e.scrollWidth > e.clientWidth).length,
        tileHeight: box('.overview-stat-tile')[0].height,
        rowHeight: box('.overview-container-row')[0].height,
    };
}"""


def _show_overview(page, servers, width, density="relaxed"):
    """Open the Overview with that many servers, rendered by the app's own template."""
    containers = [
        {"name": "web", "status": "running", "health": "healthy"},
        {"name": LONG_NAME, "status": "running", "health": "unhealthy"},
        {"name": "db", "status": "stopped", "health": ""},
    ]
    html = Environment(loader=FileSystemLoader("templates"), autoescape=True).get_template("partials/overview.html").render(
        servers=[{"name": f"server-{i}.example.internal", "running": 12, "stopped": 3, "containers": containers}
                 for i in range(servers)],
        total_servers=servers, total_running=12, total_stopped=3, total_unreported=0,
    )
    page.route("**/api/overview", lambda route: route.fulfill(content_type="text/html", body=html))
    page.add_init_script(f"localStorage.setItem('qm-density', '{density}')")
    page.set_viewport_size({"width": width, "height": 900})
    goto_app(page)
    expect(page.locator(".overview-server-card")).to_have_count(servers)
    return page.evaluate(MEASURE)


@pytest.mark.e2e
@pytest.mark.parametrize(("density", "width", "per_row"), [
    ("relaxed", 768, 1), ("relaxed", 1024, 2), ("relaxed", 1440, 3), ("relaxed", 1920, 4),
    ("compact", 480, 1), ("compact", 1024, 3), ("compact", 1440, 4), ("compact", 1920, 6),
])
def test_cards_per_row_follow_the_window_and_the_density(page: Page, density, width, per_row):
    layout = _show_overview(page, 12, width, density)
    assert layout["perRow"] == per_row
    assert layout["cardWidth"] >= (384 if density == "relaxed" else 288)
    assert layout["rowWidth"] == pytest.approx(layout["available"], abs=1), "the cards must fill the page"


@pytest.mark.e2e
@pytest.mark.parametrize("density", ["relaxed", "compact"])
@pytest.mark.parametrize("servers", [1, 2])
def test_few_cards_stretch_to_fill_a_wide_window(page: Page, servers, density):
    layout = _show_overview(page, servers, 1920, density)
    assert layout["perRow"] == servers
    assert layout["available"] > 1700
    assert layout["rowWidth"] == pytest.approx(layout["available"], abs=1)


@pytest.mark.e2e
@pytest.mark.parametrize("density", ["relaxed", "compact"])
@pytest.mark.parametrize("width", [360, 480])
def test_a_narrow_overview_stacks_without_cutting_anything_off(page: Page, width, density):
    layout = _show_overview(page, 2, width, density)
    assert layout["perRow"] == 1
    assert not layout["scrollsSideways"]
    assert layout["cutOff"] == 0


@pytest.mark.e2e
def test_compact_makes_the_overview_much_tighter(page: Page):
    relaxed = _show_overview(page, 12, 1440)
    page.evaluate("() => { document.documentElement.dataset.density = 'compact'; }")
    compact = page.evaluate(MEASURE)
    assert compact["tileHeight"] <= relaxed["tileHeight"] / 2
    assert compact["rowHeight"] <= relaxed["rowHeight"] * 0.75
