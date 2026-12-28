"""E2E test for the bottom panel's per-tab header controls (issue #639)."""
import pytest
from playwright.sync_api import Page, expect

from tests.e2e.app_page import goto_app


@pytest.mark.e2e
def test_each_bottom_tab_shows_only_its_own_controls(page: Page):
    """The Terminal and Logs controls are never on screen together.

    Regression guard for issue #639: each group's own `display: flex` beat
    `.hidden`, so both stayed visible whichever tab was active.
    """
    goto_app(page)
    page.click("button.nav-item:has-text('Containers')")
    terminal_controls = page.locator(".terminal-controls")
    logs_controls = page.locator(".logs-controls")

    page.click(".bottom-tab[data-pane='logs']")
    expect(logs_controls).to_be_visible()
    expect(terminal_controls).to_be_hidden()

    page.click(".bottom-tab[data-pane='terminal']")
    expect(terminal_controls).to_be_visible()
    expect(logs_controls).to_be_hidden()
