"""Bounded MJ-REQ-255 Jobs layout and keyboard oracle; synthetic local UI only."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from tests.browser.visit_oracle import VisitOracle
from tests.integration.test_spine import PROFILE


ROOT = Path(os.environ.get("MJOBS_BROWSER_APP_ROOT", Path(__file__).resolve().parents[2]))

# The job page auto-previews resume alignment for each synthetic job it shows. The
# preview is a read-only POST; admit only these two literal fixture routes.
RESPONSIVE_PREVIEW_PATHS = tuple(
    f"/profiles/fixture/jobs/responsive-job-{index}/resume-alignment-preview"
    for index in (0, 1))


def _content_digest(store):
    # Hash every row of every table in primary-key order, so updates and
    # delete/insert swaps change the digest even when row counts do not.
    digest = hashlib.sha256()
    with store.engine.connect() as connection:
        for table in m.metadata.sorted_tables:
            order = list(table.primary_key.columns) or list(table.c)
            for row in connection.execute(select(table).order_by(*order)).mappings():
                digest.update(table.name.encode())
                digest.update(json.dumps(dict(row), sort_keys=True, default=str).encode())
    return digest.hexdigest()


def _is_exact_alignment_preview(method, url, expected_path):
    parts = urlsplit(url)
    return (method.upper() == "POST" and parts.path == expected_path and
            not parts.query and not parts.fragment)


def _preview_guard_record(response, before, after):
    try:
        read_only = response.status == 200 and response.json().get("read_only") is True
    except ValueError:
        read_only = False
    return {"status": response.status, "read_only": read_only, "unchanged": before == after}



@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ResponsiveJobsBrowserTests(unittest.TestCase):
    def test_jobs_fit_desktop_tablet_and_mobile_with_keyboard_selection(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-responsive-256-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "responsive-company", "name": "Fixture Company", "domain": "",
                })
                for index, title in enumerate(("Alpha Engineer", "Beta Engineer")):
                    job_id = f"responsive-job-{index}"
                    upsert(connection, m.jobs, {
                        "id": job_id, "company_id": "responsive-company",
                        "requisition": str(index), "title": title,
                        "description": "Synthetic local layout fixture.", "skills": [],
                        "location": "Remote", "remote_type": "REMOTE",
                    })
                    upsert(connection, m.routes, {
                        "id": f"{job_id}-route", "job_id": job_id,
                        "company_id": "responsive-company", "provider": "mock-ats",
                        "tenant": "fixture", "requisition": str(index),
                        "url": f"https://jobs.example.test/{job_id}",
                    })

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error"))
            thread = threading.Thread(target=server.run,
                                      kwargs={"sockets": [sock]}, daemon=True)
            blocked = []
            visits = VisitOracle(self, store, origin, [])
            job_ids = {"Alpha Engineer": "responsive-job-0", "Beta Engineer": "responsive-job-1"}
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Synthetic responsive API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context = browser.new_context()

                        def local_reads_only(route):
                            request = route.request
                            if visits.admit(request):
                                route.continue_()
                                return
                            if (urlsplit(request.url).netloc != urlsplit(origin).netloc
                                    or (request.method not in {"GET", "HEAD"} and not urlsplit(request.url).path.endswith("/resume-alignment-preview"))):
                                blocked.append((request.method, request.url))
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_reads_only)
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture')")
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        for width, height, columns in (
                                (1440, 1000, 2), (1101, 1112, 2), (1100, 1112, 1),
                                (860, 1112, 1), (834, 1112, 1), (390, 844, 1)):
                            with self.subTest(width=width, height=height):
                                page.set_viewport_size({"width": width, "height": height})
                                page.goto(origin, wait_until="domcontentloaded")
                                cards = page.locator(".job-list .job-card")
                                expect(cards).to_have_count(2)
                                for title in ("Alpha Engineer", "Beta Engineer"):
                                    expect(page.get_by_role(
                                        "button", name=f"Fixture Company {title}",
                                        exact=True)).to_be_visible()

                                # Each card's bulk checkbox precedes its card in DOM focus order.
                                first, second = cards.nth(0), cards.nth(1)
                                first.focus()
                                expect(first).to_be_focused()
                                page.keyboard.press("Tab")
                                page.keyboard.press("Tab")
                                expect(second).to_be_focused()
                                visits.expect_open("fixture", job_ids[second.locator(".job-card-title").inner_text()])
                                with visits.response(page) as view_response:
                                    page.keyboard.press("Enter")
                                visits.verify(view_response.value)
                                expect(second).to_have_class(re.compile(r"\bselected\b"))
                                detail = page.locator(".job-detail")
                                expect(detail.locator(":scope > h2")).to_have_text(
                                    second.locator(".job-card-title").inner_text())
                                mobile = width <= 780
                                if mobile:
                                    workspace = page.locator(".jobs-workspace.is-mobile-detail")
                                    expect(workspace).to_be_visible()
                                    expect(page.locator(".jobs-list-pane")).to_be_hidden()
                                    back = page.get_by_role("button", name="Back to jobs", exact=True)
                                    expect(back).to_be_focused()
                                    page.keyboard.press("Enter")
                                    expect(workspace).to_have_count(0)
                                    expect(second).to_be_focused()
                                page.keyboard.press("Shift+Tab")
                                page.keyboard.press("Shift+Tab")
                                expect(first).to_be_focused()
                                visits.expect_open("fixture", job_ids[first.locator(".job-card-title").inner_text()])
                                with visits.response(page) as view_response:
                                    page.keyboard.press("Space")
                                visits.verify(view_response.value)
                                expect(first).to_have_class(re.compile(r"\bselected\b"))
                                expect(detail.locator(":scope > h2")).to_have_text(
                                    first.locator(".job-card-title").inner_text())
                                if mobile:
                                    expect(page.locator(".jobs-workspace.is-mobile-detail")).to_be_visible()
                                    expect(page.get_by_role("button", name="Back to jobs", exact=True)).to_be_focused()

                                if mobile:
                                    expect(page.locator(".jobs-list-pane")).to_be_hidden()
                                else:
                                    expect(page.locator(".job-list")).to_be_visible()
                                expect(detail).to_be_visible()
                                actual_columns = page.locator(".job-grid").evaluate(
                                    "el => getComputedStyle(el).gridTemplateColumns.split(' ').length")
                                dimensions = page.evaluate("""() => ({
                                    content: document.documentElement.scrollWidth,
                                    viewport: innerWidth
                                })""")
                                if dimensions["content"] > dimensions["viewport"]:
                                    dimensions["overflowing"] = page.evaluate("""() =>
                                        [...document.querySelectorAll('body *')].map(el => {
                                            const r=el.getBoundingClientRect(), s=getComputedStyle(el);
                                            return {tag:el.tagName,cls:el.className,left:r.left,right:r.right,
                                                width:r.width,minWidth:s.minWidth,grid:s.gridTemplateColumns,
                                                whiteSpace:s.whiteSpace,overflow:s.overflow};
                                        }).filter(x => x.right > innerWidth + 1).slice(0,18)
                                    """)
                                self.assertEqual(
                                    (actual_columns, dimensions["content"] <= dimensions["viewport"]),
                                    (columns, True),
                                    f"columns={actual_columns}, dimensions={dimensions}")
                        visits.finish()
                        self.assertEqual(blocked, [], "No requests beyond local reads and exact visit receipts")
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()


class ResponsivePreviewGuardNegativeControls(unittest.TestCase):
    """Synthetic negative controls proving the responsive preview guard is not vacuous."""

    FIRST = "/profiles/fixture/jobs/responsive-job-0/resume-alignment-preview"
    SECOND = "/profiles/fixture/jobs/responsive-job-1/resume-alignment-preview"

    def _admitted(self, method, url):
        return any(_is_exact_alignment_preview(method, url, path)
                   for path in RESPONSIVE_PREVIEW_PATHS)

    def test_only_the_two_exact_post_routes_are_admitted(self):
        base = "http://127.0.0.1:1"
        self.assertEqual(RESPONSIVE_PREVIEW_PATHS, (self.FIRST, self.SECOND))
        self.assertTrue(self._admitted("POST", base + self.FIRST))
        self.assertTrue(self._admitted("post", base + self.SECOND))
        for url, method in [
            (base + "/profiles/fixture/jobs/responsive-job-2/resume-alignment-preview", "POST"),
            (base + "/profiles/other/jobs/responsive-job-0/resume-alignment-preview", "POST"),
            (base + "/profiles/third/jobs/responsive-job-1/resume-alignment-preview", "POST"),
            (base + "/profiles/fixture/jobs/responsive-job-0/view", "POST"),
            (base + "/profiles/fixture/company-preferences/responsive-company", "PUT"),
            (base + self.FIRST + "/extra", "POST"),
            (base + self.FIRST + "?x=1", "POST"),
            (base + self.SECOND + "#frag", "POST"),
            (base + self.FIRST, "PUT"),
            (base + self.SECOND, "GET"),
        ]:
            with self.subTest(url=url, method=method):
                self.assertFalse(self._admitted(method, url))

    def test_persisted_content_change_alters_the_digest(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-responsive-digest-") as directory:
            store = Store(f"sqlite:///{(Path(directory) / 'digest.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(dict(PROFILE))
                before = _content_digest(store)
                self.assertEqual(before, _content_digest(store))
                store.save_profile({**dict(PROFILE), "name": "Changed Synthetic Name"})
                self.assertNotEqual(before, _content_digest(store))
            finally:
                store.engine.dispose()

    def test_preview_record_rejects_non_read_only_or_changed_state(self):
        class FakeResponse:
            def __init__(self, status, body):
                self.status = status
                self._body = body

            def json(self):
                if isinstance(self._body, ValueError):
                    raise self._body
                return self._body

        self.assertEqual(
            _preview_guard_record(FakeResponse(200, {"read_only": True}), "a", "a"),
            {"status": 200, "read_only": True, "unchanged": True})
        self.assertFalse(
            _preview_guard_record(FakeResponse(200, {"read_only": False}), "a", "a")["read_only"])
        self.assertFalse(
            _preview_guard_record(FakeResponse(500, {"read_only": True}), "a", "a")["read_only"])
        self.assertFalse(
            _preview_guard_record(FakeResponse(200, ValueError("bad json")), "a", "a")["read_only"])
        self.assertFalse(
            _preview_guard_record(FakeResponse(200, {"read_only": True}), "a", "b")["unchanged"])


if __name__ == "__main__":
    unittest.main()
