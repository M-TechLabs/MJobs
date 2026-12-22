"""Mounted, SQLite-backed proof for the literal Job Detail fields."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.discovery.matching import recalculate
from services.discovery.sources.collect import persist_posting
from services.discovery.sources.remotive import Remotive
from services.documents.generate import prepare
from services.tracking.applications import add_application_note, set_application_pipeline_status
from services.tracking.jobs import add_job_note
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
JOB_ID = "job-detail-literal-188"
COMPANY_ID = "company-detail-literal-188"
TITLE = "Backend Systems Engineer"
COMPANY = "Fixture Systems"
DESCRIPTION = (
    "Build dependable backend services with Python and PostgreSQL. "
    "Requires 5 years of backend experience."
)


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class JobDetailLiteral188BrowserTests(unittest.TestCase):
    def test_all_literal_job_detail_fields_use_mounted_api_and_profile_scoped_data(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-job-detail-literal-188-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'job-detail.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            other_profile = deepcopy(PROFILE)
            other_profile.update({"id": "other-profile", "name": "Other Fixture",
                                  "email": "other@example.test"})
            store.save_profile(other_profile)
            # Exercise the normal provider normalizer for description, parsed
            # experience requirements, skills, salary and remote regions. This
            # call is pure normalization; it performs no provider request.
            source_row = {
                "id": 188001,
                "title": TITLE,
                "company_name": COMPANY,
                "candidate_required_location": "USA",
                "salary": "$100,000 - $120,000 USD per year",
                "url": "https://remotive.com/remote-jobs/software-dev/backend-systems-engineer-188001",
                "description": DESCRIPTION,
                "tags": ["Python", "PostgreSQL"],
            }
            normalized = Remotive().normalize(source_row)
            self.assertGreater(normalized["attributes"]["salary_min"], 0)
            self.assertTrue(normalized["attributes"]["remote_regions"])
            self.assertTrue(normalized["attributes"]["experience_requirements"]["requirements"])
            self.assertTrue(normalized["skills"])

            primary_route_id = "route-detail-188-primary"
            secondary_route_id = "route-detail-188-secondary"
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": COMPANY_ID, "name": COMPANY, "domain": "example.invalid",
                })
                upsert(connection, m.jobs, {
                    "id": JOB_ID,
                    "company_id": COMPANY_ID,
                    "requisition": normalized["requisition"],
                    "title": normalized["title"],
                    "description": normalized["description"],
                    "skills": normalized["skills"],
                    "location": normalized["location"],
                    "remote_type": normalized["remote_type"],
                    "attributes": normalized["attributes"],
                })
                upsert(connection, m.routes, {
                    "id": primary_route_id, "job_id": JOB_ID, "company_id": COMPANY_ID,
                    "provider": "remotive", "tenant": "fixture", "requisition": "primary-188",
                    "url": normalized["application_url"],
                })
                upsert(connection, m.routes, {
                    "id": secondary_route_id, "job_id": JOB_ID, "company_id": COMPANY_ID,
                    "provider": "fixture-board", "tenant": "fixture", "requisition": "secondary-188",
                    "url": "https://apply.example.invalid/detail-188/secondary",
                })
                persist_posting(connection, {
                    "id": "posting-detail-188-primary", "job_id": JOB_ID,
                    "source": "remotive", "source_job_id": "fixture-detail-188-primary",
                    "source_url": normalized["application_url"],
                    "application_url": normalized["application_url"],
                    "raw": source_row, "fetched_at": "2026-12-14T12:00:00Z",
                })
                persist_posting(connection, {
                    "id": "posting-detail-188-secondary", "job_id": JOB_ID,
                    "source": "fixture-board", "source_job_id": "fixture-detail-188-secondary",
                    "source_url": "https://jobs.example.invalid/detail-188/secondary",
                    "application_url": "https://apply.example.invalid/detail-188/secondary",
                    "raw": {"source": "fixture-board", "title": TITLE, "company": COMPANY},
                    "fetched_at": "2026-12-14T12:05:00Z",
                })

            # Recalculate through the saved match producer so explanation data
            # comes from the active profile's Store match, not a rendered stub.
            recalculate(store, "fixture")
            recalculate(store, "other-profile")
            owned_application_id = prepare(store, JOB_ID, "fixture", root)
            foreign_application_id = prepare(store, JOB_ID, "other-profile", root)

            # Keep the literal target genuinely outside the profile-wide
            # newest-200 window. The applications index orders by profile,
            # created_at DESC, then id DESC; unique timestamps make the
            # ordering strict and independent of the id tie-breaker.
            target_created_at = "2026-12-14T12:00:00.000000+00:00"
            profile_version = store.application(owned_application_id)["profile_version"]
            recent_application_ids = []
            with store.engine.begin() as connection:
                connection.execute(
                    m.applications.update()
                    .where(m.applications.c.id == owned_application_id)
                    .values(created_at=target_created_at)
                )
                for ordinal in range(200):
                    suffix = f"{ordinal:03d}"
                    recent_job_id = f"job-detail-recent-188-{suffix}"
                    recent_route_id = f"route-detail-recent-188-{suffix}"
                    recent_application_id = f"recent-app-detail-188-{suffix}"
                    created_at = (
                        datetime(2026, 12, 15, tzinfo=timezone.utc)
                        + timedelta(microseconds=ordinal)
                    ).isoformat(timespec="microseconds")
                    upsert(connection, m.jobs, {
                        "id": recent_job_id, "company_id": COMPANY_ID,
                        "requisition": f"recent-188-{suffix}",
                        "title": f"Recent synthetic role {suffix}",
                        "description": "Synthetic recency-window fixture.",
                        "skills": [], "location": "Remote", "remote_type": "REMOTE",
                        "attributes": {},
                    })
                    upsert(connection, m.routes, {
                        "id": recent_route_id, "job_id": recent_job_id,
                        "company_id": COMPANY_ID, "provider": "fixture-board",
                        "tenant": "fixture", "requisition": f"recent-188-{suffix}",
                        "url": f"https://apply.example.invalid/recent-188/{suffix}",
                    })
                    upsert(connection, m.applications, {
                        "id": recent_application_id, "job_id": recent_job_id,
                        "route_id": recent_route_id, "profile_id": "fixture",
                        "profile_version": profile_version, "state": "PREPARED",
                        "target": "MOCK", "fact_ids": [], "trace": [],
                        "created_at": created_at,
                    })
                    recent_application_ids.append(recent_application_id)
            newest_applications = store.applications("fixture")
            self.assertEqual(len(recent_application_ids), 200)
            self.assertEqual(len(newest_applications), 200)
            self.assertEqual(
                {application["id"] for application in newest_applications},
                set(recent_application_ids),
            )
            self.assertNotIn(
                owned_application_id,
                {application["id"] for application in newest_applications},
            )
            self.assertTrue(all(
                application["created_at"] > target_created_at
                for application in newest_applications
            ))
            set_application_pipeline_status(
                store, "fixture", owned_application_id, "INTERVIEW", "detail-188-status",
            )
            add_application_note(
                store, "fixture", owned_application_id, "Owned application history note.",
                "detail-188-application-note",
            )
            add_application_note(
                store, "other-profile", foreign_application_id, "Foreign application history sentinel.",
                "detail-188-foreign-application-note",
            )
            add_job_note(store, "fixture", JOB_ID, "Owned job note.", "detail-188-job-note")
            add_job_note(store, "other-profile", JOB_ID, "Foreign job note sentinel.",
                         "detail-188-foreign-job-note")

            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,),
                kwargs={"sockets": [sock]}, daemon=True,
            )
            external_requests = []
            page_errors = []
            detail_payloads = []
            tracking_payloads = {}
            document_payloads = {}
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Job Detail fixture API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = None
                    try:
                        context = browser.new_context(service_workers="block")
                        try:
                            context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                            def local_only(route):
                                if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                    external_requests.append(route.request.url)
                                    route.abort()
                                else:
                                    route.continue_()

                            context.route("**/*", local_only)
                            page = context.new_page()
                            page.set_default_timeout(8000)
                            page.on("pageerror", lambda error: page_errors.append(str(error)))

                            def capture_readbacks(response):
                                path = urlsplit(response.url).path
                                if path == f"/jobs/{JOB_ID}" and response.request.method == "GET":
                                    detail_payloads.append(response.json())
                                if "/tracking" in path and response.request.method == "GET":
                                    tracking_payloads[path] = response.json()
                                if path.endswith("/documents") and response.request.method == "GET":
                                    document_payloads[path] = response.json()

                            page.on("response", capture_readbacks)
                            page.goto(origin, wait_until="domcontentloaded")
                            page.get_by_label("Active profile", exact=True).select_option("fixture")
                            card = page.locator(".job-card").filter(has_text=TITLE)
                            expect(card).to_be_visible()
                            card.click()
                            detail = page.locator(".job-detail")
                            expect(detail.get_by_role("heading", name=TITLE, exact=True)).to_be_visible()
                            expect(detail.locator("span.job-detail-company")).to_have_text(COMPANY)
                            self.assertTrue(detail_payloads, "Mounted /jobs/{id} API readback was not captured")
                            job_payload = detail_payloads[-1]
                            self.assertEqual(job_payload["id"], JOB_ID)
                            self.assertEqual(job_payload["description"], DESCRIPTION)
                            self.assertEqual(job_payload["company"], COMPANY)

                            # Literal description, parsed requirements and skills.
                            expect(detail.locator("pre.description")).to_have_text(job_payload["description"])
                            requirements = detail.get_by_role("region", name="Job requirements")
                            skills = detail.get_by_role("region", name="Job skills")
                            experience = job_payload["attributes"]["experience_requirements"]
                            self.assertTrue(experience["requirements"])
                            for item in experience["requirements"]:
                                expect(requirements).to_contain_text(item["raw"])
                                if item["requirement_strength"] == "REQUIRED":
                                    expect(requirements).to_contain_text("Required")
                            for skill in job_payload["skills"]:
                                expect(skills).to_contain_text(skill)

                            # Literal salary, location and remote restrictions.
                            salary = detail.get_by_label("Salary range", exact=True)
                            expect(salary).to_be_visible()
                            self.assertEqual(job_payload["attributes"]["salary_min"], 100_000)
                            self.assertEqual(job_payload["attributes"]["salary_max"], 120_000)
                            self.assertEqual(job_payload["attributes"]["salary_currency"], "USD")
                            self.assertEqual(job_payload["attributes"]["salary_period"], "YEAR")
                            expect(salary).to_contain_text("USD 100,000–120,000 per year")
                            expect(salary).to_contain_text("Source-reported salary range")
                            expect(detail).to_contain_text(job_payload["location"])
                            restrictions = detail.get_by_role("region", name="Remote restrictions")
                            expect(restrictions).to_contain_text(job_payload["remote_type"])
                            for region in job_payload["attributes"]["remote_regions"]:
                                expect(restrictions).to_contain_text(region)

                            # The signed explanation must be derived from the saved
                            # profile/job match returned by the normal detail API.
                            explanation = detail.get_by_test_id("job-signed-match-evidence")
                            expect(explanation).to_be_visible()
                            expect(explanation.get_by_test_id("explainable-matching-breakdown")).to_be_visible()
                            self.assertIsNotNone(job_payload.get("match_explanation"))
                            expect(explanation).to_contain_text(
                                job_payload["match_explanation"]["category_label"])

                            # Every source posting and every API route appears in the
                            # mounted detail without following either untrusted URL.
                            postings = detail.locator(".provenance")
                            expect(postings).to_have_count(len(job_payload["postings"]))
                            self.assertEqual(len(job_payload["postings"]), 2)
                            for posting in job_payload["postings"]:
                                expect(detail.locator(".provenance").filter(
                                    has_text=posting["source"])).to_have_count(1)
                            routes = job_payload["routes"]
                            self.assertEqual({route["id"] for route in routes},
                                             {primary_route_id, secondary_route_id})
                            route_selector = detail.get_by_label("Choose the application route for this job")
                            option_values = route_selector.locator("option").evaluate_all(
                                "options => options.map(option => option.value)")
                            self.assertEqual(set(option_values) - {""}, {route["id"] for route in routes})

                            # Job notes and application history/documents are read from
                            # their profile-scoped normal APIs and storage records.
                            job_note_texts = [event.get("text") for event in job_payload["tracking"]["history"]]
                            self.assertIn("Owned job note.", job_note_texts)
                            self.assertNotIn("Foreign job note sentinel.", job_note_texts)
                            tracking = detail.get_by_role("list", name="Job tracking history")
                            expect(tracking).to_contain_text("Owned job note.")
                            expect(detail).not_to_contain_text("Foreign job note sentinel.")
                            app_activity = detail.get_by_role("region", name="Job applications")
                            owned_app = app_activity.get_by_role("region", name=f"{COMPANY} {TITLE} application")
                            expect(owned_app).to_be_visible()
                            expect(owned_app).not_to_contain_text("Foreign application history sentinel.")
                            app_history = owned_app.get_by_role("list", name=f"Application history for {TITLE}")
                            expect(app_history).to_contain_text("Interview")
                            expect(app_history).to_contain_text("Owned application history note.")
                            docs_region = owned_app.get_by_role("region", name=f"Generated documents for {TITLE}")
                            expect(docs_region).to_be_visible()
                            doc_path = f"/profiles/fixture/applications/{owned_application_id}/documents"
                            expect(docs_region.locator(".document").first).to_be_visible()
                            documents = document_payloads[doc_path]["documents"]
                            self.assertTrue(documents, "Normal document preparation produced no saved documents")
                            for document in documents:
                                expect(docs_region.locator(
                                    f'[aria-label="{document["kind"]} version {document["version"]}"]'
                                )).to_be_visible()
                            tracking_path = f"/profiles/fixture/applications/{owned_application_id}/tracking"
                            self.assertTrue(tracking_payloads[tracking_path]["history"])

                            refusal = page.request.get(
                                f"{origin}/profiles/fixture/applications/{foreign_application_id}/documents")
                            self.assertEqual(refusal.status, 404)
                            self.assertEqual(external_requests, [])
                            self.assertEqual(page_errors, [])
                        finally:
                            if context is not None:
                                context.close()
                    finally:
                        browser.close()
                server.should_exit = True
                thread.join(timeout=5)
                self.assertFalse(
                    thread.is_alive(),
                    "Isolated Job Detail API thread did not exit within five seconds",
                )
            finally:
                server.should_exit = True
                try:
                    thread.join(timeout=5)
                finally:
                    try:
                        sock.close()
                    finally:
                        store.engine.dispose()



if __name__ == "__main__":
    unittest.main()
