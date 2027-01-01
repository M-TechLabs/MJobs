"""Mounted browser recovery of a durable Application Kit after API/store restart.

Phase one prepares a complete kit through the mounted API with synthetic local
records, then reviews and downloads its exact manifest and artifacts through the
built web UI. The server is stopped, the SQLite store is disposed and reopened
from disk, and a fresh API/window loads the saved kit again. Every bound
artifact and the downloaded manifest must match the original exact bytes with
only reads, no submission/sending controls or requests, and review-only state.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store
from sqlalchemy import select
from tests.browser import test_application_kit_downloads_465 as fixture


ROOT = Path(__file__).resolve().parents[2]
LABELS = fixture.LABELS


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class ApplicationKitDurableReopen465BrowserTests(
        fixture.ApplicationKitDownload465BrowserTests):
    test_unavailable_artifacts_have_no_downloads_and_available_bytes_match_manifest = None

    def _start_server(self, store):
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(
            store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", timeout_graceful_shutdown=3))
        thread = threading.Thread(
            target=run_owned_browser_server, args=(server,),
            kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                sock.close()
                self.fail("Application kit durable-reopen API did not start")
            time.sleep(0.02)
        return server, thread, sock, origin

    @staticmethod
    def _stop_server(server, thread, sock):
        server.should_exit = True
        if thread.ident is not None:
            thread.join(timeout=5)
        sock.close()
        if thread.is_alive():
            raise AssertionError("Application kit durable-reopen API did not stop")

    def _context_page(self, playwright, origin, *, collect):
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            accept_downloads=True, viewport={"width": 1440, "height": 900})
        context.add_init_script(
            "localStorage.setItem('mjobs-profile', 'fixture');")
        origin_netloc = urlsplit(origin).netloc
        local, external = [], []
        collect["local"], collect["external"] = local, external

        def local_only(route):
            request = route.request
            parsed = urlsplit(request.url)
            if parsed.scheme in {"blob", "data"}:
                route.continue_()
                return
            if parsed.netloc != origin_netloc:
                external.append((request.method, parsed.netloc, parsed.path))
                route.abort()
                return
            local.append((request.method, request.url, request.post_data))
            route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.set_default_timeout(10000)
        return browser, context, page

    def _download_manifest(self, page, region):
        with page.expect_download() as observed:
            region.get_by_role(
                "button", name="Download kit manifest", exact=True).click()
        download = observed.value
        self.assertIsNone(download.failure())
        self.assertEqual(
            download.suggested_filename, "application-kit-manifest-v1.json")
        return Path(download.path()).read_text(encoding="utf-8")

    def test_saved_kit_survives_reopen_and_downloads_exact_manifest_bytes(self):
        base = f"/profiles/{fixture.PROFILE_ID}/applications/{fixture.APPLICATION_ID}"
        manifest_path = base + "/application-kit-manifest"
        first_server, first_thread, first_sock, first_origin = self._start_server(
            self.store)
        try:
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, first_origin, collect={})
                try:
                    self._open_application(page, first_origin)
                    first = self._page_json(
                        page, first_origin, manifest_path,
                        {"generate": True, "answers": fixture.ANSWERS})
                    self.assertEqual(first["manifest_version"], 1)
                    self.assertEqual(first["mode"], "PREPARATION_ONLY")
                    self.assertIs(first["submission_authorized"], False)
                    self.assertIs(first["send_authorized"], False)
                    for name in ("tailored_resume", "cover_letter",
                                 "draft_answers", "follow_up"):
                        self.assertIn(first["artifacts"][name]["state"],
                                      {"ready", "review_required"})
                        self.assertIn("txt", first["artifacts"][name]["sha256"])
                    region = self._open_application(page, first_origin)
                    expect(region.get_by_role("status")).to_contain_text(
                        "Saved kit version 1")
                    self.assertEqual(
                        json.loads(self._download_manifest(page, region)), first)
                    expect(region).to_contain_text(
                        "Submission and sending are not authorized from this review.")
                    self.assertEqual(
                        region.get_by_role(
                            "button",
                            name=re.compile("submit|send|apply", re.I),
                        ).count(),
                        0,
                    )
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(first_server, first_thread, first_sock)
        self.store.engine.dispose()

        self.store = Store(
            f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        second_server, second_thread, second_sock, second_origin = self._start_server(
            self.store)
        try:
            collected = {}
            with sync_playwright() as playwright:
                browser, context, page = self._context_page(
                    playwright, second_origin, collect=collected)
                page_errors = []
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                try:
                    region = self._open_application(page, second_origin)
                    expect(region.get_by_role("status")).to_contain_text(
                        "Saved kit version 1")
                    expect(region).to_contain_text(
                        "Submission and sending are not authorized from this review.")
                    collected["local"].clear()
                    phase = len(collected["local"])
                    manifest_bytes = self._download_manifest(page, region)
                    self.assertEqual(json.loads(manifest_bytes), first)
                    for name in ("tailored_resume", "cover_letter",
                                 "draft_answers", "follow_up"):
                        artifact = first["artifacts"][name]
                        content = self._click_download(
                            page, region,
                            f"Download {LABELS[name]} TXT",
                            self._expected_filename(first, name, "txt"),
                        )
                        self.assertEqual(
                            hashlib.sha256(content).hexdigest(),
                            artifact["sha256"]["txt"],
                            name,
                        )
                    phase_requests = collected["local"][phase:]
                    writes = [
                        (method, urlsplit(url).path)
                        for method, url, _ in phase_requests
                        if method not in {"GET", "HEAD"}
                    ]
                    self.assertEqual(writes, [])
                    self.assertFalse(any(
                        re.search(r"/(submit|send|apply)(?:/|$|\?)",
                                  urlsplit(url).path, re.IGNORECASE)
                        for _, url, _ in collected["local"]
                    ))
                    self.assertEqual(collected["external"], [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(
                        region.get_by_role(
                            "button",
                            name=re.compile("submit|send|apply", re.I),
                        ).count(),
                        0,
                    )
                finally:
                    context.close()
                    browser.close()
        finally:
            self._stop_server(second_server, second_thread, second_sock)

        with self.store.engine.connect() as connection:
            application = connection.execute(select(m.applications).where(
                m.applications.c.id == fixture.APPLICATION_ID,
            )).mappings().one()
            self.assertEqual(application["state"], "PREPARED")
            self.assertIsNone(application["submitted_at"])
            self.assertEqual(connection.execute(select(m.operations).where(
                m.operations.c.entity_id == fixture.APPLICATION_ID)).all(), [])
            rows = connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id
                == fixture.APPLICATION_ID,
            )).scalars().all()
            self.assertEqual(rows, [1])


if __name__ == "__main__":
    unittest.main()
