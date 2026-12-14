"""Owned read-only observer and mounted historical display regressions."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from pathlib import Path
import socket
import subprocess
import threading
import time
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright, expect
import uvicorn

from tools.agent_dashboard import server

STATIC = Path(server.__file__).parent / "static"


@contextmanager
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(headless=True)
        try:
            yield instance
        finally:
            instance.close()


def test_observer_renders_actual_metadata_without_controls_or_external_requests(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "AGENTS.md").write_text("# Synthetic fixture\n", encoding="utf8")
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    git("init", "-b", "main")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "docs: synthetic observer")
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with ExitStack() as stack:
        for target in ("AgentSupervisor", "MissionControl", "ProgressHistory", "WorkHistory", "DeliveryLedger", "PublishedAcceptance"):
            stack.enter_context(patch.object(server, target, side_effect=AssertionError(target + " constructed")))
        stack.enter_context(patch("tools.agent_dashboard.live_monitor.windows_gpu_snapshot", return_value={"available": False}))
        app = server.create_app(root, monitor_only=True, monitor_session_root=tmp_path / "sessions")
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
        thread = threading.Thread(target=lambda: web.run(sockets=[sock]), daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not web.started and time.monotonic() < deadline:
                time.sleep(0.05)
            assert web.started
            with browser() as instance:
                context = instance.new_context()
                context.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).hostname == "127.0.0.1" and urlsplit(route.request.url).port == port else route.abort())
                page = context.new_page()
                requests, errors = [], []
                page.on("request", lambda request: requests.append((request.method, urlsplit(request.url).path)))
                page.on("pageerror", lambda error: errors.append(str(error)))
                base = f"http://127.0.0.1:{port}"
                page.goto(base, wait_until="domcontentloaded")
                expect(page.locator("#status")).to_have_text("Read-only observations")
                expect(page.locator("#commits")).to_contain_text("docs: synthetic observer")
                expect(page.locator("#activity")).to_contain_text("process state unverified")
                expect(page.locator("#activity")).to_contain_text("Unknown / Unknown")
                expect(page.get_by_role("button")).to_have_count(1)
                page.locator("summary").click()
                assert page.locator("details").evaluate("node => node.open")
                head = page.locator("#checkout").text_content()
                page.route("**/api/state", lambda route: route.fulfill(status=503, json={}))
                page.get_by_role("button", name="Refresh observations").click()
                expect(page.locator("#status")).to_contain_text("previous observations retained")
                assert page.locator("#checkout").text_content() == head
                assert page.locator("details").evaluate("node => node.open")
                assert not errors
                assert all(method == "GET" for method, _ in requests), requests
                assert all(path in {"/", "/api/state", "/static/monitor.css", "/static/monitor.js", "/favicon.ico"} for _, path in requests), requests
                assert page.request.post(base + "/api/launcher/launch", data="{}").status == 403
                assert page.request.get(base + "/fleet/").status == 404
                context.close()
        finally:
            web.should_exit = True
            thread.join(timeout=8)
            sock.close()
            assert not thread.is_alive()
    assert before == {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_mounted_terminal_display_and_paused_buffer_remain_bounded():
    source = (STATIC / "app.js").read_text(encoding="utf8")
    start = source.find("function trimTerminalText(")
    if start < 0:
        start = source.index("function appendTerminal(")
    actual = source[start:source.index("function connectTerminal(", start)]
    with browser() as instance:
        page = instance.new_page()
        page.set_content('<div id="node"><pre class="terminal"></pre><input class="terminal-follow" type="checkbox" checked></div>')
        page.add_script_tag(content='const $ = (selector, root=document) => root.querySelector(selector);\n' + actual)
        state = page.evaluate("""() => {
            const node = document.getElementById("node");
            const state = {node, paused: false, pending: ""};
            appendTerminal(state, "x".repeat(400000) + "LATEST");
            const displayed = node.querySelector(".terminal").textContent;
            state.paused = true;
            appendTerminal(state, "y".repeat(400000) + "PAUSED");
            return {displayed, pending: state.pending};
        }""")
        assert len(state["displayed"]) <= 240000
        assert state["displayed"].endswith("LATEST")
        assert "earlier output trimmed" in state["displayed"]
        assert len(state["pending"]) <= 240000
        assert state["pending"].endswith("PAUSED")


def test_existing_dashboard_refresh_joins_pending_read_and_recovers_after_error():
    source = (STATIC / "app.js").read_text(encoding="utf8")
    actual = source[source.index("async function refresh()"):source.index('$("#refreshBtn")')]
    with browser() as instance:
        page = instance.new_page()
        page.set_content('<div id="alerts"></div>')
        page.add_script_tag(content="""
            const $ = selector => document.querySelector(selector);
            let refreshInProgress = false;
            let reads = 0;
            let resolveRead, rejectRead;
            let rendered = null;
            function api() { reads++; return new Promise((resolve, reject) => {resolveRead=resolve;rejectRead=reject;}); }
            function renderRepo(data) {rendered=data.value;}
            function updateCard() {}
            function esc(value) {return String(value);}
        """ + actual)
        simultaneous = page.evaluate("() => { globalThis.pendingReads = [refresh(), refresh()]; return reads; }")
        assert simultaneous == 1
        result = page.evaluate("""async () => {
            resolveRead({value:"first",lanes:{}});
            await Promise.all(globalThis.pendingReads);
            const failed = refresh(); rejectRead(new Error("synthetic failure")); await failed;
            const later = refresh(); resolveRead({value:"later",lanes:{}}); await later;
            return {reads, rendered};
        }""")
        assert result == {"reads": 3, "rendered": "later"}
