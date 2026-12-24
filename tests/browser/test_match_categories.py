"""Connected browser proof for persisted-score match categories."""
import copy
from pathlib import Path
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
from packages.persistence.store import Store
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class MatchCategoriesBrowserTests(unittest.TestCase):
    def test_job_cards_and_detail_follow_profile_score_after_reload(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-match-categories-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'categories.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            salary_profile = copy.deepcopy(PROFILE)
            salary_profile["preferences"] = {
                **salary_profile.get("preferences", {}),
                "salary_expectations": "USD 90000-110000 annually",
            }
            store.save_profile(salary_profile)
            second_profile = copy.deepcopy(PROFILE)
            second_profile.update(id="second-profile", name="Second Profile",
                                  email="second@example.test")
            store.save_profile(second_profile)

            scored = capture_manual_job(store, {
                "request_id": "match-category-scored",
                "title": "Synthetic scored role",
                "company": "Synthetic Company",
                "description": "Windows Server and Active Directory support.",
                "reference_url": "https://jobs.example.test/scored",
                "application_url": "https://apply.example.test/scored",
                "source_details": {},
            })["job"]
            unscored = capture_manual_job(store, {
                "request_id": "match-category-unscored",
                "title": "Synthetic unscored role",
                "company": "Synthetic Company",
                "description": "No match has been calculated for this posting.",
                "reference_url": "https://jobs.example.test/unscored",
                "application_url": "https://apply.example.test/unscored",
                "source_details": {},
            })["job"]
            measured_zero = capture_manual_job(store, {
                "request_id": "match-category-measured-zero",
                "title": "Synthetic measured zero role",
                "company": "Synthetic Company",
                "description": "Kubernetes experience is required.",
                "reference_url": "https://jobs.example.test/measured-zero",
                "application_url": "https://apply.example.test/measured-zero",
                "source_details": {},
            })["job"]
            unavailable = capture_manual_job(store, {
                "request_id": "match-category-zero-weight",
                "title": "Synthetic zero-weight role",
                "company": "Synthetic Company",
                "description": "No detected skills are available for comparison.",
                "reference_url": "https://jobs.example.test/zero-weight",
                "application_url": "https://apply.example.test/zero-weight",
                "source_details": {},
            })["job"]
            no_coverage = capture_manual_job(store, {
                "request_id": "match-category-no-coverage",
                "title": "Synthetic missing-score role",
                "company": "Synthetic Company",
                "description": "A saved match without scoring details.",
                "reference_url": "https://jobs.example.test/no-coverage",
                "application_url": "https://apply.example.test/no-coverage",
                "source_details": {},
            })["job"]
            with store.engine.begin() as connection:
                connection.execute(m.jobs.update().where(m.jobs.c.id == scored["id"]).values(
                    attributes={**scored["attributes"], "salary_min": 100000,
                                "salary_max": 120000, "salary_period": "YEAR",
                                "salary_currency": "USD", "salary_source": "EMPLOYER_PROVIDED"}
                ))
            recalculate(store, "fixture")
            recalculate(store, "second-profile")
            with store.engine.begin() as connection:
                for profile_id, score in (("fixture", 94), ("second-profile", 95)):
                    connection.execute(m.matches.update().where(
                        m.matches.c.job_id == scored["id"],
                        m.matches.c.profile_id == profile_id,
                    ).values(score=score))
                connection.execute(m.matches.delete().where(
                    m.matches.c.job_id == unscored["id"],
                ))
                # This current match has no possible skill weight. The API
                # projects it with score=null; the separate positive-denominator
                # row below proves an actual zero remains 0%.
                unavailable_match = connection.execute(select(m.matches.c.components).where(
                    m.matches.c.job_id == unavailable["id"],
                    m.matches.c.profile_id == "fixture",
                )).scalar_one()
                unavailable_components = dict(unavailable_match)
                unavailable_coverage = dict(unavailable_components["skill_evidence_coverage"])
                self.assertEqual(unavailable_coverage["possible_weight"], 0)
                unavailable_coverage["percentage"] = None
                unavailable_components["skill_evidence_coverage"] = unavailable_coverage
                connection.execute(m.matches.update().where(
                    m.matches.c.job_id == unavailable["id"],
                    m.matches.c.profile_id == "fixture",
                ).values(components=unavailable_components))
                zero_match = connection.execute(select(m.matches.c.components).where(
                    m.matches.c.job_id == measured_zero["id"],
                    m.matches.c.profile_id == "fixture",
                )).scalar_one()
                zero_components = dict(zero_match)
                zero_coverage = dict(zero_components["skill_evidence_coverage"])
                zero_coverage.update(covered_weight=0, possible_weight=1, percentage=0)
                zero_components["skill_evidence_coverage"] = zero_coverage
                connection.execute(m.matches.update().where(
                    m.matches.c.job_id == measured_zero["id"],
                    m.matches.c.profile_id == "fixture",
                ).values(score=0, components=zero_components))
                # A legacy/partial saved match: null score and no coverage component.
                connection.execute(m.matches.update().where(
                    m.matches.c.job_id == no_coverage["id"],
                    m.matches.c.profile_id == "fixture",
                ).values(score=None, components={}))

            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated match-categories API did not start")
                    time.sleep(0.02)

                external = []
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_viewport_size({"width": 1280, "height": 900})
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_text("External submission OFF", exact=True)).to_be_visible()

                    scored_card = page.locator(".job-card").filter(
                        has_text="Synthetic scored role")
                    unscored_card = page.locator(".job-card").filter(
                        has_text="Synthetic unscored role")
                    zero_card = page.locator(".job-card").filter(
                        has_text="Synthetic measured zero role")
                    unavailable_card = page.locator(".job-card").filter(
                        has_text="Synthetic zero-weight role")
                    no_coverage_card = page.locator(".job-card").filter(
                        has_text="Synthetic missing-score role")
                    expect(scored_card).to_contain_text("94/100 — Excellent Match")
                    expect(scored_card.locator(".job-ledger-score-reason")).to_have_count(0)
                    expect(unscored_card).to_contain_text("Unscored")
                    expect(unscored_card.locator(".job-ledger-score-reason")).to_have_text(
                        "Not matched yet — Refresh matches")
                    expect(unavailable_card.locator(".job-ledger-score-reason")).to_have_text(
                        "No detected skills")
                    expect(no_coverage_card.locator(".job-ledger-score-reason")).to_have_text(
                        "Match data incomplete — Refresh matches")
                    for card, reason in (
                        (unscored_card, "Not matched yet — Refresh matches"),
                        (unavailable_card, "No detected skills"),
                        (no_coverage_card, "Match data incomplete — Refresh matches"),
                    ):
                        described = card.evaluate(
                            """el => (el.getAttribute('aria-describedby') || '')
                                .split(/\\s+/).filter(Boolean)
                                .map(id => document.getElementById(id)?.textContent || '')
                                .join(' ')"""
                        )
                        self.assertIn(reason, described)
                    for category in ("Exceptional", "Excellent", "Strong", "Possible", "Weak", "Poor"):
                        expect(unscored_card).not_to_contain_text(category)

                    def check_reason_layout(width, height):
                        page.set_viewport_size({"width": width, "height": height})
                        page.wait_for_timeout(100)
                        for card, reason in (
                            (unscored_card, "Not matched yet — Refresh matches"),
                            (unavailable_card, "No detected skills"),
                            (no_coverage_card, "Match data incomplete — Refresh matches"),
                        ):
                            expect(card).to_be_visible()
                            reason_el = card.locator(".job-ledger-score-reason")
                            expect(reason_el).to_be_visible()
                            expect(reason_el).to_have_text(reason)
                            reason_box = reason_el.bounding_box()
                            card_box = card.bounding_box()
                            self.assertIsNotNone(reason_box)
                            self.assertIsNotNone(card_box)
                            self.assertGreaterEqual(reason_box["x"], card_box["x"] - 0.5)
                            self.assertLessEqual(
                                reason_box["x"] + reason_box["width"],
                                card_box["x"] + card_box["width"] + 0.5)
                            self.assertLessEqual(reason_box["x"] + reason_box["width"], width + 0.5)
                            self.assertLessEqual(
                                reason_box["y"] + reason_box["height"],
                                card_box["y"] + card_box["height"] + 0.5)
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"), width + 1)

                    check_reason_layout(1280, 900)
                    check_reason_layout(390, 844)
                    page.set_viewport_size({"width": 1280, "height": 900})

                    unscored_card.click()
                    detail = page.locator(".job-detail")
                    expect(detail).to_contain_text("Unscored")
                    explanation = detail.locator('section[aria-label="Match explanation"]')
                    expect(explanation).to_contain_text(
                        "Unscored — refresh matches to calculate a score.")
                    expect(explanation).not_to_contain_text("select a profile")
                    for category in ("Exceptional", "Excellent", "Strong", "Possible", "Weak", "Poor"):
                        expect(detail).not_to_contain_text(category)
                    unavailable_card.click()
                    expect(detail.locator(".big-score")).to_have_text("Unscored")
                    expect(detail.get_by_label("Base skill evidence coverage")).to_contain_text(
                        "No detected skills are available to compare")
                    no_coverage_card.click()
                    expect(detail.locator(".big-score")).to_have_text("Unscored")
                    expect(detail.locator('section[aria-label="Match explanation"]')).to_contain_text(
                        "Unscored — this saved match has no score or skill coverage yet; "
                        "refresh matches to recalculate.")
                    expect(detail.locator('section[aria-label="Match explanation"]')).not_to_contain_text(
                        "No detected skills")
                    for category in ("Exceptional", "Excellent", "Strong", "Possible", "Weak", "Poor"):
                        expect(detail).not_to_contain_text(category)
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(
                        "fixture")
                    unavailable_card = page.locator(".job-card").filter(
                        has_text="Synthetic zero-weight role")
                    unavailable_card.click()
                    expect(page.locator(".job-detail .big-score")).to_have_text("Unscored")
                    zero_card = page.locator(".job-card").filter(
                        has_text="Synthetic measured zero role")
                    expect(zero_card).to_contain_text("0/100 — Poor Match")
                    zero_card.click()
                    expect(page.locator(".job-detail .big-score")).to_contain_text("0/100 — Poor Match")
                    expect(page.locator(".job-detail .big-score")).not_to_contain_text(
                        "Unscored")
                    expect(page.locator(".job-detail").get_by_label(
                        "Base skill evidence coverage")).to_contain_text("0.00 / 1.00")
                    scored_card.click()
                    expect(detail.locator(".big-score")).to_have_text("94/100 — Excellent Match")
                    expect(detail.get_by_label("Additional fit signals")).to_contain_text(
                        "Salary expectation — ALIGNS")

                    page.get_by_label("Active profile", exact=True).select_option(
                        "second-profile")
                    expect(scored_card).to_contain_text("95/100 — Exceptional Match")
                    scored_card.click()
                    expect(detail.locator(".big-score")).to_contain_text("95/100 — Exceptional Match")
                    expect(detail.get_by_label("Additional fit signals")).to_contain_text(
                        "Salary expectation — UNKNOWN")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(
                        "second-profile")
                    expect(scored_card).to_contain_text("95/100 — Exceptional Match")
                    scored_card.click()
                    expect(page.locator(".job-detail .big-score")).to_contain_text("95/100 — Exceptional Match")
                    expect(page.locator(".job-detail .big-score")).to_contain_text(
                        "Exceptional")

                    self.assertEqual(store.job(scored["id"], "fixture")["match"]["score"], 94)
                    self.assertEqual(
                        store.job(scored["id"], "second-profile")["match"]["score"], 95)
                    self.assertIsNone(store.job(unscored["id"], "fixture")["match"])
                    self.assertEqual(
                        store.job(unavailable["id"], "fixture")["match"]["components"]
                        ["skill_evidence_coverage"]["possible_weight"], 0)
                    self.assertEqual(external, [])
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                store.engine.dispose()
