"""Mounted mock-interview text, microphone opt-in, and scoped local history proof."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.career_profile.interview_preparation import create_interview_prep_pack
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
OTHER_PROFILE_ID = "other"
JOB_ONE_ID = "mock-interview-469-job-one"
JOB_TWO_ID = "mock-interview-469-job-two"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class MockInterviewSession469BrowserTests(unittest.TestCase):
    def test_text_answers_survive_denial_and_reopen_with_scoped_history(self):
        external_requests = []
        submission_requests = []
        with tempfile.TemporaryDirectory(prefix="mjobs-mock-interview-469-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'interview.sqlite').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")

            profile = deepcopy(PROFILE)
            profile["id"] = PROFILE_ID
            profile["name"] = "Synthetic interview profile"
            profile["facts"] = [{
                "id": "mock-interview-469-python-fact",
                "text": "Maintained synthetic Python support systems and documented a practice handoff.",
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
                "id": "mock-interview-469-linux-fact",
                "text": "Maintained synthetic Linux operations and documented a second practice handoff.",
                "kind": "accomplishment",
                "source": "Synthetic second-profile interview fixture",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }]
            store.save_profile(other)

            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "mock-interview-469-company",
                    "name": "Synthetic Practice Systems",
                    "domain": "practice.example.test",
                })
                for job_id, title, skills in (
                    (JOB_ONE_ID, "Synthetic Python Practice Engineer", ["Python", "support"]),
                    (JOB_TWO_ID, "Synthetic Linux Practice Engineer", ["Linux", "operations"]),
                ):
                    upsert(connection, m.jobs, {
                        "id": job_id,
                        "company_id": "mock-interview-469-company",
                        "requisition": job_id,
                        "title": title,
                        "description": f"Synthetic practice role for {', '.join(skills)}.",
                        "skills": skills,
                        "location": "Remote",
                        "remote_type": "REMOTE",
                        "attributes": {},
                    })
                    upsert(connection, m.routes, {
                        "id": f"route-{job_id}",
                        "job_id": job_id,
                        "company_id": "mock-interview-469-company",
                        "provider": "fixture",
                        "tenant": "mock-interview-469",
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
                self.assertFalse(thread.is_alive(), "Mock interview isolated API did not stop")

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Mock interview isolated API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context = browser.new_context()
                        try:
                            context.add_init_script("""
                              (() => {
                                localStorage.setItem('mjobs-profile', 'fixture');
                                const state = {mode: 'deny', calls: 0, recorderCount: 0,
                                  tracks: [], recorders: []};
                                Object.defineProperty(window, '__mockInterviewMedia',
                                  {configurable: false, value: state});
                                Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {
                                  configurable: true,
                                  value: async () => {
                                    state.calls += 1;
                                    if (state.mode === 'deny') {
                                      throw new DOMException('Synthetic denial', 'NotAllowedError');
                                    }
                                    const track = {stopped: false, stop() { this.stopped = true; },
                                      addEventListener() {}};
                                    state.tracks.push(track);
                                    return {getTracks: () => [track]};
                                  },
                                });
                                Object.defineProperty(window, 'MediaRecorder', {
                                  configurable: true,
                                  value: class SyntheticMediaRecorder {
                                    constructor(stream) {
                                      this.stream = stream;
                                      this.state = 'inactive';
                                      this.mimeType = 'audio/webm';
                                      this.ondataavailable = null;
                                      this.onerror = null;
                                      this.onstop = null;
                                      state.recorderCount += 1;
                                      state.recorders.push(this);
                                    }
                                    start() { this.state = 'recording'; }
                                    stop() {
                                      if (this.state !== 'recording') return;
                                      this.state = 'inactive';
                                      this.ondataavailable?.({data: new Blob(['synthetic audio'])});
                                      this.onstop?.(new Event('stop'));
                                    }
                                  },
                                });
                              })();
                            """)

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
                            page.set_default_timeout(8000)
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

                            def start_text_session(prep, answer):
                                question_checks = prep.get_by_role("checkbox")
                                self.assertGreater(question_checks.count(), 0)
                                question_checks.first.check()
                                prep.get_by_role("button", name="Start text-only practice session", exact=True).click()
                                # Saved sessions render newest-first, so select the new active
                                # session by its live stop control rather than display position.
                                active_session = prep.get_by_role("article", name=re.compile(r"^Practice session ")).filter(
                                    has=page.get_by_role("button", name="Stop practice session", exact=True),
                                )
                                expect(active_session).to_have_count(1)
                                session_label = active_session.get_attribute("aria-label")
                                self.assertTrue(session_label)
                                session = prep.get_by_role("article", name=session_label, exact=True)
                                response_box = session.locator("textarea:not([readonly])").first
                                expect(response_box).to_be_editable()
                                response_box.fill(answer)
                                expect(response_box).to_have_value(answer)
                                return session

                            prep = open_job(PROFILE_ID, JOB_ONE_ID, "Synthetic Python Practice Engineer")
                            privacy_text = prep.get_by_role("region", name="Private mock interview sessions", exact=True)
                            expect(privacy_text).to_contain_text("Text answers are stored only in this browser")
                            expect(privacy_text).to_contain_text("Audio is never requested unless you explicitly start it")
                            expect(privacy_text.get_by_role(
                                "button", name="Export audio recording", exact=True,
                            )).to_have_count(0)
                            self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 0)
                            self.assertEqual(page.evaluate("window.__mockInterviewMedia.recorderCount"), 0)

                            first_answer = "Synthetic text answer survives denied microphone permission."
                            first_session = start_text_session(prep, first_answer)
                            self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 0,
                                             "Starting text practice must not request microphone access")
                            first_session.get_by_role(
                                "button", name="Request microphone and start audio recording", exact=True,
                            ).click()
                            expect(first_session.get_by_role("status").filter(has_text=
                                "Microphone permission was denied. No audio was recorded; text responses remain saved."
                            )).to_be_visible()
                            expect(first_session.locator("textarea").first).to_have_value(first_answer)
                            first_key = f"mjobs.mock-interview.v1:{PROFILE_ID}:{JOB_ONE_ID}"
                            first_rows = page.evaluate("key => JSON.parse(localStorage.getItem(key))", first_key)
                            self.assertEqual(first_rows[0]["responses"][0]["text"], first_answer)
                            self.assertIsNone(first_rows[0]["stoppedAt"])
                            self.assertEqual(page.evaluate("window.__mockInterviewMedia.recorderCount"), 0)
                            first_session.get_by_role("button", name="Stop practice session", exact=True).click()

                            # A later saved session is prepended, with its own response and timestamps.
                            second_answer = "Second synthetic text answer keeps its own chronology."
                            second_session = start_text_session(prep, second_answer)
                            saved_rows = page.evaluate("key => JSON.parse(localStorage.getItem(key))", first_key)
                            self.assertEqual([row["responses"][0]["text"] for row in saved_rows],
                                             [second_answer, first_answer])
                            self.assertGreaterEqual(
                                datetime.fromisoformat(saved_rows[0]["startedAt"].replace("Z", "+00:00")),
                                datetime.fromisoformat(saved_rows[1]["startedAt"].replace("Z", "+00:00")),
                            )

                            # An explicit consent action is the first successful synthetic microphone request.
                            page.evaluate("window.__mockInterviewMedia.mode = 'allow'")
                            second_session.get_by_role(
                                "button", name="Request microphone and start audio recording", exact=True,
                            ).click()
                            expect(second_session.get_by_role("status").filter(has_text=
                                "Microphone recording is active"
                            )).to_be_visible()
                            self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 2)
                            self.assertEqual(page.evaluate("window.__mockInterviewMedia.recorderCount"), 1)
                            second_session.get_by_role("button", name="Stop audio recording", exact=True).click()
                            expect(second_session.get_by_role(
                                "button", name="Export audio recording", exact=True,
                            )).to_be_visible()
                            self.assertTrue(page.evaluate("window.__mockInterviewMedia.tracks[0].stopped"))
                            expect(second_session.locator("textarea").first).to_have_value(second_answer)

                            # A target transition clears the in-memory-only old audio export.
                            prep = open_job(PROFILE_ID, JOB_TWO_ID, "Synthetic Linux Practice Engineer")
                            expect(prep.get_by_role("region", name="Private mock interview sessions", exact=True)
                                   .get_by_role("article", name=re.compile(r"^Practice session "))).to_have_count(0)
                            expect(prep.get_by_role("button", name="Export audio recording", exact=True)).to_have_count(0)

                            # Rehydrated text remains, while a second explicitly started recording is
                            # stopped when the component changes target with recording still active.
                            prep = open_job(PROFILE_ID, JOB_ONE_ID, "Synthetic Python Practice Engineer")
                            second_session = prep.get_by_role("article", name=re.compile(r"^Practice session ")) \
                                .filter(has_text=second_answer)
                            expect(second_session.locator("textarea").first).to_have_value(second_answer)
                            second_session.get_by_role(
                                "button", name="Request microphone and start audio recording", exact=True,
                            ).click()
                            expect(second_session.get_by_role("status").filter(has_text=
                                "Microphone recording is active"
                            )).to_be_visible()
                            self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 3)
                            self.assertEqual(page.evaluate("window.__mockInterviewMedia.recorderCount"), 2)
                            prep = open_job(PROFILE_ID, JOB_TWO_ID, "Synthetic Linux Practice Engineer")
                            self.assertTrue(page.evaluate("window.__mockInterviewMedia.tracks[1].stopped"))
                            expect(prep.get_by_role("button", name="Export audio recording", exact=True)).to_have_count(0)

                            # A session under another job/profile gets an independent local-storage key.
                            job_two_answer = "Synthetic job two response remains isolated."
                            job_two_session = start_text_session(prep, job_two_answer)
                            job_two_session.get_by_role("button", name="Stop practice session", exact=True).click()
                            other_prep = open_job(OTHER_PROFILE_ID, JOB_ONE_ID,
                                                  "Synthetic Python Practice Engineer")
                            expect(other_prep.get_by_role(
                                "region", name="Private mock interview sessions", exact=True
                            ).get_by_role("article", name=re.compile(r"^Practice session "))).to_have_count(0)
                            other_answer = "Synthetic other-profile response remains isolated."
                            other_session = start_text_session(other_prep, other_answer)
                            other_session.get_by_role("button", name="Stop practice session", exact=True).click()

                            # Reload must restore the right profile/job key, not a stale in-memory view.
                            page.reload(wait_until="domcontentloaded")
                            prep = open_job(PROFILE_ID, JOB_ONE_ID, "Synthetic Python Practice Engineer")
                            sessions = prep.get_by_role("region", name="Private mock interview sessions", exact=True)
                            expect(sessions).to_contain_text(first_answer)
                            expect(sessions).to_contain_text(second_answer)
                            articles = sessions.get_by_role("article", name=re.compile(r"^Practice session "))
                            self.assertEqual(articles.count(), 2)
                            articles.filter(has_text=second_answer).get_by_role(
                                "button", name="Stop practice session", exact=True,
                            ).click()
                            # Deleting the older session only changes this exact profile/job key.
                            articles.filter(has_text=first_answer).get_by_role(
                                "button", name="Delete session", exact=True,
                            ).click()
                            expect(sessions).not_to_contain_text(first_answer)
                            expect(sessions).to_contain_text(second_answer)
                            page.reload(wait_until="domcontentloaded")
                            prep = open_job(PROFILE_ID, JOB_ONE_ID, "Synthetic Python Practice Engineer")
                            sessions = prep.get_by_role("region", name="Private mock interview sessions", exact=True)
                            expect(sessions).not_to_contain_text(first_answer)
                            expect(sessions).to_contain_text(second_answer)
                            self.assertEqual(sessions.get_by_role(
                                "article", name=re.compile(r"^Practice session ")).count(), 1)

                            job_two = open_job(PROFILE_ID, JOB_TWO_ID, "Synthetic Linux Practice Engineer")
                            expect(job_two).to_contain_text(job_two_answer)
                            other_scope = open_job(OTHER_PROFILE_ID, JOB_ONE_ID,
                                                   "Synthetic Python Practice Engineer")
                            expect(other_scope).to_contain_text(other_answer)
                            self.assertFalse(external_requests, "Interview practice attempted external traffic")
                            self.assertEqual(submission_requests, [], "Interview practice attempted submission")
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
