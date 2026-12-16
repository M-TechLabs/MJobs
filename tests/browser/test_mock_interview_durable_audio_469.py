"""Bounded witness: opt-in durable private mock-interview audio in real Chromium IndexedDB.

Synthetic media only: getUserMedia and MediaRecorder are replaced in the page, so no
operating-system microphone, user profile, external endpoint or real personal record is used.
"""
from copy import deepcopy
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
JOB_ID = "mock-interview-durable-469-job"
DB_NAME = "mjobs.private-audio.v1"
TEXT_KEY = f"mjobs.mock-interview.v1:{PROFILE_ID}:{JOB_ID}"

# Synthetic recorder: produces a fixed Blob on stop. No device access.
INIT_SCRIPT = """
(() => {
  localStorage.setItem('mjobs-profile', 'fixture');
  const state = {calls: 0, recorderCount: 0, tracks: []};
  Object.defineProperty(window, '__syntheticMedia', {configurable: false, value: state});
  Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {configurable: true, value: async () => {
    state.calls += 1;
    const track = {stopped: false, stop() { this.stopped = true; }, addEventListener() {}};
    state.tracks.push(track);
    return {getTracks: () => [track]};
  }});
  Object.defineProperty(window, 'MediaRecorder', {configurable: true, value: class {
    constructor(stream) { this.stream = stream; this.state = 'inactive'; this.mimeType = 'audio/webm';
      this.ondataavailable = null; this.onerror = null; this.onstop = null; state.recorderCount += 1; }
    start() { this.state = 'recording'; }
    stop() {
      if (this.state !== 'recording') return;
      this.state = 'inactive';
      this.ondataavailable?.({data: new Blob(['synthetic audio only'], {type: 'audio/webm'})});
      this.onstop?.(new Event('stop'));
    }
  }});
})();
"""

# Reads every clip record in the real browser IndexedDB, opening read-only without creating a store.
READ_CLIPS = """
() => new Promise((resolve, reject) => {
  const open = indexedDB.open('mjobs.private-audio.v1');
  open.onerror = () => reject(open.error);
  open.onsuccess = () => {
    const db = open.result;
    const req = db.transaction('clips', 'readonly').objectStore('clips').getAll();
    req.onsuccess = () => { db.close(); resolve(req.result.map(row => ({
      key: row.key, profileId: row.profileId, jobId: row.jobId, sessionId: row.sessionId,
      bytes: row.bytes, expiresAt: row.expiresAt}))); };
    req.onerror = () => reject(req.error);
  };
})
"""

