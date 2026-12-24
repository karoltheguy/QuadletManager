"""The main document runs without style-src 'unsafe-inline' (#487).

A blocked style is silent apart from a securitypolicyviolation event, so
this records every such event while the dashboard loads and moves through
its tabs, the theme toggle and the bottom panel, and expects none.
"""
import pytest

from tests.e2e.app_page import goto_app

_RECORD = """
window.__cspViolations = [];
document.addEventListener('securitypolicyviolation', (e) => {
    window.__cspViolations.push(e.violatedDirective + ' ' + (e.blockedURI || 'inline') + ' ' + (e.sourceFile || ''));
});
"""


@pytest.mark.e2e
def test_dashboard_raises_no_style_violations(page):
    page.add_init_script(_RECORD)
    goto_app(page)
    page.wait_for_function("() => document.documentElement.dataset.appReady === '1'", timeout=15_000)
    for tab in ("monitor", "containers", "settings", "overview"):
        page.click(f"[data-tab='{tab}']")
        page.wait_for_timeout(200)
    page.click("[data-action='toggle-theme']")
    page.click("[data-tab='containers']")
    page.evaluate("openBottomPanel('terminal')")
    page.wait_for_timeout(300)
    violations = page.evaluate("() => window.__cspViolations")
    assert not [v for v in violations if v.startswith("style-src")], violations
