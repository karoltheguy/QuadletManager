"""
Tests for wiring the client-side quadlet-lint adapter into the editor pane
(Issue #199).

These assert wiring that does not exist yet -- static/quadlet_lint.js is not
loaded by dashboard.html, and templates/partials/editor_pane.html does not
create a Monaco model explicitly, call attachQuadletLint, or dispose of the
model/detach handler on teardown. This is the RED phase of a TDD cycle: all
tests below are expected to fail until that wiring is implemented.
"""
import os
import re

import pytest

BASE_DIR = os.path.join(os.path.dirname(__file__), "..")
DASHBOARD_HTML_PATH = os.path.join(BASE_DIR, "templates", "dashboard.html")
EDITOR_PANE_HTML_PATH = os.path.join(BASE_DIR, "templates", "partials", "editor_pane.html")
QUADLET_LINT_JS_PATH = os.path.join(BASE_DIR, "static", "quadlet_lint.js")
EDITOR_JS_PATH = os.path.join(BASE_DIR, "static", "modules", "editor.js")


def _dashboard_html():
    with open(DASHBOARD_HTML_PATH, encoding="utf-8") as f:
        return f.read()


def _editor_pane_html():
    with open(EDITOR_PANE_HTML_PATH, encoding="utf-8") as f:
        return f.read()


def _editor_js():
    with open(EDITOR_JS_PATH, encoding="utf-8") as f:
        return f.read()


def _quadlet_lint_js():
    with open(QUADLET_LINT_JS_PATH, encoding="utf-8") as f:
        return f.read()

FRAME_JS_PATH = os.path.join(BASE_DIR, "static", "embed", "editor_frame.js")


def _frame_js():
    with open(FRAME_JS_PATH, encoding="utf-8") as f:
        return f.read()


def _frame_function(name):
    """One top-level function of editor_frame.js, sliced so each check is
    aimed at the code it was written for (#601 moved the mount there)."""
    source = _frame_js()
    start = source.find(f"function {name}(")
    assert start != -1, f"static/embed/editor_frame.js must define {name}()"
    end = source.find("\n}\n", start)
    return source[start:end + 2]


@pytest.mark.unit
def test_editor_pane_creates_model_explicitly():
    """quadlet-lint picks its file-type rules from the model's URI, so the
    frame builds the model itself from the real file name."""
    load = _frame_function("load")
    assert "monaco.Uri.file(msg.fileName)" in load
    assert "monaco.editor.createModel(" in load


@pytest.mark.unit
def test_editor_pane_calls_attach_quadlet_lint():
    assert "detachLint = attachQuadletLint(monaco, model)" in _frame_function("load")


@pytest.mark.unit
def test_editor_pane_teardown_detaches_lint_then_disposes_the_model():
    """A pending debounced lint must not fire on a disposed model, and a model
    still shown by the editor must not be disposed."""
    drop = _frame_function("dropModel")
    detach = drop.find("detachLint()")
    unset = drop.find("editor.setModel(null)")
    dispose = drop.find("model.dispose()")
    assert -1 < detach < unset < dispose, drop
    load = _frame_function("load")
    assert -1 < load.find("dropModel()") < load.find("createModel(")


@pytest.mark.unit
def test_editor_pane_does_not_reuse_quadlet_owner_string():
    """'quadlet' belongs to the dashboard's server-validate markers; the lint
    keeps its own 'quadlet-lint' owner, or each run would wipe the other's."""
    load = _frame_function("load")
    assert "'quadlet'" not in load and '"quadlet"' not in load
    assert "msg.owner !== PARENT_MARKER_OWNER" in _frame_function("setMarkers")
    assert "const PARENT_MARKER_OWNER = 'quadlet';" in _frame_js()


@pytest.mark.unit
def test_editor_frame_registers_providers_once_before_listening():
    """Providers are global to Monaco: registered once per frame, as soon as
    Monaco loads and before any load message can arrive."""
    js = _frame_js()
    assert js.count("registerQuadletLintProviders(monaco, 'ini')") == 1
    register = js.find("registerQuadletLintProviders(monaco")
    assert -1 < register < js.find("window.addEventListener('message', onMessage)")


@pytest.mark.unit
def test_dashboard_loads_quadlet_lint_as_module_script():
    html = _dashboard_html()
    match = re.search(
        r'<script[^>]*type="module"[^>]*src="(?:/static/quadlet_lint\.js[^"]*|'
        r'\{\{ *asset_url\(.quadlet_lint\.js.\) *\}\})"[^>]*>'
        r'|<script[^>]*src="(?:/static/quadlet_lint\.js[^"]*|'
        r'\{\{ *asset_url\(.quadlet_lint\.js.\) *\}\})"[^>]*type="module"[^>]*>',
        html,
    )
    assert match, (
        "Expected dashboard.html to load quadlet_lint.js via a "
        '<script type="module"> tag, either with a literal /static/ path or '
        "through asset_url(). Without this, the "
        "client-side quadlet-lint adapter is never loaded into the page."
    )


