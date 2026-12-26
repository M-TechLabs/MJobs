"""Connected Chromium witness for the #465 Application Kit prepare/review/download flow.

Uses the normal create_app factory, an isolated temporary SQLite database and
headless Chromium on a loopback socket only. Exercises one-click persisted
preparation, pending-fact/unsupported/missing/sensitive review states,
download of the exact persisted manifest JSON, idempotent retry and a new
immutable version after the job snapshot changes. Submission and sending
remain OFF and are asserted to be absent from both the UI and the network.
"""
from copy import deepcopy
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
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.kit_manifest import (
    build_application_kit_manifest_for_application,
)
from sqlalchemy import select
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
JOB_ID = "kit-465-job"
APPLICATION_ID = "kit-465-app"
COMPANY_ID = "kit-465-company"
ROUTE_ID = "kit-465-route"
SCREENSHOT_ENV = "MJOBS_465_SCREENSHOT_DIR"
ANSWER_TEXT_CANARY = "PRIVATE_SYNTHETIC_ANSWER_TEXT_CANARY"
FACT_TEXT_CANARY = "PRIVATE_SYNTHETIC_FACT_TEXT_CANARY"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class ApplicationKitManifest465BrowserTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory(
            prefix="mjobs-application-kit-465-")
        self.root = Path(self._directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["id"] = PROFILE_ID
        profile["name"] = "Synthetic Kit Applicant"
        profile["facts"] = [
            dict(PROFILE["facts"][0]),
            dict(PROFILE["facts"][1]),
            {
                "id": "pending-fact",
                "text": f"{FACT_TEXT_CANARY} unapproved synthetic achievement",
                "kind": "accomplishment",
                "source": "Synthetic kit fixture",
                "verified": True,
                "user_approved": False,
                "confidence": 60,
            },
        ]
        self.store.save_profile(profile)
        self.version = self.store.profile(PROFILE_ID)["version"]
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": COMPANY_ID,
                "name": "Synthetic Kit Systems",
                "domain": "kit.example.test",
            })
            upsert(connection, m.jobs, {
                "id": JOB_ID,
                "company_id": COMPANY_ID,
                "requisition": "kit-465",
                "title": "Synthetic Kit Review Engineer",
                "description": "Synthetic role for a reviewable application kit.",
                "skills": ["Python", "SQL"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": ROUTE_ID,
                "job_id": JOB_ID,
                "company_id": COMPANY_ID,
                "provider": "fixture",
                "tenant": "kit-465",
                "requisition": "kit-465",
                "url": "https://jobs.example.test/kit-465",
            })
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID,
                job_id=JOB_ID,
                route_id=ROUTE_ID,
                profile_id=PROFILE_ID,
                profile_version=self.version,
                state="PREPARED",
                target="REAL",
                fact_ids=["python", "sql"],
                trace=[],
                document_version=1,
                created_at="2026-12-24T00:00:00Z",
            ))
        self.job_fingerprint = build_application_kit_manifest_for_application(
            self.store, PROFILE_ID, APPLICATION_ID,
        )["job"]["fingerprint"]
        self._insert_documents()

    def tearDown(self):
        self.store.engine.dispose()
        self._directory.cleanup()

    def _insert_documents(self):
        with self.store.engine.begin() as connection:
            for kind in ("resume", "cover-letter"):
                fact_ids = (["python", "pending-fact"] if kind == "resume"
                            else ["python", "sql"])
                connection.execute(m.documents.insert().values(
                    id=f"kit-465-{kind}",
                    application_id=APPLICATION_ID,
                    kind=kind,
                    version=1,
                    profile_version=self.version,
                    files={},
                    fact_ids=fact_ids,
                    sha256={},
                    template="synthetic-kit-template",
                    created_at="2026-12-24T00:00:00Z",
                    generation_context={"job_fingerprint": self.job_fingerprint},
                ))
            connection.execute(m.documents.insert().values(
                id="kit-465-answers",
                application_id=APPLICATION_ID,
                kind="application-answer-export",
                version=1,
                profile_version=self.version,
                files={"txt": "answers/kit-465.txt"},
                fact_ids=[],
                sha256={"txt": "0" * 64},
                template="reviewed-application-answers-v1",
                created_at="2026-12-24T00:00:00Z",
                generation_context={
                    "mode": "REVIEWED_APPLICATION_ANSWERS",
                    "items": [{
                        "question": "Do you have a disability?",
                        "answer_id": None,
                        "answer_mode": "USER_ENTERED",
                        "source": "Entered",
                        "answer_text": ANSWER_TEXT_CANARY,
                    }],
                },
            ))

    def _kit_rows(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == APPLICATION_ID,
                ).order_by(m.application_kit_manifests.c.manifest_version)
            ).mappings()]

    def _capture(self, page, region, name):
        directory = os.environ.get(SCREENSHOT_ENV)
        if not directory:
            return
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        if "mobile" in name:
            page.evaluate(
                """element => {
                    const top = element.getBoundingClientRect().top + window.scrollY;
                    window.scrollTo(0, Math.max(0, top - 200));
                }""",
                region.element_handle(),
            )
            page.wait_for_timeout(100)
            page.screenshot(path=str(target / f"{name}.png"), full_page=False)
        else:
            region.scroll_into_view_if_needed()
            page.wait_for_timeout(80)
            region.screenshot(path=str(target / f"{name}.png"))

    def _capture_states(self, page, region, prefix):
        if not os.environ.get(SCREENSHOT_ENV):
            return
        original = page.viewport_size
        try:
            for state_name, width, height, theme in (
                ("light-desktop", 1440, 900, "light"),
                ("dark-desktop", 1440, 900, "dark"),
                ("light-mobile", 390, 1100, "light"),
                ("dark-mobile", 390, 1100, "dark"),
            ):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate(
                    "t => document.documentElement.setAttribute('data-theme', t)",
                    theme,
                )
                page.wait_for_timeout(120)
                self._capture(page, region, f"{prefix}-{state_name}")
        finally:
            page.set_viewport_size(original)
            page.evaluate(
                "() => document.documentElement.setAttribute('data-theme', 'light')")

    def _download_manifest(self, page, region, expected_filename):
        with page.expect_download() as observed:
            region.get_by_role(
                "button", name="Download kit manifest", exact=True).click()
        download = observed.value
        self.assertIsNone(download.failure())
        self.assertEqual(download.suggested_filename, expected_filename)
        text = Path(download.path()).read_text(encoding="utf-8")
        return text, json.loads(text)

    def test_prepare_review_download_versions_and_submission_gates(self):
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", timeout_graceful_shutdown=3))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Application kit isolated API did not start")
                time.sleep(0.02)

            local_requests = []
            external_requests = []
            page_errors = []
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(
                        accept_downloads=True, viewport={"width": 1440, "height": 900})
                    try:
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture');")
                        origin_netloc = urlsplit(origin).netloc

                        def local_only(route):
                            request = route.request
                            parsed = urlsplit(request.url)
                            if parsed.scheme in {"blob", "data"}:
                                route.continue_()
                                return
                            if parsed.netloc != origin_netloc:
                                external_requests.append(
                                    (request.method, parsed.netloc, parsed.path))
                                route.abort()
                                return
                            local_requests.append((request.method, request.url))
                            route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.on("pageerror",
                                lambda error: page_errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        page.get_by_role(
                            "navigation", name="Main navigation"
                        ).get_by_role("button", name="Applications").click()
                        card = page.locator(
                            ".application-pipeline .job-card"
                        ).filter(has_text="Synthetic Kit Review Engineer")
                        expect(card).to_be_visible()
                        card.click()

                        region = page.get_by_role(
                            "region", name="Application kit review", exact=True)
                        expect(region).to_be_visible()
                        prepare_button = region.get_by_role(
                            "button", name="Prepare kit for review", exact=True)
                        expect(prepare_button).to_be_enabled()
                        expect(region).to_contain_text(
                            "never generates documents, sends anything or submits an application")
                        expect(region).not_to_contain_text("Saved kit version")
                        self.assertEqual(
                            region.get_by_role(
                                "button",
                                name=re.compile("submit|send|apply", re.IGNORECASE),
                            ).count(),
                            0,
                        )
                        self._capture(
                            page, region, "before-prepare-light-desktop")
                        self.assertEqual(
                            page.get_by_role("status", name="Application state").get_attribute(
                                "data-application-state"
                            ),
                            "PREPARED",
                        )

                        with page.expect_response(
                            lambda response: response.url.endswith(
                                f"/profiles/{PROFILE_ID}/applications/"
                                f"{APPLICATION_ID}/application-kit-manifest")
                            and response.request.method == "POST"
                        ) as first_response_info:
                            prepare_button.click()
                        first_response = first_response_info.value
                        self.assertEqual(first_response.status, 200)
                        first = first_response.json()
                        self.assertEqual(first["manifest_version"], 1)
                        self.assertEqual(first["application_id"], APPLICATION_ID)
                        self.assertEqual(first["mode"], "PREPARATION_ONLY")
                        self.assertIs(first["submission_authorized"], False)
                        self.assertIs(first["send_authorized"], False)
                        self.assertIs(first["review_required"], True)
                        self.assertEqual(
                            first["artifacts"]["tailored_resume"]["state"],
                            "review_required",
                        )
                        self.assertIn(
                            "pending_fact",
                            first["artifacts"]["tailored_resume"]["states"],
                        )
                        self.assertEqual(
                            first["artifacts"]["cover_letter"]["state"], "ready")
                        self.assertIs(
                            first["artifacts"]["cover_letter"]["review_required"], False)
                        answers = first["artifacts"]["draft_answers"]
                        self.assertEqual(answers["state"], "review_required")
                        self.assertIn("sensitive_review", answers["states"])
                        self.assertIn("unsupported", answers["states"])
                        self.assertTrue(answers["answers"][0]["review_required"])
                        self.assertEqual(
                            first["artifacts"]["follow_up"]["state"], "missing")

                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 1")
                        expect(region).to_contain_text(
                            "Some items need your review before use.")
                        expect(region).to_contain_text("Pending fact approval")
                        expect(region).to_contain_text("Ready for your review")
                        expect(region).to_contain_text("Unsupported artifact")
                        expect(region).to_contain_text(
                            "Sensitive answer review required")
                        expect(region).to_contain_text(
                            "Sensitive answer — review required (kit-465-answers#1)")
                        expect(region).to_contain_text("Not prepared yet (missing)")
                        expect(region).to_contain_text(
                            "Submission and sending are not authorized from this review.")
                        self.assertEqual(
                            region.get_by_role(
                                "button",
                                name=re.compile("submit|send|apply", re.IGNORECASE),
                            ).count(),
                            0,
                        )
                        self.assertEqual(region.get_by_role("button").count(), 2)
                        self.assertNotIn(ANSWER_TEXT_CANARY, region.inner_text())
                        self.assertNotIn("Do you have a disability?", region.inner_text())
                        self.assertNotIn(FACT_TEXT_CANARY, region.inner_text())
                        self._capture_states(page, region, "after-prepare-v1")

                        downloaded_text, downloaded = self._download_manifest(
                            page, region, "application-kit-manifest-v1.json")
                        self.assertEqual(downloaded, first)
                        self.assertNotIn(ANSWER_TEXT_CANARY, downloaded_text)
                        self.assertNotIn("Do you have a disability?", downloaded_text)
                        self.assertNotIn(FACT_TEXT_CANARY, downloaded_text)

                        latest = page.request.get(
                            f"{origin}/profiles/{PROFILE_ID}/applications/"
                            f"{APPLICATION_ID}/application-kit-manifests/latest")
                        version_one = page.request.get(
                            f"{origin}/profiles/{PROFILE_ID}/applications/"
                            f"{APPLICATION_ID}/application-kit-manifests/1")
                        self.assertEqual(latest.status, 200)
                        self.assertEqual(version_one.status, 200)
                        self.assertEqual(latest.json(), first)
                        self.assertEqual(version_one.json(), first)
                        self.assertEqual(len(self._kit_rows()), 1)

                        with page.expect_response(
                            lambda response: response.url.endswith(
                                f"/profiles/{PROFILE_ID}/applications/"
                                f"{APPLICATION_ID}/application-kit-manifest")
                            and response.request.method == "POST"
                        ) as repeated_response_info:
                            region.get_by_role(
                                "button", name="Prepare kit for review", exact=True
                            ).click()
                        repeated = repeated_response_info.value.json()
                        self.assertEqual(repeated["manifest_version"], 1)
                        self.assertEqual(repeated["manifest_id"], first["manifest_id"])
                        self.assertEqual(repeated["created_at"], first["created_at"])
                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 1")
                        self.assertEqual(len(self._kit_rows()), 1)

                        with self.store.engine.begin() as connection:
                            connection.execute(m.jobs.update().where(
                                m.jobs.c.id == JOB_ID,
                            ).values(title="Synthetic Kit Review Engineer Senior"))
                        with page.expect_response(
                            lambda response: response.url.endswith(
                                f"/profiles/{PROFILE_ID}/applications/"
                                f"{APPLICATION_ID}/application-kit-manifest")
                            and response.request.method == "POST"
                        ) as second_response_info:
                            region.get_by_role(
                                "button", name="Prepare kit for review", exact=True
                            ).click()
                        second_response = second_response_info.value
                        self.assertEqual(second_response.status, 200)
                        second = second_response.json()
                        self.assertEqual(second["manifest_version"], 2)
                        self.assertNotEqual(second["manifest_id"], first["manifest_id"])
                        self.assertNotEqual(
                            second["job"]["fingerprint"], first["job"]["fingerprint"])
                        self.assertIn(
                            "stale", second["artifacts"]["cover_letter"]["states"])
                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 2")
                        expect(region).to_contain_text(
                            "Stale profile or job input")
                        self._capture(
                            page, region, "after-prepare-v2-light-desktop")

                        second_text, second_downloaded = self._download_manifest(
                            page, region, "application-kit-manifest-v2.json")
                        self.assertEqual(second_downloaded, second)
                        self.assertNotIn(ANSWER_TEXT_CANARY, second_text)
                        self.assertNotIn(FACT_TEXT_CANARY, second_text)
                        self.assertEqual(
                            page.request.get(
                                f"{origin}/profiles/{PROFILE_ID}/applications/"
                                f"{APPLICATION_ID}/application-kit-manifests/1"
                            ).json(),
                            first,
                        )
                        self.assertEqual(
                            page.request.get(
                                f"{origin}/profiles/{PROFILE_ID}/applications/"
                                f"{APPLICATION_ID}/application-kit-manifests/2"
                            ).json(),
                            second,
                        )
                        self.assertEqual(
                            page.request.get(
                                f"{origin}/profiles/{PROFILE_ID}/applications/"
                                f"{APPLICATION_ID}/application-kit-manifests/latest"
                            ).json(),
                            second,
                        )
                        self.assertEqual(
                            page.get_by_role("status", name="Application state").get_attribute(
                                "data-application-state"
                            ),
                            "PREPARED",
                        )
                        self.assertEqual(external_requests, [])
                        self.assertEqual(page_errors, [])
                        writes = [
                            (method, urlsplit(url).path)
                            for method, url in local_requests
                            if method not in {"GET", "HEAD"}
                        ]
                        expected_write = (
                            "POST",
                            f"/profiles/{PROFILE_ID}/applications/"
                            f"{APPLICATION_ID}/application-kit-manifest",
                        )
                        self.assertEqual(writes, [expected_write] * 3)
                        self.assertFalse(any(
                            re.search(r"/(submit|send|apply)(?:/|$|\?)",
                                      urlsplit(url).path, re.IGNORECASE)
                            for _, url in local_requests
                        ))
                    finally:
                        context.close()
                finally:
                    browser.close()

            rows = self._kit_rows()
            self.assertEqual(
                [row["manifest_version"] for row in rows], [1, 2])
            self.assertEqual(rows[0]["manifest_id"], first["manifest_id"])
            self.assertEqual(rows[1]["manifest_id"], second["manifest_id"])
            self.assertEqual(rows[0]["manifest"], {
                key: value for key, value in first.items()
                if key not in {"application_id", "manifest_version", "created_at"}
            })
            self.assertNotIn(ANSWER_TEXT_CANARY, json.dumps(
                [row["manifest"] for row in rows]))
            self.assertNotIn("Do you have a disability?", json.dumps(
                [row["manifest"] for row in rows]))
            self.assertNotIn(FACT_TEXT_CANARY, json.dumps(
                [row["manifest"] for row in rows]))
            with self.store.engine.connect() as connection:
                audits = connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == APPLICATION_ID,
                    m.audit.c.action == "APPLICATION_KIT_PREPARED",
                ).order_by(m.audit.c.timestamp)).mappings().all()
                self.assertEqual(
                    [row["payload"]["manifest_version"] for row in audits], [1, 2])
                application = connection.execute(select(m.applications).where(
                    m.applications.c.id == APPLICATION_ID)).mappings().one()
                self.assertEqual(application["state"], "PREPARED")
                self.assertIsNone(application["submitted_at"])
                documents = connection.execute(select(m.documents).where(
                    m.documents.c.application_id == APPLICATION_ID)).all()
                self.assertEqual(len(documents), 3)
        finally:
            server.should_exit = True
            if thread.ident is not None:
                thread.join(timeout=5)
            sock.close()
            self.assertFalse(thread.is_alive(),
                             "Application kit isolated API did not stop")


if __name__ == "__main__":
    unittest.main()
