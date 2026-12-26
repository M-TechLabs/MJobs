"""Connected browser witness for issue #465 mounted kit artifact downloads.

Runs the built web UI and real local API on an isolated temporary SQLite
database with synthetic records, a loopback-only mock route and headless
Chromium. It verifies unavailable artifacts expose no download controls or
requests, available bound artifacts download with exact manifest SHA-256,
MIME and bytes through the one-click UI, and submission/sending remain absent.
"""
import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.documents.generate import prepare as real_prepare
from services.tracking.applications import set_application_pipeline_status
from sqlalchemy import select
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
JOB_ID = "kit-465-download-job"
COMPANY_ID = "kit-465-download-company"
ROUTE_ID = "kit-465-download-route"
APPLICATION_ID = identity(JOB_ID, PROFILE_ID)
TITLE = "Synthetic Kit Download Engineer"
SENSITIVE_ANSWER = "PRIVATE_SYNTHETIC_DOWNLOAD_ANSWER"
ANSWERS = [
    {"question": "Do you have a disability?", "text": SENSITIVE_ANSWER, "reviewed": True},
    {"question": "Preferred working language?", "text": "English fixture", "reviewed": True},
]
LABELS = {
    "tailored_resume": "Tailored resume",
    "cover_letter": "Cover letter",
    "draft_answers": "Draft answers",
    "follow_up": "Follow-up draft",
}
FORMATS = {
    "tailored_resume": ["pdf", "docx", "txt"],
    "cover_letter": ["pdf", "docx", "txt"],
    "draft_answers": ["txt"],
    "follow_up": ["txt"],
}
MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
}


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class ApplicationKitDownload465BrowserTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory(
            prefix="mjobs-application-kit-downloads-465-")
        self.root = Path(self._directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["id"] = PROFILE_ID
        profile["name"] = "Synthetic Kit Applicant"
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
                "requisition": "kit-465-downloads",
                "title": TITLE,
                "description": "Responsibilities: Build and maintain Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": ROUTE_ID,
                "job_id": JOB_ID,
                "company_id": COMPANY_ID,
                "provider": "mock-ats",
                "tenant": "kit-465-downloads",
                "requisition": "kit-465-downloads",
                "url": "http://127.0.0.1:1/jobs/kit-465-downloads",
            })
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID,
                job_id=JOB_ID,
                route_id=ROUTE_ID,
                profile_id=PROFILE_ID,
                profile_version=self.version,
                state="PREPARED",
                target="MOCK",
                fact_ids=[],
                trace=[],
                created_at="2026-12-26T00:00:00Z",
            ))
        verify_job_company(self.store, {
            "id": JOB_ID,
            "company_id": COMPANY_ID,
            "company": "Synthetic Kit Systems",
        })
        set_application_pipeline_status(
            self.store, PROFILE_ID, APPLICATION_ID, "APPLIED", "kit-download-status")

    def tearDown(self):
        self.store.engine.dispose()
        self._directory.cleanup()

    def _open_application(self, page, origin):
        page.goto(origin, wait_until="domcontentloaded")
        page.get_by_role(
            "navigation", name="Main navigation"
        ).get_by_role("button", name="Applications").click()
        card = page.locator(
            ".application-pipeline .job-card"
        ).filter(has_text=TITLE)
        expect(card).to_be_visible()
        card.click()
        region = page.get_by_role(
            "region", name="Application kit review", exact=True)
        expect(region).to_be_visible()
        return region

    def _page_json(self, page, origin, path, payload):
        result = page.evaluate(
            """async ({path, payload}) => {
                const response = await fetch(path, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(payload),
                });
                return {status: response.status, body: await response.text()};
            }""",
            {"path": origin + path, "payload": payload},
        )
        self.assertEqual(result["status"], 200, result["body"])
        return json.loads(result["body"])

    def _click_download(self, page, region, button_name, filename):
        with page.expect_download() as observed:
            region.get_by_role(
                "button", name=button_name, exact=True).click()
        download = observed.value
        self.assertIsNone(download.failure())
        self.assertEqual(download.suggested_filename, filename)
        return Path(download.path()).read_bytes()

    def _expected_filename(self, manifest, name, fmt):
        artifact = manifest["artifacts"][name]
        if name == "tailored_resume":
            return f"resume-v{artifact['version']}.{fmt}"
        if name == "cover_letter":
            return f"cover-letter-v{artifact['version']}.{fmt}"
        if name == "draft_answers":
            return f"application-answer-export-v{artifact['version']}.{fmt}"
        return f"follow-up-kit-v{manifest['manifest_version']}.txt"

    def test_unavailable_artifacts_have_no_downloads_and_available_bytes_match_manifest(self):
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
            responses = []
            page_errors = []
            base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
            manifest_path = base + "/application-kit-manifest"
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(
                        accept_downloads=True,
                        viewport={"width": 1440, "height": 900},
                    )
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
                            local_requests.append(
                                (request.method, request.url, request.post_data))
                            route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.on("pageerror",
                                lambda error: page_errors.append(str(error)))
                        page.on("response", lambda response: responses.append({
                            "url": response.url,
                            "status": response.status,
                            "content_type": response.headers.get("content-type", ""),
                            "request_method": response.request.method,
                        }))
                        region = self._open_application(page, origin)

                        with page.expect_response(
                            lambda response: response.url.endswith(manifest_path)
                            and response.request.method == "POST"
                        ) as first_response_info:
                            region.get_by_role(
                                "button", name="Prepare kit for review", exact=True).click()
                        first_response = first_response_info.value
                        self.assertFalse(first_response.request.post_data)
                        first = first_response.json()
                        self.assertEqual(first["manifest_version"], 1)
                        for name in ("tailored_resume", "cover_letter", "draft_answers"):
                            self.assertEqual(first["artifacts"][name]["state"], "missing")
                            self.assertNotIn("sha256", first["artifacts"][name])
                        self.assertEqual(
                            first["artifacts"]["follow_up"]["state"], "review_required")
                        self.assertIn(
                            "pending_fact", first["artifacts"]["follow_up"]["states"])
                        expect(region).to_contain_text("Not prepared yet (missing)")
                        expect(region).to_contain_text("Pending fact approval")
                        expect(region).to_contain_text(
                            "Submission and sending are not authorized from this review.")
                        self.assertEqual(
                            region.get_by_role("button").all_inner_texts(),
                            ["Prepare kit for review", "Download Follow-up draft TXT",
                             "Download kit manifest"],
                        )
                        self.assertEqual(
                            region.get_by_role(
                                "button",
                                name=re.compile("submit|send|apply", re.IGNORECASE),
                            ).count(),
                            0,
                        )
                        # No artifact byte request is made while artifacts are missing.
                        self.assertFalse(any(
                            "/documents/" in urlsplit(url).path
                            or urlsplit(url).path.endswith("/follow-up")
                            for _, url, _ in local_requests
                        ))
                        phase = len(local_requests)
                        follow_bytes = self._click_download(
                            page, region, "Download Follow-up draft TXT",
                            self._expected_filename(first, "follow_up", "txt"),
                        )
                        self.assertEqual(
                            hashlib.sha256(follow_bytes).hexdigest(),
                            first["artifacts"]["follow_up"]["sha256"]["txt"],
                        )
                        self.assertIn(
                            f"I applied for the {TITLE} position".encode(), follow_bytes)
                        phase_requests = local_requests[phase:]
                        self.assertTrue(any(
                            method == "GET" and urlsplit(url).path
                            == f"{base}/application-kit-manifests/1/follow-up"
                            for method, url, _ in phase_requests
                        ))
                        self.assertFalse(any(
                            "/documents/" in urlsplit(url).path
                            for _, url, _ in phase_requests
                        ))
                        self.assertTrue(any(
                            "/application-kit-manifests/1/follow-up" in item["url"]
                            and item["status"] == 200
                            and item["content_type"].split(";", 1)[0].strip()
                            == "text/plain"
                            for item in responses
                        ))

                        failed_once = {"remaining": 1}

                        def flaky_prepare(*args, **kwargs):
                            if failed_once["remaining"]:
                                failed_once["remaining"] -= 1
                                raise OSError("synthetic browser document failure")
                            return real_prepare(*args, **kwargs)

                        with patch("services.documents.generate.prepare",
                                   side_effect=flaky_prepare):
                            partial = self._page_json(
                                page, origin, manifest_path,
                                {"generate": True, "answers": ANSWERS})
                        self.assertEqual(partial["manifest_version"], 2)
                        for name in ("tailored_resume", "cover_letter"):
                            self.assertEqual(partial["artifacts"][name]["state"], "missing")
                            self.assertEqual(
                                partial["artifacts"][name]["states"],
                                ["generation_failed"],
                            )
                        self.assertEqual(
                            partial["artifacts"]["follow_up"]["sha256"],
                            first["artifacts"]["follow_up"]["sha256"],
                        )
                        region = self._open_application(page, origin)
                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 2")
                        self.assertEqual(
                            region.get_by_role("button").all_inner_texts(),
                            ["Prepare kit for review", "Download Draft answers TXT",
                             "Download Follow-up draft TXT", "Download kit manifest"],
                        )
                        expect(region).to_contain_text("Sensitive answer review required")
                        expect(region).to_contain_text("Pending fact approval")
                        self.assertFalse(any(
                            "/documents/" in urlsplit(url).path
                            and urlsplit(url).path.split(
                                "/documents/", 1)[1].split("/", 1)[0]
                            != partial["artifacts"]["draft_answers"]["artifact_id"]
                            for _, url, _ in local_requests
                        ))
                        phase = len(local_requests)
                        draft_bytes = self._click_download(
                            page, region, "Download Draft answers TXT",
                            self._expected_filename(partial, "draft_answers", "txt"),
                        )
                        self.assertEqual(
                            hashlib.sha256(draft_bytes).hexdigest(),
                            partial["artifacts"]["draft_answers"]["sha256"]["txt"],
                        )
                        self.assertIn(SENSITIVE_ANSWER.encode(), draft_bytes)
                        partial_follow = self._click_download(
                            page, region, "Download Follow-up draft TXT",
                            self._expected_filename(partial, "follow_up", "txt"),
                        )
                        self.assertEqual(partial_follow, follow_bytes)
                        phase_requests = local_requests[phase:]
                        phase_document_paths = [
                            urlsplit(url).path for method, url, _ in phase_requests
                            if method == "GET" and (
                                "/documents/" in urlsplit(url).path
                                or "/application-kit-manifests/" in urlsplit(url).path
                                and urlsplit(url).path.endswith("/follow-up")
                            )
                        ]
                        self.assertEqual(
                            sorted(set(phase_document_paths)),
                            sorted({
                                f"/profiles/{PROFILE_ID}/documents/"
                                f"{partial['artifacts']['draft_answers']['artifact_id']}/txt",
                                f"{base}/application-kit-manifests/2/follow-up",
                            }),
                        )
                        for item in partial["artifacts"].values():
                            if item["state"] == "missing":
                                self.assertNotIn("artifact_id", item)

                        retry = self._page_json(
                            page, origin, manifest_path,
                            {"generate": True, "answers": ANSWERS})
                        self.assertEqual(retry["manifest_version"], 3)
                        region = self._open_application(page, origin)
                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 3")
                        expected_buttons = ["Prepare kit for review"]
                        for name in ("tailored_resume", "cover_letter",
                                     "draft_answers", "follow_up"):
                            for fmt in FORMATS[name]:
                                expected_buttons.append(
                                    f"Download {LABELS[name]} {fmt.upper()}")
                        expected_buttons.append("Download kit manifest")
                        self.assertEqual(
                            region.get_by_role("button").all_inner_texts(),
                            expected_buttons,
                        )
                        self.assertEqual(
                            region.get_by_role(
                                "button",
                                name=re.compile("submit|send|apply", re.IGNORECASE),
                            ).count(),
                            0,
                        )
                        expect(region).to_contain_text("Ready for your review")
                        expect(region).to_contain_text(
                            "Sensitive answer review required")
                        expect(region).to_contain_text("Unsupported artifact")
                        expect(region).to_contain_text("Pending fact approval")
                        expect(region).not_to_contain_text(SENSITIVE_ANSWER)

                        phase = len(local_requests)
                        downloaded = {}
                        for name in ("tailored_resume", "cover_letter",
                                     "draft_answers", "follow_up"):
                            artifact = retry["artifacts"][name]
                            for fmt in FORMATS[name]:
                                button = f"Download {LABELS[name]} {fmt.upper()}"
                                content = self._click_download(
                                    page, region, button,
                                    self._expected_filename(retry, name, fmt),
                                )
                                self.assertEqual(
                                    hashlib.sha256(content).hexdigest(),
                                    artifact["sha256"][fmt],
                                    (name, fmt),
                                )
                                self.assertTrue(content)
                                downloaded[(name, fmt)] = content
                                expected_url = (
                                    f"{base}/application-kit-manifests/3/follow-up"
                                    if name == "follow_up" else
                                    f"/profiles/{PROFILE_ID}/documents/"
                                    f"{artifact['artifact_id']}/{fmt}"
                                )
                                matching = [
                                    item for item in responses
                                    if item["url"].endswith(expected_url)
                                ]
                                self.assertTrue(matching, (name, fmt))
                                latest_response = matching[-1]
                                self.assertEqual(latest_response["status"], 200)
                                self.assertEqual(latest_response["request_method"], "GET")
                                self.assertEqual(
                                    latest_response["content_type"].split(";", 1)[0]
                                    .strip().lower(),
                                    MIME[fmt],
                                )
                        self.assertIn(
                            b"Python", downloaded[("tailored_resume", "txt")])
                        self.assertIn(
                            b"Engineer", downloaded[("cover_letter", "txt")])
                        self.assertIn(
                            SENSITIVE_ANSWER.encode(),
                            downloaded[("draft_answers", "txt")],
                        )
                        self.assertIn(
                            f"I applied for the {TITLE} position".encode(),
                            downloaded[("follow_up", "txt")],
                        )
                        phase_requests = local_requests[phase:]
                        phase_document_paths = [
                            urlsplit(url).path for method, url, _ in phase_requests
                            if method == "GET" and (
                                "/documents/" in urlsplit(url).path
                                or "/application-kit-manifests/" in urlsplit(url).path
                                and urlsplit(url).path.endswith("/follow-up")
                            )
                        ]
                        expected_paths = {
                            f"{base}/application-kit-manifests/3/follow-up",
                        }
                        for name in ("tailored_resume", "cover_letter",
                                     "draft_answers"):
                            artifact = retry["artifacts"][name]
                            for fmt in FORMATS[name]:
                                expected_paths.add(
                                    f"/profiles/{PROFILE_ID}/documents/"
                                    f"{artifact['artifact_id']}/{fmt}")
                        self.assertEqual(set(phase_document_paths), expected_paths)
                        self.assertEqual(
                            len(phase_document_paths), len(expected_paths))
                        self.assertTrue(all(
                            method == "GET" for method, _, _ in phase_requests
                        ))

                        self.assertEqual(external_requests, [])
                        self.assertEqual(page_errors, [])
                        writes = [
                            (method, urlsplit(url).path, body)
                            for method, url, body in local_requests
                            if method not in {"GET", "HEAD"}
                        ]
                        self.assertEqual(
                            [(method, path) for method, path, _ in writes],
                            [("POST", manifest_path)] * 3,
                        )
                        self.assertFalse(writes[0][2])
                        self.assertIn('"generate":true', writes[1][2].replace(" ", ""))
                        self.assertFalse(any(
                            re.search(r"/(submit|send|apply)(?:/|$|\?)",
                                      urlsplit(url).path, re.IGNORECASE)
                            for _, url, _ in local_requests
                        ))
                        self.assertFalse(any(
                            urlsplit(url).netloc != origin_netloc
                            for _, url, _ in local_requests
                        ))
                    finally:
                        context.close()
                finally:
                    browser.close()

            with self.store.engine.connect() as connection:
                application = connection.execute(select(m.applications).where(
                    m.applications.c.id == APPLICATION_ID)).mappings().one()
                self.assertEqual(application["state"], "PREPARED")
                self.assertIsNone(application["submitted_at"])
                operations = connection.execute(select(m.operations).where(
                    m.operations.c.entity_id == APPLICATION_ID)).all()
                self.assertEqual(operations, [])
                rows = connection.execute(select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == APPLICATION_ID,
                ).order_by(m.application_kit_manifests.c.manifest_version)).mappings().all()
                self.assertEqual(
                    [row["manifest_version"] for row in rows], [1, 2, 3])
        finally:
            server.should_exit = True
            if thread.ident is not None:
                thread.join(timeout=5)
            sock.close()
            self.assertFalse(thread.is_alive(),
                             "Application kit isolated API did not stop")


if __name__ == "__main__":
    unittest.main()
