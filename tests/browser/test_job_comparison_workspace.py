"""Connected browser acceptance for scoped multi-job comparison.

Exercises the mounted comparison with current saved scores and explicit structured
posting evidence. Description prose alone must never become requirement evidence.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn
from packages.persistence import models as m
from packages.persistence import resume_outcomes  # noqa: F401 - register snapshot tables before fixture migration
from packages.persistence.store import Store
from services.discovery.search_profiles import save_search_profile
from services.matching.company_preferences import set_company_preference
from services.tracking.jobs import set_job_disposition
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from tests.browser.jobs_ui import open_job_filters, open_job_tools


ROOT = Path(__file__).resolve().parents[2]
PROFILES = {
    "candidate": {
        "id": "candidate", "name": "Synthetic Comparison Profile",
        "email": "comparison-candidate@example.test", "contact": {},
        "preferences": {"desired_roles": [], "avoid_terms": []},
        "facts": [], "answers": [],
    },
    "foreign": {
        "id": "foreign", "name": "Synthetic Foreign Profile",
        "email": "comparison-foreign@example.test", "contact": {},
        "preferences": {"desired_roles": [], "avoid_terms": []},
        "facts": [], "answers": [],
    },
}


def _comparison_workspace_is_mounted() -> bool:
    """Require the actual mounted component and rebuilt bundle, not a mock."""
    main_source = (ROOT / "apps/web/src/main.tsx").read_text(encoding="utf-8")
    index = ROOT / "apps/web/dist/index.html"
    bundles = list((ROOT / "apps/web/dist/assets").glob("*.js"))
    if not index.is_file() or not bundles or "JobComparisonWorkspace" not in main_source:
        return False
    return any(
        "Compare selected jobs" in bundle.read_text(encoding="utf-8", errors="ignore")
        and "Shared observed requirements" in bundle.read_text(encoding="utf-8", errors="ignore")
        for bundle in bundles
    )


def _save_search(store):
    return save_search_profile(store, {
        "id": "candidate-search", "profile_id": "candidate", "name": "Cloud comparison",
        "enabled": False, "include_titles": ["Cloud"], "exclude_titles": [],
        "required_keywords": [], "optional_keywords": [], "excluded_keywords": [],
        "exact_phrases": [], "technology_aliases": {}, "remote": "ANY",
        "employment_types": [], "source_ids": [],
    })


def _requirements(*rows):
    return [
        {
            "skill": label,
            "strength": "REQUIRED",
            "weight": 1.0,
            "profile_evidence": "APPROVED",
            "explanation": f"Synthetic posting explicitly lists {label}.",
            "provenance": {
                "source": "SYNTHETIC_JOB_DESCRIPTION",
                "evidence_ref": evidence_ref,
            },
        }
        for label, evidence_ref in rows
    ]


def _insert_match(connection, *, job_id, profile_id, profile_version, score,
                  requirements, ref_prefix, scoring_version):
    score_rows = [
        {
            "dimension": "skills", "weight": 100.0, "raw_score": score,
            "weighted_contribution": score,
            "explanation": "Approved skills support this saved match score.",
            "provenance": {
                "source": "APPROVED_PROFILE_SKILLS",
                "evidence_ref": f"{ref_prefix}:approved-skills",
            },
        },
    ]
    connection.execute(m.matches.insert().values(
        id=f"match-{profile_id}-{job_id}", job_id=job_id, profile_id=profile_id,
        profile_version=profile_version, score=score, missing=[],
        components={
            "matched": [row["skill"] for row in requirements],
            "fit_factors": [], "missing": [], "requirements": requirements,
            "scoring_profile": {
                "selection": "LEGACY_DEFAULT",
            },
            "scoring_contributions": score_rows,
        },
    ))


@unittest.skipUnless(
    _comparison_workspace_is_mounted(),
    "Root must mount JobComparisonWorkspace and rebuild apps/web before Chromium acceptance",
)
class JobComparisonWorkspaceBrowserTests(unittest.TestCase):
    def test_comparison_is_profile_search_scoped_explainable_and_read_only(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-job-comparison-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'comparison.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            for profile in PROFILES.values():
                store.save_profile(deepcopy(profile))
            _save_search(store)
            candidate_version = store.profile("candidate")["version"]
            foreign_version = store.profile("foreign")["version"]

            posting_time = datetime.now(timezone.utc) - timedelta(minutes=5)
            jobs = (
                ("shared-job", "Cloud Systems Engineer", "Linux AWS operations", ["Linux", "AWS"]),
                ("specific-job", "Cloud Platform Engineer", "Linux Kubernetes operations", ["Linux", "Kubernetes"]),
                ("stale-job", "Cloud Stale Engineer", "Linux legacy operations", ["Linux"]),
                ("foreign-job", "Cloud Foreign Engineer", "Linux foreign operations", ["Linux"]),
                ("hidden-job", "Cloud Hidden Engineer", "Linux hidden operations", ["Linux"]),
                ("blacklisted-job", "Cloud Blacklisted Engineer", "Linux blacklisted operations", ["Linux"]),
            )
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id="synthetic-comparison-company", name="Synthetic Comparison Co.",
                    domain="comparison.example.test",
                ))
                connection.execute(m.companies.insert().values(
                    id="synthetic-blacklisted-company", name="Synthetic Blacklisted Co.",
                    domain="comparison-blacklisted.example.test",
                ))
                for job_id, title, description, skills in jobs:
                    requisition = f"comparison-{job_id}"
                    company_id = ("synthetic-blacklisted-company" if job_id == "blacklisted-job"
                                  else "synthetic-comparison-company")
                    connection.execute(m.jobs.insert().values(
                        id=job_id, company_id=company_id,
                        requisition=requisition, title=title, description=description,
                        skills=skills, location="Remote", remote_type="REMOTE",
                        attributes={"fictional": True, "skill_evidence": "structured_requirements",
                                    "reported_posted_at": posting_time.isoformat(),
                                    "required_skills": skills, "source_type": "SYNTHETIC_POSTING",
                                    "requirement_source_ref": f"{job_id}:requirements"},
                    ))
                    connection.execute(m.routes.insert().values(
                        id=f"route-{job_id}", job_id=job_id,
                        company_id=company_id, provider="fixture",
                        tenant="job-comparison-fixture", requisition=requisition,
                        url=f"https://jobs.example.test/apply/{job_id}",
                    ))

                first_requirements = _requirements(
                    ("Linux", "shared-job:linux"), ("AWS", "shared-job:aws"),
                )
                second_requirements = _requirements(
                    ("Linux", "specific-job:linux"), ("Kubernetes", "specific-job:kubernetes"),
                )
                _insert_match(
                    connection, job_id="shared-job", profile_id="candidate",
                    profile_version=candidate_version, score=82.0,
                    requirements=first_requirements, ref_prefix="shared-job",
                    scoring_version="candidate-score-v1",
                )
                _insert_match(
                    connection, job_id="specific-job", profile_id="candidate",
                    profile_version=candidate_version, score=74.0,
                    requirements=second_requirements, ref_prefix="specific-job",
                    scoring_version="candidate-score-v1",
                )
                _insert_match(
                    connection, job_id="stale-job", profile_id="candidate",
                    profile_version="stale-career-profile-version", score=91.0,
                    requirements=_requirements(("Linux", "stale-job:linux")),
                    ref_prefix="stale-job", scoring_version="stale-score-version",
                )
                _insert_match(
                    connection, job_id="foreign-job", profile_id="foreign",
                    profile_version=foreign_version, score=95.0,
                    requirements=_requirements(("Linux", "foreign-job:linux")),
                    ref_prefix="foreign-job", scoring_version="foreign-score-v1",
                )

                for job_id in ("hidden-job", "blacklisted-job"):
                    _insert_match(
                        connection, job_id=job_id, profile_id="candidate",
                        profile_version=candidate_version, score=70.0,
                        requirements=_requirements(("Linux", f"{job_id}:linux")),
                        ref_prefix=job_id, scoring_version="candidate-score-v1",
                    )

            set_job_disposition(store, "candidate", "hidden-job", "HIDDEN", "synthetic-visibility-hidden")
            set_company_preference(store, "candidate", "synthetic-blacklisted-company",
                                   "BLACKLISTED", "synthetic-visibility-blacklisted")

            with store.engine.connect() as connection:
                before = {table.name: [dict(row) for row in connection.execute(select(table)).mappings()]
                          for table in m.metadata.sorted_tables}

            app = create_app(
                store, "http://127.0.0.1:1", root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True,
            )
            external_requests = []
            blocked_writes = []
            submission_requests = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated comparison API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    delayed_jobs = []
                    delayed_comparisons = []
                    hold_comparison = False
                    fail_jobs_refresh = False

                    def local_read_only(route):
                        nonlocal fail_jobs_refresh
                        request = route.request
                        parsed = urlsplit(request.url)
                        path = parsed.path.lower()
                        if parsed.netloc != urlsplit(origin).netloc:
                            external_requests.append(request.url)
                            route.abort()
                        elif any(token in path for token in (
                            "/submit", "/mock-run", "/applications/submit", "/apply",
                        )):
                            submission_requests.append((request.method, request.url))
                            route.abort()
                        elif (path == "/jobs" and request.method == "GET" and
                              parse_qs(parsed.query).get("title") == ["Systems"]):
                            delayed_jobs.append(route)
                        elif (fail_jobs_refresh and path == "/jobs" and request.method == "GET" and
                              parse_qs(parsed.query).get("date_window") == ["LAST_HOUR"]):
                            fail_jobs_refresh = False
                            route.fulfill(status=503, json={"detail": "Synthetic Jobs refresh unavailable"})
                        elif (request.method == "POST" and
                              parsed.path == "/profiles/candidate/search-profiles/candidate-search/jobs/compare"):
                            if hold_comparison:
                                delayed_comparisons.append(route)
                            else:
                                route.continue_()
                        elif request.method not in {"GET", "HEAD", "OPTIONS"}:
                            blocked_writes.append((request.method, request.url))
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_read_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'candidate')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("candidate")

                    search = page.get_by_label("Saved search profile", exact=True)
                    search.select_option("candidate-search")
                    open_job_tools(page)
                    expect(page.locator(".job-card").filter(
                        has_text="Cloud Systems Engineer")).to_be_visible()
                    expect(page.locator(".job-card").filter(
                        has_text="Cloud Platform Engineer")).to_be_visible()

                    first = page.get_by_role(
                        "checkbox", name="Compare Cloud Systems Engineer at Synthetic Comparison Co.", exact=True,
                    )
                    second = page.get_by_role(
                        "checkbox", name="Compare Cloud Platform Engineer at Synthetic Comparison Co.", exact=True,
                    )
                    first.check()
                    compare = page.get_by_role(
                        "button", name="Compare selected jobs", exact=True,
                    )
                    expect(compare).to_be_disabled()
                    second.check()
                    expect(compare).to_be_enabled()
                    with page.expect_response(lambda response:
                        response.url.endswith('/candidate-search/jobs/compare') and
                        response.request.method == 'POST') as comparison_event:
                        compare.click()
                    self.assertEqual(comparison_event.value.status, 200, comparison_event.value.text())

                    workspace = page.get_by_role("region", name="Compare saved job evidence", exact=True)
                    expect(workspace).to_be_visible()
                    expect(workspace).to_contain_text("Cloud Systems Engineer")
                    expect(workspace).to_contain_text("82")
                    expect(workspace).to_contain_text("shared-job:approved-skills")
                    expect(workspace).to_contain_text("Cloud Platform Engineer")
                    expect(workspace).to_contain_text("74")
                    expect(workspace).to_contain_text("specific-job:approved-skills")
                    shared = workspace.get_by_role(
                        "region", name="Shared observed requirements", exact=True,
                    )
                    expect(shared).to_contain_text("linux")
                    expect(shared).to_contain_text("shared-job:requirements")
                    specific = workspace.get_by_role(
                        "region", name="Job-specific observed requirements", exact=True,
                    )
                    expect(specific).to_contain_text("aws")
                    expect(specific).to_contain_text("shared-job:requirements")
                    expect(specific).to_contain_text("kubernetes")
                    expect(specific).to_contain_text("specific-job:requirements")
                    expect(workspace).not_to_contain_text("Cloud Stale Engineer")
                    expect(workspace).not_to_contain_text("Cloud Foreign Engineer")

                    stale_selection = page.get_by_role(
                        "checkbox", name="Compare Cloud Stale Engineer at Synthetic Comparison Co.", exact=True,
                    )
                    expect(stale_selection).to_have_count(0)
                    foreign_selection = page.get_by_role(
                        "checkbox", name="Compare Cloud Foreign Engineer at Synthetic Comparison Co.", exact=True,
                    )
                    expect(foreign_selection).to_have_count(0)

                    # Temporary view opt-ins travel with the mounted comparison,
                    # and every visibility change discards the previous selection.
                    hidden = page.get_by_role("checkbox", name=(
                        "Compare Cloud Hidden Engineer at Synthetic Comparison Co."), exact=True)
                    blacklisted = page.get_by_role("checkbox", name=(
                        "Compare Cloud Blacklisted Engineer at Synthetic Blacklisted Co."), exact=True)
                    show_hidden = page.get_by_label("Show hidden and not interested", exact=True)
                    show_blacklisted = page.get_by_label("Show blacklisted companies", exact=True)
                    expect(hidden).to_have_count(0)
                    expect(blacklisted).to_have_count(0)
                    for hidden_on, blacklisted_on, choice, selected_ids in (
                        (True, False, hidden, ["shared-job", "hidden-job"]),
                        (True, True, blacklisted, ["shared-job", "blacklisted-job"]),
                        (False, True, blacklisted, ["shared-job", "blacklisted-job"]),
                        (False, False, second, ["shared-job", "specific-job"]),
                    ):
                        with self.subTest(include_dismissed=hidden_on, include_blacklisted=blacklisted_on):
                            show_hidden.set_checked(hidden_on)
                            show_blacklisted.set_checked(blacklisted_on)
                            expect(compare).to_be_disabled()
                            expect(hidden).to_have_count(1 if hidden_on else 0)
                            expect(blacklisted).to_have_count(1 if blacklisted_on else 0)
                            first.check()
                            choice.check()
                            with page.expect_response(lambda response:
                                    response.url.endswith('/candidate-search/jobs/compare')
                                    and response.request.method == 'POST') as visible_comparison:
                                compare.click()
                            response = visible_comparison.value
                            self.assertEqual(response.status, 200, response.text())
                            body = response.request.post_data_json
                            self.assertEqual(set(body), {"job_ids", "membership_context"})
                            self.assertEqual(body["job_ids"], selected_ids)
                            membership = body["membership_context"]
                            self.assertEqual(membership["version"], 2)
                            self.assertEqual(membership["profile_id"], "candidate")
                            self.assertEqual(membership["search_profile_id"], "candidate-search")
                            self.assertIs(membership["query"].get("include_dismissed", False), hidden_on)
                            self.assertIs(membership["query"]["include_blacklisted"], blacklisted_on)
                            self.assertEqual([job["job_id"] for job in response.json()["jobs"]], selected_ids)

                    open_job_filters(page)
                    title_filter = page.get_by_role("searchbox", name="Job title", exact=True)
                    # Both jobs still match the changed text. An older result must not reappear.
                    hold_comparison = True
                    compare.click()
                    expect(workspace.get_by_text("Comparing selected jobs…", exact=True)).to_be_visible()
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == "/jobs" and
                            parse_qs(urlsplit(response.url).query).get("title") == ["Cloud"]):
                        title_filter.fill("Cloud")
                    expect(first).not_to_be_checked()
                    expect(second).not_to_be_checked()
                    self.assertEqual(len(delayed_comparisons), 1)
                    with page.expect_response(lambda response:
                            response.url.endswith('/candidate-search/jobs/compare') and
                            response.request.method == 'POST') as delayed:
                        delayed_comparisons[0].continue_()
                    self.assertEqual(delayed.value.status, 200, delayed.value.text())
                    expect(workspace.get_by_label("Job comparison results", exact=True)).to_have_count(0)

                    hold_comparison = False
                    # A slow, narrower GET must never replace the newer view or its accepted context.
                    def systems_only(request):
                        parsed = urlsplit(request.url)
                        return parsed.path == "/jobs" and parse_qs(parsed.query).get("title") == ["Systems"]

                    with page.expect_request(systems_only):
                        title_filter.fill("Systems")
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == "/jobs" and
                            parse_qs(urlsplit(response.url).query).get("title") == ["Engineer"]):
                        title_filter.fill("Engineer")
                    expect(second).to_be_visible()
                    self.assertEqual(len(delayed_jobs), 1)
                    with page.expect_response(systems_only) as delayed_list:
                        delayed_jobs[0].continue_()
                    self.assertEqual(delayed_list.value.status, 200)
                    delayed_list.value.finished()
                    first.check()
                    second.check()
                    with page.expect_response(lambda response:
                            response.url.endswith('/candidate-search/jobs/compare') and
                            response.request.method == 'POST') as latest:
                        compare.click()
                    self.assertEqual(latest.value.status, 200, latest.value.text())
                    self.assertEqual(latest.value.request.post_data_json["membership_context"]["query"]["title"],
                                     "Engineer")

                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == "/jobs" and
                            parse_qs(urlsplit(response.url).query).get("date_window") == ["LAST_HOUR"]) as current_window:
                        page.get_by_label("Posted within", exact=True).select_option("LAST_HOUR")
                    listed_ids = {job["id"] for job in current_window.value.json()["jobs"]}
                    self.assertTrue({"shared-job", "specific-job"} <= listed_ids)
                    expect(first).not_to_be_checked()
                    expect(second).not_to_be_checked()
                    first.check()
                    second.check()
                    with (patch("services.discovery.jobs_query_policy.datetime", wraps=datetime) as compare_clock,
                          patch("apps.api.main.datetime", wraps=datetime) as jobs_clock):
                        compare_clock.now.return_value = jobs_clock.now.return_value = posting_time + timedelta(hours=2)
                        with page.expect_response(lambda response:
                                response.url.endswith('/candidate-search/jobs/compare') and
                                response.request.method == 'POST') as expired:
                            compare.click()
                        self.assertEqual(expired.value.status, 409, expired.value.text())
                        self.assertEqual(expired.value.json()["detail"]["code"], "JOB_COMPARISON_STALE_VIEW")
                        refresh_jobs = page.get_by_role("button", name="Refresh Jobs results", exact=True)

                        def last_hour_jobs(response):
                            parsed = urlsplit(response.url)
                            return parsed.path == "/jobs" and parse_qs(parsed.query).get("date_window") == ["LAST_HOUR"]

                        fail_jobs_refresh = True
                        with page.expect_response(last_hour_jobs) as failed_refresh:
                            refresh_jobs.click()
                        self.assertEqual(failed_refresh.value.status, 503)
                        expect(page.get_by_text("Synthetic Jobs refresh unavailable", exact=False)).to_be_visible()
                        expect(refresh_jobs).to_be_visible()
                        expect(page.locator(".job-card")).to_have_count(0)
                        expect(first).to_have_count(0)
                        expect(second).to_have_count(0)
                        with page.expect_response(last_hour_jobs) as refresh:
                            refresh_jobs.click()
                        self.assertEqual(refresh.value.status, 200)
                        self.assertEqual(refresh.value.json()["jobs"], [])
                        expect(page.get_by_text("Synthetic Jobs refresh unavailable", exact=False)).to_have_count(0)
                        expect(refresh_jobs).to_have_count(0)
                        expect(first).to_have_count(0)
                        expect(second).to_have_count(0)

                    self.assertEqual(blocked_writes, [])
                    self.assertEqual(external_requests, [])
                    self.assertEqual(submission_requests, [])
                    with store.engine.connect() as connection:
                        after = {table.name: [dict(row) for row in connection.execute(select(table)).mappings()]
                                 for table in m.metadata.sorted_tables}
                    self.assertEqual(after, before)
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated comparison API did not stop")


if __name__ == "__main__":
    unittest.main()
