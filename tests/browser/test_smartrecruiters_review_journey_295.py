"""Mounted SmartRecruiters durable review/readback journey (Refs #295, stays open).

The existing controlled fixture seeds an isolated SQLite workspace and the normal
built web app is mounted on a bounded loopback socket. This test exercises only
the currently supported SmartRecruiters application form-review step through the
normal UI/API. The worker receives synthetic HTML from a fixture public client,
so no provider route is contacted. Real credentials, authentication, form fill,
upload, confirmation and external submission stay out of scope and unsupported.
It also probes the same-origin controlled-run POST boundary using the current
truthful rehearsal snapshot fingerprint and confirms no durable run, operation
or attempt state changes. Rows 62/63 remain PARTIAL.
"""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

ROOT = Path(__file__).resolve().parents[2]
SMARTRECRUITERS_ROUTE = (
    "https://jobs.smartrecruiters.com/example/"
    "743999123456789-Software-Engineer"
)
PRIVATE_MARKERS = (
    b"PRIVATE_SMARTRECRUITERS_VALUE_295",
    b"PRIVATE_SMARTRECRUITERS_LABEL_295",
)
SYNTHETIC_HTML = (
    b"<!doctype html><html><body><form id='application-form' action='/apply'>"
    b"<label for='email'>PRIVATE_SMARTRECRUITERS_LABEL_295</label>"
    b"<input id='email' name='email' type='email' required "
    b"value='PRIVATE_SMARTRECRUITERS_VALUE_295'>"
    b"</form></body></html>"
)
EXPECTED_ANALYSIS = {
    "status": "REVIEW_REQUIRED",
    "reason": "DOM_INSPECTION_REQUIRED",
    "fields": [],
}


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class SmartRecruitersReviewJourney295Tests(unittest.TestCase):
    def test_mounted_smartrecruiters_review_readback_and_unsupported_run_boundary(self):
        with tempfile.TemporaryDirectory(
            prefix="mjobs-smartrecruiters-review-295-",
        ) as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'smartrecruiters-review.db').as_posix()}"
            store = Store(database_url)
            sock = None
            server = None
            thread = None
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(dict(PROFILE))
                with fixture_server() as fixture:
                    discover(store, fixture, "fixture")
                job = next(
                    row for row in store.jobs("fixture")
                    if row["requisition"] == "B"
                )
                application_id = prepare(store, job["id"], "fixture", root)
                application = store.application(application_id)
                with store.engine.begin() as connection:
                    connection.execute(
                        update(m.routes).where(
                            m.routes.c.id == application["route_id"],
                        ).values(
                            provider="smartrecruiters",
                            tenant="example",
                            requisition="743999123456789",
                            url=SMARTRECRUITERS_ROUTE,
                        )
                    )
                    connection.execute(
                        update(m.applications).where(
                            m.applications.c.id == application_id,
                        ).values(target="REAL")
                    )

                before_application = store.application(application_id)
                before_documents = store.count("documents")
                before_attempts = store.count("application_attempts")
                self.assertEqual(before_application["state"], "PREPARED")

                app = create_app(
                    store, "http://127.0.0.1:1", root, operation_mode="FIXTURE",
                )
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(
                    uvicorn.Config(app, log_level="error", access_log=False),
                )
                thread = threading.Thread(
                    target=run_owned_browser_server,
                    args=(server,),
                    kwargs={"sockets": [sock]},
                    daemon=True,
                )
                thread.start()
                deadline = time.monotonic() + 10
                external_requests = []
                browser_writes = []
                request_bodies = []
                errors = []
                fetched_urls = []
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated SmartRecruiters review API did not start")
                    time.sleep(0.02)

                class FixtureResponse:
                    url = SMARTRECRUITERS_ROUTE
                    headers = {"content-type": "text/html; charset=utf-8"}
                    content = SYNTHETIC_HTML

                class FixturePublicClient:
                    def __init__(self, website, check=None, total_timeout=None):
                        self.website = website
                        self.check = check

                    def allowed(self, url):
                        return url == SMARTRECRUITERS_ROUTE

                    def get(self, url):
                        if url != SMARTRECRUITERS_ROUTE:
                            raise AssertionError("Unexpected synthetic route")
                        fetched_urls.append(url)
                        if self.check:
                            self.check()
                        return FixtureResponse()

                    def close(self):
                        pass

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    try:
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture')",
                        )

                        def local_only(route):
                            if (urlsplit(route.request.url).netloc
                                    != urlsplit(origin).netloc):
                                external_requests.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.on("pageerror", lambda error: errors.append(str(error)))

                        def record_request(request):
                            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                                browser_writes.append(
                                    (request.method, urlsplit(request.url).path),
                                )
                                if request.post_data:
                                    try:
                                        request_bodies.append(
                                            json.loads(request.post_data),
                                        )
                                    except (TypeError, json.JSONDecodeError):
                                        pass

                        page.on("request", record_request)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.get_by_role(
                            "navigation", name="Main navigation",
                        ).get_by_role(
                            "button", name="Applications", exact=False,
                        ).click()
                        pipeline = page.get_by_role(
                            "region", name="Application pipeline",
                        )
                        pipeline.get_by_role(
                            "button", name=job["title"], exact=False,
                        ).click()

                        application_review = page.get_by_role(
                            "region", name="Application review", exact=True,
                        )
                        expect(application_review).to_contain_text(
                            "smartrecruiters · example",
                        )
                        review = page.get_by_role(
                            "region", name="Application form review",
                        )
                        inspect = review.get_by_role(
                            "button", name="Inspect form fields (read-only)",
                            exact=True,
                        )
                        expect(inspect).to_be_visible()
                        expect(review).to_contain_text(
                            "Field values are never displayed or changed.",
                        )
                        expect(page.get_by_text(
                            "Manual preparation only. Review the documents and "
                            "use the employer’s own application page.",
                            exact=True,
                        )).to_be_visible()
                        self.assertFalse(page.get_by_role(
                            "button", name="Submit application", exact=False,
                        ).count())
                        self.assertFalse(page.get_by_role(
                            "region", name="Controlled ATS preparation",
                            exact=True,
                        ).count())
                        self.assertEqual(browser_writes, [])
                        self.assertEqual(store.application(application_id),
                                         before_application)

                        review_path = (
                            f"/profiles/fixture/applications/{application_id}"
                            "/form-reviews"
                        )
                        capability = page.request.get(
                            f"{origin}/profiles/fixture/applications/"
                            f"{application_id}/form-review-capabilities",
                        )
                        self.assertEqual(capability.status, 200, capability.text())
                        self.assertEqual(capability.json(), {
                            "schema_version": 1,
                            "profile_id": "fixture",
                            "application_id": application_id,
                            "provider": "smartrecruiters",
                            "review_supported": True,
                            "read_only": True,
                            "submission_supported": False,
                        })
                        latest = page.request.get(f"{origin}{review_path}/latest")
                        self.assertEqual(latest.status, 200, latest.text())
                        self.assertEqual(latest.json(), {
                            "request_id": None,
                            "state": "IDLE",
                            "error_code": None,
                            "analysis": None,
                            "source_precedence": None,
                            "ocr": None,
                        })

                        with page.expect_response(lambda response:
                                response.request.method == "POST"
                                and urlsplit(response.url).path == review_path
                                ) as queued_response:
                            inspect.click()
                        queued = queued_response.value
                        self.assertEqual(queued.status, 202, queued.text())
                        request_id = queued.json()["request_id"]
                        operation_id = queued.json()["operation_id"]
                        self.assertEqual(queued.request.post_data_json,
                                         {"request_id": request_id})

                        with patch.dict(os.environ, {
                            "MJOBS_OPERATION_MODE": "FIXTURE",
                            "MJOBS_DATABASE_URL": database_url,
                            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                            "MJOBS_OUTPUT_DIR": str(root / "documents"),
                        }), patch("workers.tasks.PublicCompanyClient",
                                  FixturePublicClient):
                            result = execute_operation(operation_id)
                        self.assertEqual(result["status"], "COMPLETED", result)
                        self.assertEqual(fetched_urls, [SMARTRECRUITERS_ROUTE])

                        fields_region = review.locator(
                            '[aria-label="Inspected form fields"]',
                        )
                        expect(fields_region).to_contain_text(
                            "No field metadata is available for review.",
                        )
                        expect(review.locator(
                            '[aria-label="OCR review provenance"]',
                        )).to_contain_text(
                            "Manual review required "
                            "(source precedence unconfirmed)",
                        )
                        expect(review.get_by_text(
                            "OCR outcome", exact=True,
                        )).to_have_count(0)
                        for marker in PRIVATE_MARKERS:
                            self.assertNotIn(
                                marker.decode("utf-8"), page.content(),
                            )

                        durable = page.request.get(
                            f"{origin}{review_path}/{request_id}",
                        )
                        self.assertEqual(durable.status, 200, durable.text())
                        self.assertEqual(durable.json(), {
                            "request_id": request_id,
                            "state": "COMPLETED",
                            "error_code": None,
                            "analysis": EXPECTED_ANALYSIS,
                            "source_precedence": "MANUAL_REVIEW_REQUIRED",
                            "ocr": None,
                        })
                        for marker in PRIVATE_MARKERS:
                            self.assertNotIn(marker, durable.body())

                        dry_run = page.request.get(
                            f"{origin}/profiles/fixture/applications/"
                            f"{application_id}/controlled-dry-run",
                        )
                        self.assertEqual(dry_run.status, 409, dry_run.text())
                        self.assertEqual(dry_run.json(), {
                            "detail": {
                                "code": "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED",
                            },
                        })

                        rehearsal = page.request.get(
                            f"{origin}/profiles/fixture/applications/"
                            f"{application_id}/rehearsal",
                            max_redirects=0,
                        )
                        self.assertEqual(rehearsal.status, 200, rehearsal.text())
                        snapshot = rehearsal.json()
                        self.assertEqual(snapshot["profile_id"], "fixture")
                        self.assertEqual(snapshot["application_id"], application_id)
                        self.assertEqual(snapshot["route_id"],
                                         before_application["route_id"])
                        self.assertEqual(snapshot["fields"], [])
                        self.assertEqual(snapshot["blockers"],
                                         ["DOM_INSPECTION_REQUIRED"])
                        self.assertIs(snapshot["ready"], False)
                        self.assertIs(snapshot["submission_enabled"], False)
                        self.assertIsNone(snapshot["latest_review"])
                        self.assertRegex(snapshot["fingerprint"],
                                         r"^[0-9a-f]{64}$")

                        def execution_records():
                            with store.engine.connect() as connection:
                                return {
                                    table.name: connection.execute(
                                        table.select().order_by(table.c.id),
                                    ).mappings().all()
                                    for table in (
                                        m.attempts, m.operations, m.audit,
                                    )
                                }

                        runs = (
                            f"/profiles/fixture/applications/{application_id}"
                            "/controlled-dry-run/runs"
                        )
                        idle_run = {
                            "operation_id": None,
                            "request_id": None,
                            "state": "IDLE",
                            "receipt": None,
                            "cancel_requested": False,
                            "retry_of": None,
                            "error_code": None,
                        }
                        latest_before = page.request.get(
                            f"{origin}{runs}/latest", max_redirects=0,
                        )
                        self.assertEqual(latest_before.status, 200,
                                         latest_before.text())
                        self.assertEqual(latest_before.json(), idle_run)
                        prior = execution_records()
                        run_id = "smartrecruiters-unsupported-295"
                        denied = page.request.post(
                            f"{origin}{runs}",
                            data={
                                "request_id": run_id,
                                "fingerprint": snapshot["fingerprint"],
                            },
                            max_redirects=0,
                        )
                        self.assertEqual(denied.status, 409, denied.text())
                        self.assertEqual(denied.json(), {
                            "detail": {
                                "code": "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED",
                            },
                        })
                        missing = page.request.get(
                            f"{origin}{runs}/{run_id}", max_redirects=0,
                        )
                        self.assertEqual(missing.status, 404, missing.text())
                        self.assertEqual(missing.json(), {
                            "detail": {
                                "code": "CONTROLLED_DRY_RUN_NOT_FOUND",
                            },
                        })
                        latest_after = page.request.get(
                            f"{origin}{runs}/latest", max_redirects=0,
                        )
                        self.assertEqual(latest_after.status, 200,
                                         latest_after.text())
                        self.assertEqual(latest_after.json(), idle_run)
                        self.assertEqual(execution_records(), prior)
                        self.assertEqual(store.application(application_id),
                                         before_application)
                        self.assertEqual(store.count("application_attempts"),
                                         before_attempts)

                        page.reload(wait_until="domcontentloaded")
                        page.get_by_role(
                            "navigation", name="Main navigation",
                        ).get_by_role(
                            "button", name="Applications", exact=False,
                        ).click()
                        pipeline = page.get_by_role(
                            "region", name="Application pipeline",
                        )
                        pipeline.get_by_role(
                            "button", name=job["title"], exact=False,
                        ).click()
                        application_review = page.get_by_role(
                            "region", name="Application review", exact=True,
                        )
                        expect(application_review).to_contain_text(
                            "smartrecruiters · example",
                        )
                        review = page.get_by_role(
                            "region", name="Application form review",
                        )
                        fields_region = review.locator(
                            '[aria-label="Inspected form fields"]',
                        )
                        expect(fields_region).to_contain_text(
                            "No field metadata is available for review.",
                        )
                        expect(review.locator(
                            '[aria-label="OCR review provenance"]',
                        )).to_contain_text(
                            "Manual review required "
                            "(source precedence unconfirmed)",
                        )
                        for marker in PRIVATE_MARKERS:
                            self.assertNotIn(
                                marker.decode("utf-8"), page.content(),
                            )

                        self.assertEqual(
                            browser_writes, [("POST", review_path)],
                            browser_writes,
                        )
                        self.assertEqual(
                            request_bodies, [{"request_id": request_id}],
                        )
                        self.assertEqual(external_requests, [])
                        self.assertEqual(errors, [])
                        self.assertFalse(page.get_by_role(
                            "button", name="Submit application", exact=False,
                        ).count())
                    finally:
                        browser.close()

                self.assertEqual(store.application(application_id),
                                 before_application)
                self.assertEqual(store.count("documents"), before_documents)
                self.assertEqual(store.count("application_attempts"),
                                 before_attempts)
                with store.engine.connect() as connection:
                    operations = connection.execute(select(
                        m.operations.c.kind,
                    ).where(
                        m.operations.c.entity_id == application_id,
                    )).scalars().all()
                    audit = connection.execute(select(
                        m.audit.c.payload,
                    ).where(
                        m.audit.c.entity_id == application_id,
                        m.audit.c.action == "APPLICATION_FORM_REVIEW",
                    )).scalar_one()
                self.assertEqual(operations, ["APPLICATION_FORM_REVIEW"])
                self.assertEqual(audit["analysis"], EXPECTED_ANALYSIS)
                self.assertEqual(audit["source_precedence"],
                                 "MANUAL_REVIEW_REQUIRED")
                self.assertEqual(audit["provider"], "smartrecruiters")
                self.assertEqual(audit["request_id"], request_id)
                self.assertEqual(audit["operation_id"], operation_id)
                self.assertIsNone(audit["ocr"])
                for marker in PRIVATE_MARKERS:
                    self.assertNotIn(marker.decode("utf-8"), str(audit))
            finally:
                if server is not None:
                    server.should_exit = True
                if thread is not None:
                    thread.join(timeout=10)
                if sock is not None:
                    sock.close()
                store.engine.dispose()
            if thread is not None:
                self.assertFalse(
                    thread.is_alive(),
                    "Isolated SmartRecruiters review server must stop",
                )


if __name__ == "__main__":
    unittest.main()
