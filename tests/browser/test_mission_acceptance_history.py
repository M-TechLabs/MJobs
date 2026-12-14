"""Recovered acceptance-history browser contract against the current archive adapter.

The fixture owns its Git repository and SQLite stores. Imported screenshot totals
remain attributed comparisons and never become current canonical or per-ID proof.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from tools.agent_dashboard import server as mission_server
from tools.agent_dashboard.published_acceptance import EVIDENCE_PATHS

ROOT = Path(__file__).resolve().parents[2]


def test_acceptance_history_browser(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    for relative in EVIDENCE_PATHS:
        source, target = ROOT / relative, repo / relative
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Synthetic acceptance fixture",
             "-c", "user.email=fixture@example.invalid", "-c", f"core.hooksPath={hooks}", *args],
            check=True, capture_output=True, timeout=30,
        )

    git("init", "-b", "main")
    git("add", ".")
    git("commit", "-m", "Synthetic canonical history fixture")
    canonical_bytes = {path: path.read_bytes() for path in (repo / "planning").rglob("*")
                       if path.is_file()}
    supervisor = SimpleNamespace(root=repo, bus=tmp_path, mission_instance=True)
    with patch.object(mission_server, "AgentSupervisor", return_value=supervisor), \
            patch.object(mission_server, "published_origin", return_value=None), \
            patch.object(mission_server.MissionControl, "_remote_sha",
                         return_value=(None, "Synthetic fixture; no remote request")):
        app = mission_server.create_app(
            repo, mission_instance=True, progress_history_db=tmp_path / "canonical.sqlite3",
            acceptance_history_db=tmp_path / "archive.sqlite3",
        )
        current = app.state.mission_control.progress()
        assert current["available"]
        areas = [{key: row[key] for key in ("name", "pass", "total")}
                 for row in current["areas"]]
        priorities = [{key: row[key] for key in ("name", "pass", "total")}
                      for row in current["priorities"]]
        next(row for row in areas if row["pass"] > 0)["pass"] -= 1
        next(row for row in priorities if row["pass"] > 0)["pass"] -= 1
        baseline = {
            "provenance": "user_screenshot",
            "observed_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
            "provenance_note": "Synthetic unverified browser fixture",
            "original": {"pass": current["original"]["pass"] - 1, "total": current["original"]["total"]},
            "reference": {"pass": current["reference"]["pass"], "total": current["reference"]["total"]},
            "areas": areas, "priorities": priorities, "requirements": {"forged": "PASS"},
        }
        archived = app.state.acceptance_timeline.archive.import_screenshot(baseline)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        web = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        worker = threading.Thread(target=lambda: web.run(sockets=[sock]), daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not web.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(.05)
            assert web.started
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1510, "height": 990})
                page = context.new_page()
                errors, requests, external = [], [], []
                def local_only(route):
                    if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                        external.append(route.request.url)
                        route.abort()
                    else:
                        route.continue_()
                context.route("**/*", local_only)
                page.route("**/api/**", lambda route: route.fulfill(status=503, json={}))
                page.route("**/api/progress", lambda route: route.continue_())
                page.route("**/api/progress/**", lambda route: route.continue_())
                page.route("**/api/launcher/options", lambda route: route.fulfill(
                    json={"lanes": [], "token": app.state.mission_control.token}))
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("request", lambda request: requests.append((request.method, urlsplit(request.url).path)))
                try:
                    page.goto(origin + "/", wait_until="domcontentloaded")
                    expect(page.locator("#acceptanceBaseline option")).to_have_count(2, timeout=15000)
                    expect(page.locator("#acceptanceSparkline circle")).to_have_count(2)
                    expect(page.locator("#acceptanceComparison")).to_contain_text("User screenshot (unverified aggregate)")
                    expect(page.locator("#acceptanceComparison")).to_contain_text("+1 change in reported PASS totals")
                    expect(page.locator("#acceptanceTransitionsCount")).to_contain_text("per-ID comparison unavailable")
                    response = page.request.get(origin + f"/api/progress/timeline/{archived * 2 + 1}")
                    assert response.status == 200 and response.json()["requirements"] == {}
                    assert page.request.post(origin + "/api/progress/checkpoint").status == 403
                    total_text = f"{current['original']['pass']} / {current['original']['total']}"
                    expect(page.locator(".release-main-metric .release-big")).to_contain_text(total_text)
                    page.locator("#acceptanceCaptureNow").click()
                    expect(page.locator("#acceptanceBaseline option")).to_have_count(3, timeout=15000)
                    expect(page.locator("#acceptanceSparkline circle")).to_have_count(3)
                    page.locator("#acceptanceSparkline circle").first.hover()
                    expect(page.locator("#acceptanceHoverTooltip")).to_be_visible()
                    expect(page.locator("#acceptanceHoverTooltip")).to_contain_text("unverified aggregate")
                    page.locator("#acceptanceMetric").select_option("priority:P0")
                    expect(page.locator("#acceptanceTimelineLabel")).to_contain_text("P0")
                    page.locator("#acceptanceRange").fill("1")
                    page.locator("#acceptanceRange").dispatch_event("input")
                    expect(page.locator("#acceptanceBaseline")).to_have_value("2")
                    page.locator("#acceptanceExpandAll").click()
                    assert page.locator("#acceptanceTransitions").evaluate("el => el.open")
                    page.locator("#acceptanceCollapseAll").click()
                    assert not page.locator("#acceptanceTransitions").evaluate("el => el.open")
                    expect(page.locator("#acceptanceTransitionsCount")).to_contain_text("0 changed statuses")
                    expect(page.locator(".release-main-metric .release-big")).to_contain_text(total_text)
                    assert not errors, errors
                    assert not external, external
                    assert all(method == "GET" or path == "/api/progress/checkpoint"
                               for method, path in requests), requests
                    assert all(path.read_bytes() == contents for path, contents in canonical_bytes.items())
                finally:
                    context.close()
                    browser.close()
        finally:
            web.should_exit = True
            worker.join(timeout=8)
            sock.close()
            assert not worker.is_alive()