@pytest.mark.unit
def test_quadlet_lint_js_defines_register_providers_helper():
    js = _quadlet_lint_js()

    assert "registerCompletionProvider" in js, (
        "Expected static/quadlet_lint.js to import registerCompletionProvider from "
        "./vendor/quadlet-lint/monaco.js. Without this import, quadlet_lint.js has no "
        "way to wire Monaco completion suggestions into the editor."
    )
    assert "registerHoverProvider" in js, (
        "Expected static/quadlet_lint.js to import registerHoverProvider from "
        "./vendor/quadlet-lint/monaco.js. Without this import, quadlet_lint.js has no "
        "way to wire Monaco hover tooltips into the editor."
    )
    assert "registerCodeActionProvider" in js, (
        "Expected static/quadlet_lint.js to import registerCodeActionProvider from "
        "./vendor/quadlet-lint/monaco.js. Without this import, quadlet_lint.js has no "
        "way to wire Monaco quick-fix code actions into the editor."
    )
    assert "registerQuadletLintProviders" in js, (
        "Expected static/quadlet_lint.js to define and export a "
        "registerQuadletLintProviders(monacoNs, languageId) function that registers all "
        "three quadlet-lint Monaco providers. Without this exported helper, callers have "
        "no single entry point to wire completion/hover/code-action support into a "
        "Monaco language."
    )
    assert "registerCompletionProvider(" in js, (
        "Expected static/quadlet_lint.js's registerQuadletLintProviders() to actually "
        "call registerCompletionProvider(...), not just import it."
    )
    assert "registerHoverProvider(" in js, (
        "Expected static/quadlet_lint.js's registerQuadletLintProviders() to actually "
        "call registerHoverProvider(...), not just import it."
    )
    assert "registerCodeActionProvider(" in js, (
        "Expected static/quadlet_lint.js's registerQuadletLintProviders() to actually "
        "call registerCodeActionProvider(...), not just import it."
    )


@pytest.mark.unit
def test_dashboard_has_no_inline_module_script():
    html = _dashboard_html()
    inline_module_tags = [
        m.group(0)
        for m in re.finditer(r"<script\b([^>]*)>", html, re.IGNORECASE)
        if re.search(r'\btype=["\']module["\']', m.group(1), re.IGNORECASE)
        and not re.search(r'\bsrc\s*=', m.group(1), re.IGNORECASE)
    ]
    assert not inline_module_tags, (
        "Expected dashboard.html to contain no inline <script type=\"module\"> blocks "
        f"without a src attribute, but found: {inline_module_tags}. Issue #472 eliminates "
        "inline module scripts so 'unsafe-inline' can be removed from the script-src CSP."
    )


@pytest.mark.unit
def test_import_map_exposes_quadlet_lint():
    from api.routes import asset_url, module_import_map

    assert (
        module_import_map()["imports"].get("@qm/quadlet_lint")
        == asset_url("quadlet_lint.js")
    ), (
        'Expected module_import_map()["imports"]["@qm/quadlet_lint"] to equal '
        f'{asset_url("quadlet_lint.js")!r} so ES modules can import "@qm/quadlet_lint" '
        f'directly, but got {module_import_map()["imports"].get("@qm/quadlet_lint")!r}.'
    )


@pytest.mark.unit
def test_editor_imports_quadlet_lint_helpers():
    # #601: Monaco and the lint run in the editor frame; editor.js has neither.
    assert "@qm/quadlet_lint" not in _editor_js()
    js = _frame_js()
    match = re.search(
        r"import\s*\{(?=[^}]*\battachQuadletLint\b)(?=[^}]*\bregisterQuadletLintProviders\b)[^}]*\}\s*from\s*['\"]@qm/quadlet_lint['\"]",
        js,
    )
    assert match, (
        "Expected static/embed/editor_frame.js to contain a static import statement pulling "
        "both `attachQuadletLint` and `registerQuadletLintProviders` from '@qm/quadlet_lint'."
    )


@pytest.mark.unit
def test_no_static_js_reads_quadlet_lint_globals():
    from tests.js_source import read_static_js

    js = read_static_js()
    forbidden = (
        "window.attachQuadletLint",
        "window.registerQuadletLintProviders",
        "window._quadletLintReady",
    )
    found = [name for name in forbidden if name in js]
    assert not found, (
        "Expected no static JavaScript to read quadlet-lint globals on window, "
        f"but found references to: {found}. Issue #472 removes window globals in favor "
        "of direct ES module imports from '@qm/quadlet_lint'."
    )

