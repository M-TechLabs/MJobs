import json
from pathlib import Path
from zipfile import ZipFile

import pytest


ROOT = Path(__file__).resolve().parents[2]
EXTENSION = ROOT / "apps" / "browser-companion"


def test_browser_companion_manifest_uses_mv3_and_scoped_permissions():
    manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["manifest_version"] == 3
    assert manifest["minimum_chrome_version"] == "114"
    assert set(manifest["permissions"]) == {"activeTab", "scripting", "storage", "sidePanel"}
    assert manifest["optional_host_permissions"] == [
        "http://localhost/*",
        "http://127.0.0.1/*",
    ]
    assert "host_permissions" not in manifest
    assert manifest["side_panel"]["default_path"] == "sidepanel.html"


@pytest.mark.skipif(
    not (EXTENSION / "dist" / "mjobs-browser-companion.zip").is_file(),
    reason="NOT_RUN: built browser-companion zip absent; run npm --prefix apps/browser-companion run build and package.py",
)
def test_built_extension_zip_contains_only_runtime_assets():
    archive = EXTENSION / "dist" / "mjobs-browser-companion.zip"
    with ZipFile(archive) as package:
        assert sorted(package.namelist()) == [
            "core.js",
            "draft-review.js",
            "manifest.json",
            "service-worker.js",
            "sidepanel.css",
            "sidepanel.html",
            "sidepanel.js",
        ]
        manifest = json.loads(package.read("manifest.json"))
        assert manifest["manifest_version"] == 3
