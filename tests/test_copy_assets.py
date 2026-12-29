"""`npm run copy-assets` must replace an existing Monaco copy, not nest a new one in it (#644)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

PACKAGE_JSON = Path(__file__).resolve().parent.parent / "package.json"

OTHER_ASSETS = [
    "quadlet-lint/dist/index.js",
    "xterm/lib/xterm.js",
    "xterm/css/xterm.css",
    "xterm-addon-fit/lib/xterm-addon-fit.js",
    "htmx.org/dist/htmx.min.js",
    "chart.js/dist/chart.umd.js",
]


@pytest.mark.unit
def test_copy_assets_replaces_the_previous_monaco_version(tmp_path):
    copy_assets = json.loads(PACKAGE_JSON.read_text())["scripts"]["copy-assets"]
    node_modules = tmp_path / "node_modules"
    for asset in OTHER_ASSETS:
        (node_modules / asset).parent.mkdir(parents=True, exist_ok=True)
        (node_modules / asset).touch()

    def monaco_files_after_installing(version):
        package = node_modules / "monaco-editor/min/vs"
        shutil.rmtree(package, ignore_errors=True)
        package.mkdir(parents=True)
        (package / f"editor-{version}.js").touch()
        subprocess.run(["sh", "-c", copy_assets], cwd=tmp_path, check=True, timeout=30)
        served = tmp_path / "static/vendor/monaco"
        return {str(path.relative_to(served)) for path in served.rglob("*") if path.is_file()}

    # The first run starts without static/vendor, as in the Docker assets stage.
    assert monaco_files_after_installing("v1") == {"vs/editor-v1.js"}
    assert monaco_files_after_installing("v2") == {"vs/editor-v2.js"}