# Moves every stored clip's expiry into the past, exactly as retention would after time passes.
EXPIRE_CLIPS = """
() => new Promise((resolve, reject) => {
  const open = indexedDB.open('mjobs.private-audio.v1');
  open.onerror = () => reject(open.error);
  open.onsuccess = () => {
    const db = open.result;
    const tx = db.transaction('clips', 'readwrite');
    const store = tx.objectStore('clips');
    const all = store.getAll();
    all.onsuccess = () => {
      for (const row of all.result) store.put({...row, expiresAt: '2000-01-01T00:00:00.000Z'});
    };
    tx.oncomplete = () => { db.close(); resolve(all.result.length); };
    tx.onerror = () => reject(tx.error);
  };
})
"""


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before the durable audio browser witness")
class MockInterviewDurableAudio469Tests(unittest.TestCase):
    def test_default_volatile_opt_in_reload_expiry_and_delete(self):
        external_requests = []
        with tempfile.TemporaryDirectory(prefix="mjobs-durable-audio-469-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'durable.sqlite').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = deepcopy(PROFILE)
            profile["id"] = PROFILE_ID
            profile["name"] = "Synthetic durable audio profile"
            profile["facts"] = [{
                "id": "durable-469-fact",
                "text": "Maintained synthetic Python support systems and documented a practice handoff.",
                "kind": "accomplishment",
                "source": "Synthetic durable audio fixture",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }]
            store.save_profile(profile)
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "durable-469-company", "name": "Synthetic Practice Systems",
                    "domain": "practice.example.test",
                })
                upsert(connection, m.jobs, {
                    "id": JOB_ID, "company_id": "durable-469-company", "requisition": JOB_ID,
                    "title": "Synthetic Python Practice Engineer",
                    "description": "Synthetic practice role for Python support.",
                    "skills": ["Python", "support"], "location": "Remote", "remote_type": "REMOTE",
                    "attributes": {},
                })
                upsert(connection, m.routes, {
                    "id": f"route-{JOB_ID}", "job_id": JOB_ID, "company_id": "durable-469-company",
                    "provider": "fixture", "tenant": "durable-469", "requisition": JOB_ID,
                    "url": f"https://jobs.example.test/{JOB_ID}",
                })
            pack = create_interview_prep_pack(store, PROFILE_ID, JOB_ID, [])
            self.assertTrue(pack["questions"])

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), "Durable audio witness API did not stop")

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Durable audio witness API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context = browser.new_context()
                        context.add_init_script(INIT_SCRIPT)

                        def local_only(route):
                            parsed = urlsplit(route.request.url)
                            if parsed.scheme != "http" or parsed.netloc != urlsplit(origin).netloc:
                                external_requests.append((route.request.method, parsed.netloc))
                                route.abort()
                                return
                            route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.goto(origin, wait_until="domcontentloaded")

                        def open_job():
                            page.get_by_role("navigation", name="Main navigation").get_by_role(
                                "button", name=re.compile(r"^Jobs")).click()
                            page.locator(".job-card").filter(has_text="Synthetic Python Practice Engineer").first.click()
                            prep = page.get_by_role("region", name="Interview preparation", exact=True)
                            expect(prep.get_by_role("article", name=re.compile(r"Interview prep pack version"))).to_be_visible()
                            return prep

                        def sessions_region(prep):
                            return prep.get_by_role("region", name="Private mock interview sessions", exact=True)

                        def start_session(prep, answer, durable):
                            prep.get_by_role("checkbox").first.check()
                            opt_in = prep.get_by_role("checkbox", name=re.compile(r"Keep audio recordings in this browser"))
                            expect(opt_in).not_to_be_checked()
                            if durable:
                                opt_in.check()
                            label = ("Start practice session with local audio" if durable
                                     else "Start text-only practice session")
                            prep.get_by_role("button", name=label, exact=True).click()
                            active = sessions_region(prep).get_by_role("article", name=re.compile(r"^Practice session ")).filter(
                                has=page.get_by_role("button", name="Stop practice session", exact=True))
                            expect(active).to_have_count(1)
                            article = sessions_region(prep).get_by_role(
                                "article", name=active.get_attribute("aria-label"), exact=True)
                            box = article.locator("textarea:not([readonly])").first
                            box.fill(answer)
                            expect(box).to_have_value(answer)
                            return article

                        def record_and_stop(article):
                            article.get_by_role("button", name="Request microphone and start audio recording", exact=True).click()
                            expect(article.get_by_role("status").filter(has_text="Microphone recording is active")).to_be_visible()
                            article.get_by_role("button", name="Stop audio recording", exact=True).click()

                        def stored_clips():
                            return page.evaluate(READ_CLIPS)

                        # 1. Default volatile: no durable record is created.
                        prep = open_job()
                        volatile_answer = "Synthetic volatile answer stays text-only by default."
                        volatile = start_session(prep, volatile_answer, durable=False)
                        record_and_stop(volatile)
                        expect(volatile.get_by_role("status").filter(
                            has_text="not been uploaded or saved in interview history")).to_be_visible()
                        expect(volatile.get_by_role("status").filter(has_text="Saved audio in this browser")).to_have_count(0)
                        self.assertEqual(stored_clips(), [], "Default volatile audio must not create a durable clip")
                        volatile.get_by_role("button", name="Stop practice session", exact=True).click()

                        # 2. Explicit per-session opt-in: the clip is stored, scoped to profile, job and session.
                        durable_answer = "Synthetic durable answer keeps audio after explicit opt-in."
                        durable = start_session(prep, durable_answer, durable=True)
                        record_and_stop(durable)
                        expect(durable.get_by_role("status").filter(has_text="Audio saved in this browser only")).to_be_visible()
                        clips = stored_clips()
                        self.assertEqual(len(clips), 1)
                        durable_session_id = clips[0]["sessionId"]
                        self.assertEqual((clips[0]["profileId"], clips[0]["jobId"]), (PROFILE_ID, JOB_ID))
                        self.assertGreater(clips[0]["bytes"], 0)
                        durable.get_by_role("button", name="Stop practice session", exact=True).click()

                        # 3. Reload readback: the durable clip is verified from IndexedDB, not component memory.
                        page.reload(wait_until="domcontentloaded")
                        prep = open_job()
                        region = sessions_region(prep)
                        durable = region.get_by_role("article", name=re.compile(r"^Practice session ")).filter(has_text=durable_answer)
                        expect(durable.get_by_role("status").filter(has_text="Saved audio in this browser")).to_be_visible()
                        expect(durable.get_by_role("button", name="Export saved audio", exact=True)).to_be_visible()
                        expect(region.get_by_role("article", name=re.compile(r"^Practice session ")).filter(
                            has_text=volatile_answer).get_by_role("status").filter(
                            has_text="Saved audio in this browser")).to_have_count(0)
                        expect(region).to_contain_text(volatile_answer)
                        self.assertEqual([c["sessionId"] for c in stored_clips()], [durable_session_id])

                        # 4. Deletion removes the durable clip for exactly that session.
                        durable.get_by_role("button", name="Delete session", exact=True).click()
                        expect(region).not_to_contain_text(durable_answer)
                        self.assertEqual(stored_clips(), [], "Deleting the session must delete its durable clip")
                        expect(region).to_contain_text(volatile_answer)

                        # 5. Expiry: a clip past its retention is pruned on the next reopen.
                        expiry_answer = "Synthetic expiring answer keeps text but loses expired audio."
                        expiring = start_session(prep, expiry_answer, durable=True)
                        record_and_stop(expiring)
                        expect(expiring.get_by_role("status").filter(has_text="Audio saved in this browser only")).to_be_visible()
                        expiring.get_by_role("button", name="Stop practice session", exact=True).click()
                        self.assertEqual(len(stored_clips()), 1)
                        self.assertEqual(page.evaluate("window.__syntheticMedia.calls"), 1)
                        self.assertTrue(page.evaluate("window.__syntheticMedia.tracks.every(track => track.stopped)"))
                        self.assertEqual(page.evaluate(EXPIRE_CLIPS), 1)
                        page.reload(wait_until="domcontentloaded")
                        prep = open_job()
                        expired = sessions_region(prep).get_by_role("article", name=re.compile(r"^Practice session ")).filter(
                            has_text=expiry_answer)
                        expect(expired.get_by_role("status").filter(has_text="No audio is saved in this browser for this session.")).to_be_visible()
                        expect(expired.get_by_role("button", name="Export saved audio", exact=True)).to_have_count(0)
                        self.assertEqual(stored_clips(), [], "Expired audio must be pruned on reopen")
                        expect(sessions_region(prep)).to_contain_text(expiry_answer)

                        self.assertEqual(external_requests, [], "Durable audio witness attempted external traffic")
                        # Reopening the page after the synthetic recording must not request the microphone again.
                        self.assertEqual(page.evaluate("window.__syntheticMedia.calls"), 0)
                        context.close()
                    finally:
                        browser.close()
            finally:
                stop_server()
                sock.close()
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
