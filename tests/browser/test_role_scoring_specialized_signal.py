"""Connected provenance recovery for known and malformed specialized signals.

Adapted from archival a0199bf5 / b6bbdd0bef045c6614b47d14835caf9db56302c1.
The current contract represents UNKNOWN with null contributions. This test uses
the existing selected-search consumer seam; it does not claim queued rescoring.
"""

from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.matching import build_explanation
from services.discovery.search_profiles import get_search_profile, save_search_profile
from tests.browser.test_role_scoring_selected_search_explanation_flow import (
    FIXTURE_PROFILE,
    _connected_workflow_bundle_exists,
    _materialize_selected_search_match,
    _set_scoring_profile,
)
from tests.browser.visit_oracle import VisitOracle
from tests.browser.jobs_ui import open_job_tools


SEARCH_ID = "specialized-signal-search"
ROLE_FAMILY = "Synthetic Platform Operations"
AI_SOURCE = "Synthetic employer-published AI signal"
AI_REFERENCE = "fixture:known-ai-signal"
CUSTOM_SOURCE = "Synthetic approved custom signal"
JOBS = (
    ("known-signal-job", "Known Signal Engineer"),
    ("malformed-signal-job", "Malformed Signal Engineer"),
)


@unittest.skipUnless(_connected_workflow_bundle_exists(), "Build the current mounted apps/web bundle")
class RoleScoringSpecializedSignalBrowserTests(unittest.TestCase):
    def test_known_and_malformed_ai_provenance_keep_current_advisory_aggregate(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-specialized-signal-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = deepcopy(FIXTURE_PROFILE)
            profile["facts"] = [{
                "id": "approved-python", "kind": "skill", "text": "Python",
                "source": "Synthetic user-approved career fact", "confidence": 95,
                "verified": True, "user_approved": True,
            }]
            store.save_profile(profile)
            save_search_profile(store, {
                "id": SEARCH_ID, "profile_id": "fixture", "name": "Specialized signal recovery",
                "enabled": False, "include_titles": [], "exclude_titles": [],
                "required_keywords": ["Python"], "optional_keywords": [], "excluded_keywords": [],
                "exact_phrases": [], "technology_aliases": {}, "remote": "ANY",
                "employment_types": [], "source_ids": [],
            })
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id="signal-company", name="Synthetic Signal Company", domain="signal.example.test",
                ))
                for job_id, title in JOBS:
                    signal = {"score": 76, "provenance": {"source": AI_SOURCE, "evidence_ref": AI_REFERENCE}}
                    if job_id == "malformed-signal-job":
                        signal = {"score": "very high", "provenance": {"source": "", "evidence_ref": ""}}
                    connection.execute(m.jobs.insert().values(
                        id=job_id, company_id="signal-company", requisition=job_id,
                        title=title, description="Python systems operations", skills=["Python"],
                        location="Remote", remote_type="REMOTE", attributes={"specialized_signals": {
                            "ai_intensity": signal,
                            "site_reliability": {"score": 30, "provenance": {"source": CUSTOM_SOURCE}},
                            "unused_signal": {"score": 99, "provenance": {"source": "Zero-weight source"}},
                        }},
                    ))
                    connection.execute(m.routes.insert().values(
                        id=f"route-{job_id}", job_id=job_id, company_id="signal-company",
                        provider="GREENHOUSE", tenant="synthetic-signal-recovery", requisition=job_id,
                        url=f"https://signal.example.test/apply/{job_id}",
                    ))
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            with TestClient(app) as client:
                scoring_profile = _set_scoring_profile(client, SEARCH_ID, ROLE_FAMILY, {
                    "skills": 60, "ai_intensity": 40, "site_reliability": 20, "unused_signal": 0,
                })
                current_profile = store.profile("fixture")
                legacy_scores = {}
                for job_id, _title in JOBS:
                    with store.engine.connect() as connection:
                        job = dict(connection.execute(select(m.jobs).where(m.jobs.c.id == job_id)).mappings().one())
                    legacy_scores[job_id] = build_explanation(job, current_profile)["score"]
                    _materialize_selected_search_match(
                        store, search_id=SEARCH_ID, job_id=job_id,
                        career_profile=current_profile, scoring_profile=scoring_profile,
                    )
            criteria_before = deepcopy(get_search_profile(store, SEARCH_ID)["criteria"])
            with store.engine.connect() as connection:
                matches_before = [dict(row) for row in connection.execute(select(m.matches).order_by(m.matches.c.id)).mappings()]
            counts_before = {name: store.count(name) for name in ("worker_operations", "application_attempts")}

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            visits = VisitOracle(self, store, origin, [("fixture", job_id) for job_id, _title in JOBS])
            outside, blocked_writes, page_errors = [], [], []
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated specialized-signal API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                    def local_read_boundary(route):
                        request = route.request
                        if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                            outside.append(request.url)
                            route.abort()
                        elif (request.method == "POST"
                              and urlsplit(request.url).path.endswith("/resume-alignment-preview")):
                            # Read-only preview built from the saved profile and job; not a write.
                            route.continue_()
                        elif visits.admit(request):
                            route.continue_()
                        elif request.method not in {"GET", "HEAD", "OPTIONS"}:
                            blocked_writes.append((request.method, request.url))
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_read_boundary)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.on("pageerror", lambda error: page_errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    open_job_tools(page)
                    page.get_by_label("Saved search profile", exact=True).select_option(SEARCH_ID)
                    editor = page.locator("section").filter(has=page.get_by_role(
                        "heading", name="Role-specific scoring profile", exact=True))
                    expect(editor).to_contain_text(scoring_profile["version"])
                    observed = {}
                    for job_id, title in JOBS:
                        for _other_id, other_title in JOBS:
                            expect(page.locator(".job-card").filter(has_text=other_title)).to_have_count(1)
                        with (
                            page.expect_response(lambda response:
                                response.request.method == "GET" and urlsplit(response.url).path ==
                                f"/profiles/fixture/search-profiles/{SEARCH_ID}/jobs/{job_id}/match-explanation"
                            ) as explanation_read,
                            page.expect_response(lambda response:
                                response.request.method == "POST" and response.url ==
                                f"{origin}/profiles/fixture/jobs/{job_id}/view"
                            ) as view_read,
                        ):
                            page.locator(".job-card").filter(has_text=title).click()
                        visits.verify(view_read.value)
                        self.assertEqual(explanation_read.value.status, 200)
                        body = explanation_read.value.json()
                        observed[job_id] = body
                        self.assertEqual((body["profile_id"], body["search_profile_id"], body["job_id"]),
                                         ("fixture", SEARCH_ID, job_id))
                        self.assertEqual(body["scoring_profile"], {
                            "id": scoring_profile["id"], "version": scoring_profile["version"],
                            "role_family": ROLE_FAMILY,
                        })
                        rows = {row["dimension"]: row for row in body["scoring_contributions"]}
                        self.assertEqual(set(rows), {"skills", "ai_intensity", "site_reliability"})
                        self.assertEqual(rows["skills"]["raw_score"], legacy_scores[job_id])
                        self.assertEqual(rows["site_reliability"]["raw_score"], 30)
                        self.assertEqual(rows["site_reliability"]["provenance"], {"source": CUSTOM_SOURCE})
                        explanation = page.locator(".job-detail section.panel").filter(has=page.get_by_role(
                            "heading", name="Saved match explanation", exact=True))
                        table = explanation.get_by_role("table", name="Scoring signal contributions", exact=True)
                        ai_row = table.get_by_role("row").filter(has_text="AI intensity")
                        expect(explanation).to_contain_text(CUSTOM_SOURCE)
                        expect(explanation).not_to_contain_text("Zero-weight source")
                        if job_id == "known-signal-job":
                            self.assertEqual(rows["ai_intensity"]["raw_score"], 76)
                            self.assertEqual(rows["ai_intensity"]["provenance"], {"source": AI_SOURCE, "evidence_ref": AI_REFERENCE})
                            expected_score = round((legacy_scores[job_id] * 60 + 76 * 40 + 30 * 20) / 120, 2)
                            expect(ai_row).to_contain_text("76")
                            expect(explanation).to_contain_text(AI_SOURCE)
                            expect(explanation).to_contain_text(AI_REFERENCE)
                        else:
                            self.assertIsNone(rows["ai_intensity"]["raw_score"])
                            self.assertIsNone(rows["ai_intensity"]["weighted_contribution"])
                            self.assertEqual(rows["ai_intensity"]["provenance"], {"source": "UNKNOWN"})
                            expected_score = round((legacy_scores[job_id] * 60 + 30 * 20) / 80, 2)
                            expect(ai_row).to_contain_text("UNKNOWN")
                            expect(explanation).not_to_contain_text(AI_SOURCE)
                            expect(explanation).not_to_contain_text(AI_REFERENCE)
                            expect(explanation).not_to_contain_text("very high")
                        self.assertEqual(body["score"], expected_score)
                        self.assertAlmostEqual(sum(row["weighted_contribution"] for row in rows.values()
                                                   if row["weighted_contribution"] is not None), body["score"], places=2)
                    self.assertEqual(set(observed), {job_id for job_id, _title in JOBS})
                    visits.finish()
                    self.assertEqual(outside, [])
                    self.assertEqual(blocked_writes, [])
                    self.assertEqual(page_errors, [])
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
            self.assertFalse(thread.is_alive(), "Isolated specialized-signal API did not stop")
            self.assertEqual(store.profile("fixture"), current_profile)
            self.assertEqual(get_search_profile(store, SEARCH_ID)["criteria"], criteria_before)
            self.assertEqual({name: store.count(name) for name in counts_before}, counts_before)
            with store.engine.connect() as connection:
                self.assertEqual([dict(row) for row in connection.execute(select(m.matches).order_by(m.matches.c.id)).mappings()],
                                 matches_before)
            store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
