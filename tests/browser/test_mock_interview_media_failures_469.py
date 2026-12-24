"""Headless Chromium proof that unavailable media, permission denial and interruption preserve text.

Synthetic media only: getUserMedia, the media track and MediaRecorder are replaced in the page. No
operating-system microphone, external endpoint or personal record is used. The fixture API is a
per-run local SQLite server on loopback.
"""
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

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.career_profile.interview_preparation import create_interview_prep_pack
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
JOB_ID = "mock-interview-media-failures-469-job"
JOB_TITLE = "Synthetic Media Failure Practice Engineer"
TEXT_KEY = f"mjobs.mock-interview.v1:{PROFILE_ID}:{JOB_ID}"
AUDIO_BYTES = b"synthetic audio only"

READ_CLIPS = """
() => new Promise((resolve, reject) => {
  const open = indexedDB.open('mjobs.private-audio.v1');
  open.onerror = () => reject(open.error);
  open.onsuccess = () => {
    const db = open.result;
    const req = db.transaction('clips', 'readonly').objectStore('clips').getAll();
    req.onsuccess = () => { db.close(); resolve(req.result.map(row => ({
      sessionId: row.sessionId, bytes: row.bytes}))); };
    req.onerror = () => reject(req.error);
  };
})
"""

INIT_SCRIPT = """
(() => {
  localStorage.setItem('mjobs-profile', 'fixture');
  const state = {mode: 'allow', apiAvailable: true, calls: 0, recorderCount: 0, tracks: []};
  class SyntheticTrack extends EventTarget {
    constructor() { super(); this.stopped = false; }
    stop() { this.stopped = true; }
  }
  const syntheticDevices = {
    getUserMedia: async () => {
      state.calls += 1;
      if (state.mode === 'deny') throw new DOMException('Synthetic denial', 'NotAllowedError');
      if (state.mode === 'hardware') throw new DOMException('Synthetic missing device', 'NotReadableError');
      const track = new SyntheticTrack();
      state.tracks.push(track);
      return {getTracks: () => [track]};
    },
  };
  Object.defineProperty(window, '__mockInterviewMedia', {configurable: false, value: state});
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    get: () => state.apiAvailable ? syntheticDevices : undefined,
  });
  Object.defineProperty(window, 'MediaRecorder', {configurable: true, value: class {
    constructor(stream) {
      this.stream = stream; this.state = 'inactive'; this.mimeType = 'audio/webm';
      this.ondataavailable = null; this.onerror = null; this.onstop = null;
      state.recorderCount += 1;
    }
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


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before the media-failure browser proof")
class MockInterviewMediaFailures469Tests(unittest.TestCase):
    def test_unavailable_denied_and_interrupted_media_preserve_text_without_implying_audio(
            self):
        external_requests = []
        with tempfile.TemporaryDirectory(prefix="mjobs-media-failures-469-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'media-failures.sqlite').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = deepcopy(PROFILE)
            profile["id"] = PROFILE_ID
            profile["name"] = "Synthetic media failure profile"
            profile["facts"] = [{
                "id": "media-failures-469-fact",
                "text": "Maintained synthetic Python support systems and documented a practice handoff.",
                "kind": "accomplishment",
                "source": "Synthetic media failure fixture",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }]
            store.save_profile(profile)
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "media-failures-469-company", "name": "Synthetic Practice Systems",
                    "domain": "practice.example.test",
                })
                upsert(connection, m.jobs, {
                    "id": JOB_ID, "company_id": "media-failures-469-company", "requisition": JOB_ID,
                    "title": JOB_TITLE, "description": "Synthetic practice role for Python support.",
                    "skills": ["Python", "support"], "location": "Remote", "remote_type": "REMOTE",
                    "attributes": {},
                })
                upsert(connection, m.routes, {
                    "id": f"route-{JOB_ID}", "job_id": JOB_ID, "company_id": "media-failures-469-company",
                    "provider": "fixture", "tenant": "media-failures-469", "requisition": JOB_ID,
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
                self.assertFalse(thread.is_alive(), "Media failure proof API did not stop")

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Media failure proof API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context = browser.new_context(accept_downloads=True)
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
                            page.locator(".job-card").filter(has_text=JOB_TITLE).first.click()
                            prep = page.get_by_role(
                                "region", name="Interview preparation", exact=True)
                            expect(prep.get_by_role(
                                "article", name=re.compile(r"Interview prep pack version"))).to_be_visible()
                            return prep

                        def clips():
                            return page.evaluate(READ_CLIPS)

                        def stored():
                            return page.evaluate(
                                "key => JSON.parse(localStorage.getItem(key) || '[]')", TEXT_KEY)

                        prep = open_job()
                        region = prep.get_by_role(
                            "region", name="Private mock interview sessions", exact=True)
                        region.get_by_role("checkbox").first.check()
                        region.get_by_role(
                            "checkbox", name=re.compile(r"Keep audio recordings in this browser")).check()
                        region.get_by_role("button", name="Start practice session with local audio",
                                           exact=True).click()
                        active = region.get_by_role("article", name=re.compile(r"^Practice session ")).filter(
                            has=page.get_by_role("button", name="Stop practice session", exact=True))
                        expect(active).to_have_count(1)
                        session = region.get_by_role(
                            "article", name=active.get_attribute("aria-label"), exact=True)
                        answer = "Synthetic answer survives unavailable, denied and interrupted media."
                        box = session.locator("textarea:not([readonly])").first
                        box.fill(answer)
                        expect(box).to_have_value(answer)
                        rows = stored()
                        self.assertEqual(len(rows), 1)
                        self.assertEqual(len(rows[0]["questions"]), 1)
                        self.assertEqual(rows[0]["questions"][0]["id"], pack["questions"][0]["id"])
                        self.assertEqual(rows[0]["responses"][0]["text"], answer)
                        self.assertGreaterEqual(
                            datetime.fromisoformat(rows[0]["responses"][0]["updatedAt"].replace("Z", "+00:00")),
                            datetime.fromisoformat(rows[0]["startedAt"].replace("Z", "+00:00")))
                        self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 0)

                        request_button = session.get_by_role(
                            "button", name="Request microphone and start audio recording", exact=True)

                        # 1. Unavailable media API: explicit message, no permission request, no recording.
                        page.evaluate("window.__mockInterviewMedia.apiAvailable = false")
                        request_button.click()
                        expect(session.get_by_role("status").filter(
                            has_text="Audio recording is unavailable in this browser. Your text responses remain saved."
                        )).to_be_visible()
                        expect(session.get_by_role(
                            "button", name="Export audio recording", exact=True)).to_have_count(0)
                        expect(session.get_by_role("status").filter(
                            has_text="Saved audio in this browser")).to_have_count(0)
                        self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 0)
                        self.assertEqual(page.evaluate("window.__mockInterviewMedia.recorderCount"), 0)
                        self.assertEqual(clips(), [])
                        self.assertEqual(stored()[0]["responses"][0]["text"], answer)

                        # 2. Permission denial: no audio implied, text remains saved.
                        page.evaluate(
                            "() => { const state = window.__mockInterviewMedia;"
                            " state.apiAvailable = true; state.mode = 'deny'; }")
                        request_button.click()
                        expect(session.get_by_role("status").filter(
                            has_text="Microphone permission was denied. No audio was recorded; text responses remain saved."
                        )).to_be_visible()
                        expect(session.get_by_role(
                            "button", name="Export audio recording", exact=True)).to_have_count(0)
                        self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 1)
                        self.assertEqual(page.evaluate("window.__mockInterviewMedia.recorderCount"), 0)
                        self.assertEqual(clips(), [])
                        self.assertEqual(stored()[0]["responses"][0]["text"], answer)

                        # 3. Interruption: stop unexpected media ends tracks, keeps text, saves no durable clip,
                        # and only offers the explicit partial volatile export.
                        page.evaluate("window.__mockInterviewMedia.mode = 'allow'")
                        request_button.click()
                        expect(session.get_by_role("status").filter(
                            has_text="Microphone recording is active")).to_be_visible()
                        self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 2)
                        self.assertEqual(page.evaluate("window.__mockInterviewMedia.recorderCount"), 1)
                        page.evaluate(
                            "() => window.__mockInterviewMedia.tracks.at(-1)"
                            ".dispatchEvent(new Event('ended'))")
                        expect(session.get_by_role("status").filter(
                            has_text="Audio stopped unexpectedly. Export the partial recording if you want it; "
                                     "text responses remain saved. Interrupted audio is not kept in this browser."
                        )).to_be_visible()
                        self.assertTrue(page.evaluate(
                            "window.__mockInterviewMedia.tracks.every(track => track.stopped)"))
                        expect(session.get_by_role("status").filter(
                            has_text="Saved audio in this browser")).to_have_count(0)
                        self.assertEqual(clips(), [])
                        with page.expect_download() as event:
                            session.get_by_role("button", name="Export audio recording",
                                                exact=True).click()
                        self.assertEqual(Path(event.value.path()).read_bytes(), AUDIO_BYTES)
                        self.assertEqual(stored()[0]["responses"][0]["text"], answer)
                        self.assertIsNone(stored()[0]["stoppedAt"])

                        # 4. Stop and reload: the durable session never claims saved audio, the volatile partial
                        # clip is gone, and the text response with its timestamps survives.
                        session.get_by_role("button", name="Stop practice session", exact=True).click()
                        expect(session.get_by_role("status").filter(
                            has_text="No audio is saved in this browser for this session.")).to_be_visible()
                        expect(session.get_by_role(
                            "button", name="Export audio recording", exact=True)).to_have_count(0)
                        expect(session.get_by_role(
                            "button", name="Export saved audio", exact=True)).to_have_count(0)
                        page.reload(wait_until="domcontentloaded")
                        prep = open_job()
                        region = prep.get_by_role(
                            "region", name="Private mock interview sessions", exact=True)
                        reloaded = region.get_by_role(
                            "article", name=re.compile(r"^Practice session ")).filter(has_text=answer)
                        expect(reloaded).to_be_visible()
                        expect(reloaded.get_by_role("status").filter(
                            has_text="No audio is saved in this browser for this session.")).to_be_visible()
                        expect(reloaded.get_by_role(
                            "button", name="Export audio recording", exact=True)).to_have_count(0)
                        expect(reloaded.get_by_role(
                            "button", name="Export saved audio", exact=True)).to_have_count(0)
                        expect(reloaded.locator("textarea").first).to_have_value(answer)
                        self.assertEqual(clips(), [])
                        self.assertEqual(stored()[0]["responses"][0]["text"], answer)
                        self.assertEqual(page.evaluate("window.__mockInterviewMedia.calls"), 0,
                                         "Reopening a session must not request the microphone")
                        self.assertEqual(external_requests, [], "Media failure proof attempted external traffic")
                        context.close()
                    finally:
                        browser.close()
            finally:
                stop_server()
                sock.close()
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
