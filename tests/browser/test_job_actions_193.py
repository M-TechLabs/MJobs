"""Connected browser proof for profile-scoped job actions."""
from copy import deepcopy
from pathlib import Path
import hashlib
import json
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import quote, urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as persistence_models
from packages.persistence.store import Store
from services.discovery.manual_capture import capture_manual_job
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


def _persisted_application_activity(store):
    tables = (
        persistence_models.applications,
        persistence_models.attempts,
        persistence_models.operations,
    )
    with store.engine.connect() as connection:
        return {
            table.name: tuple(
                dict(row) for row in connection.execute(
                    select(table).order_by(*table.primary_key.columns)
                ).mappings()
            )
            for table in tables
        }


def _content_digest(store):
    # Hash every row of every table in primary-key order, so updates and
    # delete/insert swaps change the digest even when row counts do not.
    digest = hashlib.sha256()
    with store.engine.connect() as connection:
        for table in persistence_models.metadata.sorted_tables:
            order = list(table.primary_key.columns) or list(table.c)
            for row in connection.execute(select(table).order_by(*order)).mappings():
                digest.update(table.name.encode())
                digest.update(json.dumps(dict(row), sort_keys=True, default=str).encode())
    return digest.hexdigest()


def _is_exact_alignment_preview(method, url, expected_path):
    parts = urlsplit(url)
    return (method.upper() == "POST" and parts.path == expected_path and
            not parts.query and not parts.fragment)


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class JobActions193BrowserTests(unittest.TestCase):
    def test_blacklist_is_profile_scoped_for_same_persisted_job_after_reload(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-job-actions-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'job-actions.db').as_posix()}")
            sock = None
            server = None
            thread = None
            thread_started = False
            external_requests = []
            unexpected_mutations = []
            alignment_preview_guard = []
            original_navigation_requests = []
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(deepcopy(PROFILE))
                store.save_profile({
                    **deepcopy(PROFILE),
                    "id": "other",
                    "name": "Other Synthetic Applicant",
                    "email": "other@example.invalid",
                })
                job = capture_manual_job(store, {
                    "request_id": "job-actions-profile-scope",
                    "title": "Synthetic Profile-Scoped Role",
                    "company": "Synthetic Profile-Scoped Employer",
                    "description": "Fictional systems role for profile-scoped action validation.",
                    "reference_url": "https://jobs.example.test/profile-scoped-role",
                    "application_url": "https://apply.example.test/profile-scoped-role",
                    "profile_id": "fixture",
                    "source_details": {"synthetic": True},
                })["job"]
                expected_original_url = "https://jobs.example.test/profile-scoped-role"
                expected_application_url = "https://apply.example.test/profile-scoped-role"
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                origin_parts = urlsplit(origin)
                company_path_segment = quote(job["company_id"], safe="~!*'()-._")
                expected_preference_path = (
                    f"/profiles/fixture/company-preferences/{company_path_segment}")
                expected_tracking_path = (
                    f"/profiles/fixture/jobs/{job['id']}/tracking")
                # The job page auto-previews alignment for the active profile, both before
                # and after the profile switch. Admit only these two exact routes, bound to
                # the one synthetic job, and no other profile, job, or query.
                expected_alignment_paths = tuple(
                    f"/profiles/{profile}/jobs/{job['id']}/resume-alignment-preview"
                    for profile in ("fixture", "other"))
                app = create_app(store, "http://127.0.0.1:1", root,
                                 "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
                server = uvicorn.Server(uvicorn.Config(
                    app, log_level="error", timeout_graceful_shutdown=10))
                thread = threading.Thread(
                    target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                thread.start()
                thread_started = True
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated job-actions API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = None
                    try:
                        context = browser.new_context()
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture')")
                        negative_probe_request_ids = set()

                        def safe_local_requests(route):
                            request = route.request
                            request_parts = urlsplit(request.url)
                            if (request_parts.scheme != origin_parts.scheme or
                                    request_parts.netloc != origin_parts.netloc):
                                if request.url == expected_original_url:
                                    original_navigation_requests.append({
                                        "method": request.method,
                                        "url": request.url,
                                        "referer": request.headers.get("referer"),
                                    })
                                    route.abort()
                                    return
                                external_requests.append(request.url)
                                route.abort()
                                return

                            if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
                                if any(_is_exact_alignment_preview(
                                        request.method, request.url, path)
                                       for path in expected_alignment_paths):
                                    # Read-only resume-alignment preview: admit only the two exact
                                    # routes for this job, and prove per request that persisted
                                    # state is unchanged across the fetch.
                                    before_preview = _content_digest(store)
                                    response = route.fetch(max_redirects=0)
                                    response_body = response.body()
                                    after_preview = _content_digest(store)
                                    alignment_preview_guard.append({
                                        "status": response.status,
                                        "read_only": response.status == 200 and
                                        json.loads(response_body).get("read_only") is True,
                                        "unchanged": before_preview == after_preview,
                                    })
                                    route.fulfill(status=response.status,
                                                  headers=response.headers,
                                                  body=response_body)
                                    return
                                try:
                                    payload = json.loads(request.post_data or "")
                                except (TypeError, ValueError):
                                    payload = None
                                allowed_preference_write = (
                                    request.method == "PUT" and
                                    request_parts.path == expected_preference_path and
                                    not request_parts.query and
                                    not request_parts.fragment and
                                    isinstance(payload, dict) and
                                    set(payload) == {"status", "request_id", "job_id"} and
                                    payload.get("status") == "BLACKLISTED" and
                                    payload.get("job_id") == job["id"] and
                                    isinstance(payload.get("request_id"), str) and
                                    bool(payload["request_id"].strip()) and
                                    payload["request_id"] == payload["request_id"].strip()
                                )
                                allowed_job_view = (
                                    request.method == "POST" and
                                    request_parts.path in {
                                        f"/profiles/{profile}/jobs/{job['id']}/view"
                                        for profile in ("fixture", "other")
                                    } and
                                    not request_parts.query and
                                    not request_parts.fragment and
                                    not request.post_data
                                )
                                allowed_conflict_probe = (
                                    request.method == "PUT" and
                                    request_parts.path == expected_preference_path and
                                    not request_parts.query and
                                    not request_parts.fragment and
                                    isinstance(payload, dict) and
                                    set(payload) == {"status", "request_id"} and
                                    payload.get("request_id") in negative_probe_request_ids
                                )
                                allowed_disposition_write = (
                                    request.method == "PUT" and
                                    request_parts.path == expected_tracking_path + "/disposition" and
                                    not request_parts.query and not request_parts.fragment and
                                    isinstance(payload, dict) and
                                    set(payload) == {"disposition", "request_id"} and
                                    payload.get("disposition") in {
                                        "SAVED", "ACTIVE", "HIDDEN", "NOT_INTERESTED"} and
                                    isinstance(payload.get("request_id"), str) and
                                    bool(payload["request_id"].strip()) and
                                    payload["request_id"] == payload["request_id"].strip()
                                )
                                allowed_job_note = (
                                    request.method == "POST" and
                                    request_parts.path == expected_tracking_path + "/notes" and
                                    not request_parts.query and not request_parts.fragment and
                                    isinstance(payload, dict) and
                                    set(payload) == {"text", "request_id"} and
                                    payload.get("text") == "Review the stated on-call rotation." and
                                    isinstance(payload.get("request_id"), str) and
                                    bool(payload["request_id"].strip()) and
                                    payload["request_id"] == payload["request_id"].strip()
                                )
                                if not (allowed_preference_write or allowed_job_view or
                                        allowed_conflict_probe or allowed_disposition_write or
                                        allowed_job_note):
                                    unexpected_mutations.append(
                                        (request.method, request.url))
                                    route.abort()
                                    return
                            route.continue_()

                        context.route("**/*", safe_local_requests)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.get_by_label(
                            "Active profile", exact=True)).to_have_value("fixture")
                        card = page.locator(".job-list .job-card").filter(
                            has_text="Synthetic Profile-Scoped Role")
                        expect(card).to_have_count(1)
                        card.click()

                        original_link = page.get_by_role(
                            "link", name=re.compile(r"^Open Original"))
                        application_link = page.get_by_role(
                            "link", name=re.compile(r"^Open saved application link"))
                        expect(original_link).to_have_count(1)
                        expect(application_link).to_have_count(1)
                        self.assertEqual(
                            original_link.get_attribute("href"), expected_original_url)
                        self.assertEqual(
                            application_link.get_attribute("href"), expected_application_url)
                        self.assertNotEqual(
                            original_link.get_attribute("href"),
                            application_link.get_attribute("href"))
                        self.assertEqual(original_link.get_attribute("target"), "_blank")
                        self.assertIn(
                            "noreferrer", (original_link.get_attribute("rel") or "").split())

                        activity_before_original_open = _persisted_application_activity(store)
                        with page.expect_popup() as original_popup:
                            original_link.click()
                        original_popup.value.close()
                        self.assertEqual(original_navigation_requests, [{
                            "method": "GET",
                            "url": expected_original_url,
                            "referer": None,
                        }])
                        self.assertEqual(
                            _persisted_application_activity(store),
                            activity_before_original_open,
                            "Opening the source posting changed applications, attempts, or operations")
                        self.assertEqual(external_requests, [])
                        self.assertEqual(unexpected_mutations, [])

                        preference = page.get_by_role(
                            "region", name="Company preference", exact=True)
                        expect(preference).to_contain_text(
                            "No explicit choice has been saved; the current default is neutral.")
                        preference.get_by_role(
                            "radio", name=re.compile("Avoid this company")).check()
                        activity_before = _persisted_application_activity(store)
                        with page.expect_response(lambda response:
                                response.request.method == "PUT" and
                                urlsplit(response.url).path == expected_preference_path) as saved:
                            preference.get_by_role(
                                "button", name="Save company preference", exact=True).click()
                        self.assertEqual(saved.value.status, 200, saved.value.text())
                        payload = json.loads(saved.value.request.post_data or "{}")
                        self.assertEqual(set(payload), {"status", "request_id", "job_id"})
                        self.assertEqual(payload["status"], "BLACKLISTED")
                        self.assertEqual(payload["job_id"], job["id"])
                        self.assertTrue(payload["request_id"].strip())
                        expect(preference).to_contain_text("Preference saved and read back")

                        negative_probe_request_ids.add(payload["request_id"])
                        conflict = page.request.put(
                            origin + expected_preference_path,
                            data={"status": "PREFERRED",
                                  "request_id": payload["request_id"]})
                        self.assertEqual(conflict.status, 409, conflict.text())
                        self.assertEqual(
                            conflict.json()["detail"]["code"],
                            "COMPANY_PREFERENCE_REQUEST_CONFLICT")
                        replayed = page.request.get(origin + expected_preference_path)
                        self.assertEqual(replayed.status, 200, replayed.text())
                        self.assertEqual(replayed.json()["status"], "BLACKLISTED")

                        page.reload(wait_until="domcontentloaded")
                        expect(page.locator(".job-list .job-card").filter(
                            has_text="Synthetic Profile-Scoped Role")).to_have_count(0)
                        page.get_by_label(
                            "Show hidden and not interested", exact=True).check()
                        page.get_by_label("Show blacklisted companies", exact=True).check()
                        card = page.locator(".job-list .job-card").filter(
                            has_text="Synthetic Profile-Scoped Role")
                        expect(card).to_have_count(1)
                        card.click()
                        preference = page.get_by_role(
                            "region", name="Company preference", exact=True)
                        expect(preference).to_contain_text("Saved preference: BLACKLISTED")

                        page.get_by_label("Active profile", exact=True).select_option("other")
                        expect(page.get_by_label(
                            "Active profile", exact=True)).to_have_value("other")
                        other_card = page.locator(".job-list .job-card").filter(
                            has_text="Synthetic Profile-Scoped Role")
                        expect(other_card).to_have_count(1)
                        other_card.click()
                        other_preference = page.get_by_role(
                            "region", name="Company preference", exact=True)
                        expect(other_preference).to_contain_text(
                            "No explicit choice has been saved; the current default is neutral.")

                        fixture_readback = page.request.get(
                            origin + f"/profiles/fixture/company-preferences/{job['company_id']}")
                        other_readback = page.request.get(
                            origin + f"/profiles/other/company-preferences/{job['company_id']}")
                        self.assertEqual(fixture_readback.status, 200, fixture_readback.text())
                        self.assertEqual(other_readback.status, 200, other_readback.text())
                        self.assertEqual(fixture_readback.json()["status"], "BLACKLISTED")
                        self.assertEqual(other_readback.json()["status"], "NEUTRAL")
                        self.assertEqual(
                            _persisted_application_activity(store), activity_before,
                            "Company preference action changed applications, attempts, or operations")
                        self.assertEqual(external_requests, [])
                        self.assertEqual(unexpected_mutations, [])
                        self.assertTrue(alignment_preview_guard,
                                        "resume-alignment preview was never admitted")
                        for guard in alignment_preview_guard:
                            self.assertEqual(guard["status"], 200)
                            self.assertTrue(guard["read_only"])
                            self.assertTrue(guard["unchanged"],
                                            f"resume-alignment preview changed persisted state: {guard}")

                        page.get_by_label("Active profile", exact=True).select_option("fixture")
                        expect(page.get_by_label(
                            "Active profile", exact=True)).to_have_value("fixture")
                        page.get_by_label(
                            "Show hidden and not interested", exact=True).check()
                        page.get_by_label("Show blacklisted companies", exact=True).check()
                        fixture_card = page.locator(".job-list .job-card").filter(
                            has_text="Synthetic Profile-Scoped Role")
                        expect(fixture_card).to_have_count(1)
                        fixture_card.click()
                        tracking = page.get_by_role("region", name="Job tracking", exact=True)
                        tracking.get_by_role("button", name="Save job", exact=True).click()
                        expect(tracking).to_contain_text("Current status: SAVED")
                        tracking.get_by_role("button", name="Hide job", exact=True).click()
                        expect(tracking).to_contain_text("Current status: HIDDEN")
                        tracking.get_by_role("button", name="Restore hidden job", exact=True).click()
                        expect(tracking).to_contain_text("Current status: ACTIVE")
                        tracking.get_by_role(
                            "button", name="Not interested", exact=True).click()
                        expect(tracking).to_contain_text("Current status: NOT_INTERESTED")
                        note = "Review the stated on-call rotation."
                        tracking.get_by_role("textbox", name="Job note", exact=True).fill(note)
                        with page.expect_response(lambda response:
                                response.request.method == "POST" and
                                urlsplit(response.url).path == expected_tracking_path + "/notes") as saved_note:
                            tracking.get_by_role("button", name="Add note", exact=True).click()
                        self.assertEqual(saved_note.value.status, 201, saved_note.value.text())
                        expect(tracking).to_contain_text(note)
                        tracking_readback = page.request.get(origin + expected_tracking_path)
                        self.assertEqual(tracking_readback.status, 200, tracking_readback.text())
                        self.assertEqual(tracking_readback.json()["disposition"], "NOT_INTERESTED")
                        self.assertEqual(tracking_readback.json()["notes"][0]["text"], note)

                        page.get_by_label("Active profile", exact=True).select_option("other")
                        expect(page.get_by_label(
                            "Active profile", exact=True)).to_have_value("other")
                        other_card = page.locator(".job-list .job-card").filter(
                            has_text="Synthetic Profile-Scoped Role")
                        expect(other_card).to_have_count(1)
                        other_card.click()
                        other_tracking = page.get_by_role(
                            "region", name="Job tracking", exact=True)
                        expect(other_tracking).to_contain_text("Current status: ACTIVE")
                        expect(other_tracking).to_contain_text("No status changes or notes yet.")
                        self.assertEqual(external_requests, [])
                        self.assertEqual(unexpected_mutations, [])
                    finally:
                        try:
                            if context is not None:
                                context.close()
                        finally:
                            browser.close()
            finally:
                try:
                    if server is not None:
                        server.should_exit = True
                    if thread_started:
                        thread.join(timeout=5)
                        self.assertFalse(
                            thread.is_alive(),
                            "Isolated job-actions API thread did not exit within five seconds")
                finally:
                    try:
                        if sock is not None:
                            sock.close()
                    finally:
                        store.engine.dispose()


class JobActions193AlignmentGuardNegativeControls(unittest.TestCase):
    """Synthetic negative controls proving the alignment-preview guard is not vacuous."""

    FIXTURE = "/profiles/fixture/jobs/job-a/resume-alignment-preview"
    OTHER = "/profiles/other/jobs/job-a/resume-alignment-preview"

    def _admitted(self, method, url):
        return any(_is_exact_alignment_preview(method, url, path)
                   for path in (self.FIXTURE, self.OTHER))

    def test_only_the_two_exact_post_routes_for_the_job_are_admitted(self):
        base = "http://127.0.0.1:1"
        self.assertTrue(self._admitted("POST", base + self.FIXTURE))
        self.assertTrue(self._admitted("post", base + self.OTHER))
        for url, method in [
            (base + "/profiles/fixture/jobs/job-b/resume-alignment-preview", "POST"),
            (base + "/profiles/third/jobs/job-a/resume-alignment-preview", "POST"),
            (base + "/profiles/fixture/jobs/job-a/view", "POST"),
            (base + "/profiles/fixture/company-preferences/c-1", "PUT"),
            (base + self.FIXTURE + "/extra", "POST"),
            (base + self.FIXTURE + "?x=1", "POST"),
            (base + self.OTHER + "#frag", "POST"),
            (base + self.FIXTURE, "PUT"),
            (base + self.FIXTURE, "GET"),
        ]:
            with self.subTest(url=url, method=method):
                self.assertFalse(self._admitted(method, url))

    def test_persisted_content_change_alters_the_digest(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-alignment-digest-") as directory:
            store = Store(f"sqlite:///{(Path(directory) / 'digest.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(deepcopy(PROFILE))
                before = _content_digest(store)
                self.assertEqual(before, _content_digest(store))
                store.save_profile({**deepcopy(PROFILE), "name": "Changed Synthetic Name"})
                self.assertNotEqual(before, _content_digest(store))
            finally:
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
