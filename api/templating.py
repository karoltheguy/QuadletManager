"""Jinja templates and the cache-busted asset URLs they use."""

import os

from fastapi.templating import Jinja2Templates


templates = Jinja2Templates(directory="templates")

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


def _asset_version(filename: str) -> int:
    """Return the on-disk mtime (as an int) of a static asset, for cache-busting.

    Missing files (e.g. a build-generated vendor asset not present in this
    environment) degrade to an unversioned-but-stable ?v=0 rather than take
    the whole page down; the value corrects itself to a real mtime once the
    file exists.
    """
    try:
        return int(os.path.getmtime(os.path.join(STATIC_DIR, filename)))
    except OSError:
        return 0


STYLESHEETS = (
    "tokens.css",
    "base.css",
    "layout.css",
    "components.css",
    "monitor.css",
    "inspector.css",
    "overview.css",
    "editor.css",
    "terminal.css",
    "settings.css",
    "tree.css",
    "theme_customization.css",
)


def asset_url(filename: str) -> str:
    """Return a cache-busted URL for a static asset, e.g. /static/main.js?v=1712345678.

    Registered as a Jinja global so any template can version any static file
    without the route having to pass a per-asset context key.
    """
    return f"/static/{filename}?v={_asset_version(filename)}"


def module_import_map() -> dict:
    """Import map for the app's ES modules, keyed @qm/<stem>.

    Covers every module under static/modules/. quadlet_lint.js is not here:
    only the editor frame imports it, through its own map (#602).

    Module-to-module imports bypass the asset_url busting that template script
    tags get, so without this a changed module could be served stale behind an
    unchanged main.js.

    Returns a mapping rather than a JSON string so the template can render it
    with Jinja's `tojson`, which escapes `<` and `&` and needs no `|safe`.
    """
    modules_dir = os.path.join(STATIC_DIR, "modules")
    imports = {}
    if os.path.isdir(modules_dir):
        for entry in sorted(os.listdir(modules_dir)):
            if entry.endswith(".js"):
                stem = entry[:-3]
                imports[f"@qm/{stem}"] = f"/static/modules/{entry}?v={_asset_version(os.path.join('modules', entry))}"
    return {"imports": imports}


templates.env.globals["asset_url"] = asset_url
templates.env.globals["module_import_map"] = module_import_map
templates.env.globals["stylesheets"] = STYLESHEETS
