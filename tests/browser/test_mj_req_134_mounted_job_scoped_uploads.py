"""Mounted synthetic #135 proof for job-scoped document selection and upload."""
from pathlib import Path
import hashlib
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import httpx
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class MountedJobScopedUploadFixtureTests(unittest.TestCase):
    """Keep mounted selections and mock upload bytes with the correct job."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-job-scoped-uploads-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'job-scoped-uploads.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        try:
            discover(self.store, self.origin, "fixture")
            verify_discovered_jobs(self.store)
            jobs = {job["requisition"]: job for job in self.store.jobs("fixture")}
            self.job_a, self.job_b = jobs["A"], jobs["B"]
            self.app_a = prepare(self.store, self.job_a["id"], "fixture", self.root)
            self.app_b = prepare(self.store, self.job_b["id"], "fixture", self.root)
            record_mock_slot_reviews(self.store, self.app_a, self.origin)
            record_mock_slot_reviews(self.store, self.app_b, self.origin)
            with self.store.engine.connect() as connection:
                rows = [dict(row) for row in connection.execute(select(m.documents)).mappings()]
            self.documents = {}
            for application_id in (self.app_a, self.app_b):
                selected = {
                    row["kind"]: row for row in rows
                    if row["application_id"] == application_id
                    and row["kind"] in {"resume", "cover-letter"}
                }
                self.assertEqual(set(selected), {"resume", "cover-letter"})
                self.documents[application_id] = selected
            self.content_a = b"Synthetic supporting document for the Python Developer job only."
            self.content_b = b"Synthetic supporting document for the Data Engineer job only."
            self.label_a = "Synthetic support for the Python Developer job"
            self.label_b = "Synthetic support for the Data Engineer job"
        except Exception:
            self._cleanup()
            raise

    def tearDown(self):
        self._cleanup()

    def _cleanup(self):
        if getattr(self, "fixture", None) is not None:
            self.fixture.__exit__(None, None, None)
            self.fixture = None
        if getattr(self, "store", None) is not None:
            self.store.engine.dispose()
        if getattr(self, "temp", None) is not None:
            self.temp.cleanup()

    def _open_application(self, page, job):
        page.get_by_role(
            "navigation", name="Main navigation",
        ).get_by_role("button", name="Applications", exact=False).click()
        pipeline = page.get_by_role("region", name="Application pipeline")
        card = pipeline.get_by_role("button", name=job["title"], exact=False)
        expect(card).to_be_visible()
        card.click()
        panel = page.get_by_role(
            "region", name="Supporting documents for this mock application", exact=True,
        )
        expect(panel).to_be_visible()
        return panel

    def _select_and_confirm(self, page, panel, label):
        checkbox = panel.get_by_role("checkbox", name=label)
        expect(checkbox).to_be_visible()
        checkbox.check()
        panel.get_by_role(
            "button", name="Save supporting document selection", exact=True,
        ).click()
        expect(panel.get_by_role("status")).to_contain_text("saved and confirmed")

    def test_mounted_selection_and_upload_bytes_stay_with_the_correct_job(self):
        app = create_app(
            self.store, self.origin, self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + 10
        errors, external = [], []
        try:
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Mounted job-scoped upload API did not start")
                time.sleep(0.02)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context()
                    context.add_init_script(
                        "localStorage.setItem('mjobs-profile', 'fixture')"
                    )

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    page.get_by_role("button", name="Documents", exact=True).click()
                    library = page.get_by_role("region", name="Document library", exact=True)
                    for label, filename, content in (
                        (self.label_a, "support-a.txt", self.content_a),
                        (self.label_b, "support-b.txt", self.content_b),
                    ):
                        library.get_by_label("Document type").select_option("SUPPORTING_DOCUMENT")
                        library.get_by_label("Document label").fill(label)
                        library.locator('input[type="file"]').set_input_files({
                            "name": filename, "mimeType": "text/plain", "buffer": content,
                        })
                        with page.expect_response(lambda response: (
                            response.request.method == "POST"
                            and urlsplit(response.url).path == "/profiles/fixture/document-library"
                        )) as upload_response:
                            library.get_by_role("button", name="Store document", exact=True).click()
                        response = upload_response.value
                        self.assertEqual(response.status, 201)
                        record = response.json()
                        collection = library.get_by_role("region", name=f"{label} collection")
                        expect(collection.get_by_text(f"Version 1 · {filename}", exact=True)).to_be_visible()
                        link = collection.get_by_role("link", name="Download original version 1")
                        download = context.request.get(origin + link.get_attribute("href"))
                        self.assertEqual(download.status, 200)
                        self.assertEqual(download.body(), content)
                        self.assertEqual(record["sha256"], hashlib.sha256(content).hexdigest())
                        if label == self.label_a:
                            self.revision_a = record["revision_id"]
                        else:
                            self.revision_b = record["revision_id"]

                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("button", name="Documents", exact=True).click()
                    library = page.get_by_role("region", name="Document library", exact=True)
                    for label, filename in ((self.label_a, "support-a.txt"), (self.label_b, "support-b.txt")):
                        collection = library.get_by_role("region", name=f"{label} collection")
                        expect(collection.get_by_text(f"Version 1 · {filename}", exact=True)).to_be_visible()

                    panel = self._open_application(page, self.job_a)
                    checkbox_a = panel.get_by_role("checkbox", name=self.label_a)
                    checkbox_b = panel.get_by_role("checkbox", name=self.label_b)
                    expect(checkbox_a).not_to_be_checked()
                    expect(checkbox_b).not_to_be_checked()
                    self._select_and_confirm(page, panel, self.label_a)
                    expect(checkbox_a).to_be_checked()
                    expect(checkbox_b).not_to_be_checked()

                    panel = self._open_application(page, self.job_b)
                    checkbox_a = panel.get_by_role("checkbox", name=self.label_a)
                    checkbox_b = panel.get_by_role("checkbox", name=self.label_b)
                    expect(checkbox_a).not_to_be_checked()
                    expect(checkbox_b).not_to_be_checked()
                    self._select_and_confirm(page, panel, self.label_b)
                    expect(checkbox_b).to_be_checked()
                    expect(checkbox_a).not_to_be_checked()

                    panel = self._open_application(page, self.job_a)
                    expect(panel.get_by_role("checkbox", name=self.label_a)).to_be_checked()
                    expect(panel.get_by_role("checkbox", name=self.label_b)).not_to_be_checked()

                    page.reload(wait_until="domcontentloaded")
                    panel = self._open_application(page, self.job_b)
                    expect(panel.get_by_role("checkbox", name=self.label_b)).to_be_checked()
                    expect(panel.get_by_role("checkbox", name=self.label_a)).not_to_be_checked()

                    selection_a = context.request.get(
                        origin + f"/profiles/fixture/applications/{self.app_a}"
                        "/supporting-documents",
                    ).json()
                    selection_b = context.request.get(
                        origin + f"/profiles/fixture/applications/{self.app_b}"
                        "/supporting-documents",
                    ).json()
                    self.assertEqual(selection_a["selected_revision_ids"], [self.revision_a])
                    self.assertEqual(selection_b["selected_revision_ids"], [self.revision_b])
                    self.assertEqual(selection_a["job_id"], self.job_a["id"])
                    self.assertEqual(selection_b["job_id"], self.job_b["id"])
                    available_a = {row["revision_id"] for row in selection_a["available"]}
                    available_b = {row["revision_id"] for row in selection_b["available"]}
                    self.assertEqual(available_a, {self.revision_a, self.revision_b})
                    self.assertEqual(available_b, {self.revision_a, self.revision_b})
                    self.assertEqual(self.store.application(self.app_a)["state"], "PREPARED")
                    self.assertEqual(self.store.application(self.app_b)["state"], "PREPARED")
                    self.assertFalse(context.request.get(origin + "/health").json()[
                        "external_submission_enabled"])
                    self.assertEqual(errors, [])
                    self.assertEqual(external, [])
                    context.close()
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
            self.assertFalse(thread.is_alive(), "Mounted upload API must stop")

        self.assertEqual(httpx.get(
            self.origin + "/_test/supporting-uploads", trust_env=False,
        ).json(), {"uploads": []})

        manifests = {}
        for application_id, job_label, revision_id, content, filename in (
            (self.app_a, "job-a", self.revision_a, self.content_a, "support-a.txt"),
            (self.app_b, "job-b", self.revision_b, self.content_b, "support-b.txt"),
        ):
            result = apply_mock(
                self.store, application_id, self.origin, self.root,
                request_id=f"mj134-mounted-{job_label}-upload",
            )
            self.assertEqual(result["state"], "DRY_RUN_COMPLETE")
            manifest = read_attempt_history(
                self.store, "fixture", application_id,
            )["attempts"][0]["verified_uploads"]
            manifests[application_id] = manifest
            by_kind = {row["kind"]: row for row in manifest}
            self.assertEqual(
                set(by_kind), {"resume", "cover-letter", "supporting-document"},
            )
            self.assertEqual(
                by_kind["resume"]["document_id"],
                self.documents[application_id]["resume"]["id"],
            )
            self.assertEqual(
                by_kind["resume"]["sha256"],
                self.documents[application_id]["resume"]["sha256"]["pdf"],
            )
            self.assertEqual(
                by_kind["cover-letter"]["document_id"],
                self.documents[application_id]["cover-letter"]["id"],
            )
            self.assertEqual(
                by_kind["cover-letter"]["sha256"],
                self.documents[application_id]["cover-letter"]["sha256"]["pdf"],
            )
            self.assertEqual(
                by_kind["supporting-document"]["document_id"], revision_id,
            )
            self.assertEqual(
                by_kind["supporting-document"]["sha256"],
                hashlib.sha256(content).hexdigest(),
            )
            uploads = httpx.get(
                self.origin + "/_test/supporting-uploads", trust_env=False,
            ).json()["uploads"]
            expected_upload = {
                "filename": filename,
                "size_bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
            self.assertEqual(uploads.count(expected_upload), 1)
            self.assertEqual(len(uploads), 1 if application_id == self.app_a else 2)

        self.assertEqual(
            httpx.get(self.origin + "/_test/request-counts", trust_env=False).json(),
            {"review": 2, "submit": 0},
        )
        self.assertEqual(
            {row["document_id"] for row in manifests[self.app_a]
             if row["kind"] == "supporting-document"},
            {self.revision_a},
        )
        self.assertEqual(
            {row["document_id"] for row in manifests[self.app_b]
             if row["kind"] == "supporting-document"},
            {self.revision_b},
        )
        self.assertNotEqual(
            manifests[self.app_a], manifests[self.app_b],
        )
        reopened = Store(self.database_url)
        try:
            self.assertEqual(
                read_attempt_history(reopened, "fixture", self.app_a)
                ["attempts"][0]["verified_uploads"],
                manifests[self.app_a],
            )
            self.assertEqual(
                read_attempt_history(reopened, "fixture", self.app_b)
                ["attempts"][0]["verified_uploads"],
                manifests[self.app_b],
            )
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
