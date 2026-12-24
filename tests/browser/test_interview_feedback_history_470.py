"""Mounted interview delivery & content feedback history browser acceptance (#470 / MJ-REF-059)."""
from copy import deepcopy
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
from services.career_profile.interview_preparation import create_interview_prep_pack
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
OTHER_PROFILE_ID = "other"
JOB_ONE_ID = "interview-feedback-470-job-one"
JOB_TWO_ID = "interview-feedback-470-job-two"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class InterviewFeedbackHistory470BrowserTests(unittest.TestCase):
    def capture(self, page, name):
        # Optional evidence capture: set MJOBS_470_SCREENSHOT_DIR to an existing directory outside the repository.
        directory = os.environ.get("MJOBS_470_SCREENSHOT_DIR")
        if directory:
            page.screenshot(path=str(Path(directory) / f"{name}.png"), full_page=True)

    def test_timed_feedback_longitudinal_history_privacy_and_deletion_propagation(self):
        external_requests = []
        submission_requests = []
        with tempfile.TemporaryDirectory(prefix="mjobs-interview-feedback-470-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'interview.sqlite').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")

            profile = deepcopy(PROFILE)
            profile["id"] = PROFILE_ID
            profile["name"] = "Synthetic interview profile"
            profile["facts"] = [{
                "id": "interview-feedback-470-fact-one",
                "text": "Led a synthetic database migration to reduce recurring outages.",
                "kind": "accomplishment",
                "source": "Synthetic interview fixture",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }]
            store.save_profile(profile)

            other = deepcopy(PROFILE)
            other["id"] = OTHER_PROFILE_ID
            other["name"] = "Other synthetic interview profile"
            other["facts"] = [{
                "id": "interview-feedback-470-fact-two",
                "text": "Improved synthetic Linux incident runbooks for practice.",
                "kind": "accomplishment",
                "source": "Synthetic second-profile fixture",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }]
            store.save_profile(other)

            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "interview-feedback-470-company",
                    "name": "Synthetic Practice Systems",
                    "domain": "practice.example.test",
                })
                for job_id, title, skills in (
                    (JOB_ONE_ID, "Synthetic Platform Reliability Engineer", ["Python", "PostgreSQL"]),
                    (JOB_TWO_ID, "Synthetic Linux Systems Engineer", ["Linux", "operations"]),
                ):
                    upsert(connection, m.jobs, {
                        "id": job_id,
                        "company_id": "interview-feedback-470-company",
                        "requisition": job_id,
                        "title": title,
                        "description": f"Synthetic role for {', '.join(skills)}.",
                        "skills": skills,
                        "location": "Remote",
                        "remote_type": "REMOTE",
                        "attributes": {},
                    })
                    upsert(connection, m.routes, {
                        "id": f"route-{job_id}",
                        "job_id": job_id,
                        "company_id": "interview-feedback-470-company",
                        "provider": "fixture",
                        "tenant": "interview-feedback-470",
                        "requisition": job_id,
                        "url": f"https://jobs.example.test/{job_id}",
                    })

            for profile_id in (PROFILE_ID, OTHER_PROFILE_ID):
                for job_id in (JOB_ONE_ID, JOB_TWO_ID):
                    pack = create_interview_prep_pack(store, profile_id, job_id, [])
                    self.assertTrue(pack["questions"], "Synthetic job should produce practice prompts")

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(
                store, "http://127.0.0.1:1", root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), "Interview feedback isolated API did not stop")

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Interview feedback isolated API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context = browser.new_context(viewport={"width": 1280, "height": 800})
                        try:
                            context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture');")

                            def local_only(route):
                                request = route.request
                                parsed = urlsplit(request.url)
                                if parsed.scheme != "http" or parsed.netloc != urlsplit(origin).netloc:
                                    external_requests.append((request.method, parsed.netloc, parsed.path))
                                    route.abort()
                                    return
                                if re.search(r"submit|submission", parsed.path, re.IGNORECASE) or (
                                    request.method != "GET"
                                    and re.search(r"/applications(?:/|$)|/ats(?:/|$)", parsed.path, re.IGNORECASE)
                                ):
                                    submission_requests.append((request.method, parsed.path))
                                    route.abort()
                                    return
                                route.continue_()

                            context.route("**/*", local_only)
                            page = context.new_page()
                            page.set_default_timeout(10000)
                            page.goto(origin, wait_until="domcontentloaded")

                            def open_job(profile_id, job_id, title):
                                if page.get_by_label("Active profile", exact=True).input_value() != profile_id:
                                    page.get_by_label("Active profile", exact=True).select_option(profile_id)
                                page.get_by_role("navigation", name="Main navigation").get_by_role(
                                    "button", name=re.compile(r"^Jobs"),
                                ).click()
                                page.locator(".job-card").filter(has_text=title).first.click()
                                prep = page.get_by_role("region", name="Interview preparation", exact=True)
                                expect(prep.get_by_text(f"Job ID: {job_id}", exact=True)).to_be_visible()
                                expect(prep.get_by_role("article", name=re.compile(r"Interview prep pack version"))).to_be_visible()
                                return prep

                            def create_stopped_session(prep, answer):
                                prep.get_by_role("checkbox").first.check()
                                prep.get_by_role("button", name="Start text-only practice session", exact=True).click()
                                active = prep.get_by_role("article", name=re.compile(r"^Practice session ")).filter(
                                    has=page.get_by_role("button", name="Stop practice session", exact=True),
                                )
                                expect(active).to_have_count(1)
                                session_label = active.get_attribute("aria-label")
                                active.locator("textarea:not([readonly])").first.fill(answer)
                                active.get_by_role("button", name="Stop practice session", exact=True).click()
                                return prep.get_by_role("article", name=session_label, exact=True)

                            feedback_key = f"mjobs.mock-interview-feedback.v1:{PROFILE_ID}:{JOB_ONE_ID}"
                            sessions_key = f"mjobs.mock-interview.v1:{PROFILE_ID}:{JOB_ONE_ID}"

                            prep = open_job(PROFILE_ID, JOB_ONE_ID, "Synthetic Platform Reliability Engineer")

                            # 1. Untimed session keeps pace/filler honestly unavailable while observing rubric evidence.
                            ans_one = "I led the database migration because outages mattered."
                            s1 = create_stopped_session(prep, ans_one)
                            s1.get_by_role("button", name="Evaluate local feedback", exact=True).click()
                            expect(s1).to_contain_text("pace unavailable — Complete, non-overlapping segment timing is unavailable.")
                            expect(s1).to_contain_text("filler unavailable — Complete, non-overlapping segment timing is unavailable.")
                            expect(s1).to_contain_text("structure:answer-1 lexical evidence observed")
                            expect(s1).to_contain_text("rubric mj-local-practice version 1")

                            # 2. Second session rejects mismatched and missing-timestamp WebVTT without mutating storage.
                            ans_two = "Um, I led the migration because outages mattered."
                            s2 = create_stopped_session(prep, ans_two)
                            transcript_box = s2.get_by_label("Optional timed transcript (WebVTT)")
                            transcript_box.fill("WEBVTT\n\n00:00:00.000 --> 00:00:12.000\nA different response.")
                            s2.get_by_role("button", name="Evaluate local feedback", exact=True).click()
                            expect(prep.get_by_role("alert")).to_contain_text("cue text must exactly match each saved response")
                            stored_after_mismatch = page.evaluate("key => localStorage.getItem(key)", feedback_key)
                            self.assertEqual(len(page.evaluate("v => JSON.parse(v)", stored_after_mismatch)), 1)

                            transcript_box.fill("WEBVTT\n\nMissing timestamps line")
                            s2.get_by_role("button", name="Evaluate local feedback", exact=True).click()
                            expect(prep.get_by_role("alert")).to_contain_text("valid start and end times")
                            self.assertEqual(
                                page.evaluate("key => localStorage.getItem(key)", feedback_key),
                                stored_after_mismatch,
                            )

                            # 3. Low-quality timed WebVTT gates delivery metrics while preserving rubric observations.
                            valid_vtt = f"WEBVTT\n\n00:00:00.000 --> 00:00:12.000\n{ans_two}"
                            transcript_box.fill(valid_vtt)
                            s2.get_by_label("Transcript quality").select_option("LOW")
                            s2.get_by_role("button", name="Evaluate local feedback", exact=True).click()
                            expect(s2).to_contain_text("pace unavailable — Transcript quality is not marked high.")
                            expect(s2).to_contain_text("structure:answer-1 lexical evidence observed")
                            expect(s2).not_to_contain_text("pace 40 WORDS_PER_MINUTE")

                            # 4. Clearing transcript resets quality to HIGH; valid WebVTT persists timed pace/filler.
                            s2.get_by_role("button", name="Clear transcript text", exact=True).click()
                            transcript_box.fill(valid_vtt)
                            expect(s2.get_by_label("Transcript quality")).to_have_value("HIGH")
                            s2.get_by_role("button", name="Evaluate local feedback", exact=True).click()
                            expect(s2).to_contain_text("pace 40 WORDS_PER_MINUTE")
                            expect(s2).to_contain_text("filler 1 COUNT")
                            expect(s2).to_contain_text("0-12000ms")

                            # Feedback storage never retains raw answer or transcript wording.
                            stored_json = page.evaluate("key => localStorage.getItem(key)", feedback_key)
                            self.assertNotIn(ans_one, stored_json)
                            self.assertNotIn(ans_two, stored_json)
                            self.assertNotIn("WEBVTT", stored_json)

                            # 5. Longitudinal history lists both sessions with rubric metadata, timings, and uncertainty.
                            history = prep.get_by_role("region", name="Local interview feedback history", exact=True)
                            expect(history.locator("li")).to_have_count(2)
                            expect(history).to_contain_text("Pace: 40 WPM")
                            expect(history).to_contain_text("Filler: 1")
                            expect(history).to_contain_text("Pace: unavailable")
                            expect(history).to_contain_text("Complete, non-overlapping segment timing is unavailable.")
                            expect(history).to_contain_text("rubric mj-local-practice v1")
                            expect(history).to_contain_text("0-12000ms")

                            # Desktop viewport fits without horizontal overflow.
                            self.assertLessEqual(
                                page.evaluate("document.documentElement.scrollWidth"),
                                page.evaluate("window.innerWidth"),
                            )

                            self.capture(page, "desktop-history")

                            # 6. Reload restores longitudinal history; other job/profile stay isolated.
                            page.reload(wait_until="domcontentloaded")
                            prep = open_job(PROFILE_ID, JOB_ONE_ID, "Synthetic Platform Reliability Engineer")
                            history = prep.get_by_role("region", name="Local interview feedback history", exact=True)
                            expect(history.locator("li")).to_have_count(2)

                            other_job_prep = open_job(PROFILE_ID, JOB_TWO_ID, "Synthetic Linux Systems Engineer")
                            expect(other_job_prep.get_by_role(
                                "region", name="Local interview feedback history", exact=True,
                            )).to_have_count(0)
                            other_profile_prep = open_job(OTHER_PROFILE_ID, JOB_ONE_ID, "Synthetic Platform Reliability Engineer")
                            expect(other_profile_prep.get_by_role(
                                "region", name="Local interview feedback history", exact=True,
                            )).to_have_count(0)

                            # 7. Deletion propagation: deleting session 1 removes only its feedback entry.
                            prep = open_job(PROFILE_ID, JOB_ONE_ID, "Synthetic Platform Reliability Engineer")
                            articles = prep.get_by_role("article", name=re.compile(r"^Practice session "))
                            articles.filter(has_text=ans_one).get_by_role(
                                "button", name="Delete session", exact=True,
                            ).click()
                            history = prep.get_by_role("region", name="Local interview feedback history", exact=True)
                            expect(history.locator("li")).to_have_count(1)
                            expect(history).to_contain_text("Pace: 40 WPM")

                            # Deleting feedback from session 2 clears history while preserving session text.
                            articles.filter(has_text=ans_two).get_by_role(
                                "button", name="Delete local feedback", exact=True,
                            ).click()
                            expect(prep.get_by_role(
                                "region", name="Local interview feedback history", exact=True,
                            )).to_have_count(0)
                            self.assertIsNone(page.evaluate("key => localStorage.getItem(key)", feedback_key))
                            self.assertIn(ans_two, page.evaluate("key => localStorage.getItem(key)", sessions_key))

                            # 8. Mobile viewport check (390x844): feedback history and controls do not overflow.
                            articles.filter(has_text=ans_two).get_by_role(
                                "button", name="Evaluate local feedback", exact=True,
                            ).click()
                            page.set_viewport_size({"width": 390, "height": 844})
                            history = prep.get_by_role("region", name="Local interview feedback history", exact=True)
                            history.scroll_into_view_if_needed()
                            expect(history).to_be_visible()
                            self.assertLessEqual(
                                page.evaluate("document.documentElement.scrollWidth"),
                                page.evaluate("window.innerWidth"),
                            )

                            self.capture(page, "mobile-history")

                            self.assertFalse(external_requests, "Interview feedback attempted external traffic")
                            self.assertEqual(submission_requests, [], "Interview feedback attempted submission")
                        finally:
                            context.close()
                    finally:
                        browser.close()
            finally:
                stop_server()
                sock.close()
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
