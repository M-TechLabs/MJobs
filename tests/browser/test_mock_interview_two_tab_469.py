"""Two real Chromium tabs on one mock-interview history: live sync, audio retention, export and delete.

Both pages share one browser context, so they use the same real localStorage and IndexedDB and receive
real `storage` events. Media is synthetic: no operating-system microphone, external endpoint or personal
record is used. Elapsed retention time is simulated by moving stored timestamps into the past.
"""
from copy import deepcopy
from pathlib import Path
import json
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
JOB_ID = "mock-interview-two-tab-469-job"
JOB_TITLE = "Synthetic Python Practice Engineer"
TEXT_KEY = f"mjobs.mock-interview.v1:{PROFILE_ID}:{JOB_ID}"
AUDIO_BYTES = b"synthetic audio only"

INIT_SCRIPT = """
(() => {
  localStorage.setItem('mjobs-profile', 'fixture');
  const state = {calls: 0, tracks: []};
  Object.defineProperty(window, '__syntheticMedia', {configurable: false, value: state});
  Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {configurable: true, value: async () => {
    state.calls += 1;
    const track = {stopped: false, stop() { this.stopped = true; }, addEventListener() {}};
    state.tracks.push(track);
    return {getTracks: () => [track]};
  }});
  Object.defineProperty(window, 'MediaRecorder', {configurable: true, value: class {
    constructor(stream) { this.stream = stream; this.state = 'inactive'; this.mimeType = 'audio/webm';
      this.ondataavailable = null; this.onerror = null; this.onstop = null; }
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

READ_CLIPS = """
() => new Promise((resolve, reject) => {
  const open = indexedDB.open('mjobs.private-audio.v1');
  open.onerror = () => reject(open.error);
  open.onsuccess = () => {
    const db = open.result;
    const req = db.transaction('clips', 'readonly').objectStore('clips').getAll();
    req.onsuccess = () => { db.close(); resolve(req.result.map(row => ({
      sessionId: row.sessionId, bytes: row.bytes,
      retainedDays: row.expiresAt === null ? null
        : (Date.parse(row.expiresAt) - Date.parse(row.savedAt)) / 86400000}))); };
    req.onerror = () => reject(req.error);
  };
})
"""

# Ages every stored session by the given number of days, as if that much time had passed.
AGE_SESSIONS = """
([key, days]) => {
  const shift = value => value === null ? null : new Date(Date.parse(value) - days * 86400000).toISOString();
  const rows = JSON.parse(localStorage.getItem(key)).map(row => ({...row,
    startedAt: shift(row.startedAt), stoppedAt: shift(row.stoppedAt),
    responses: row.responses.map(item => ({...item, updatedAt: shift(item.updatedAt)}))}));
  localStorage.setItem(key, JSON.stringify(rows));
}
"""


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before the two-tab browser proof")
class MockInterviewTwoTab469Tests(unittest.TestCase):
    def test_two_tabs_sync_and_control_audio_retention_export_and_delete(self):
        external_requests = []
        with tempfile.TemporaryDirectory(prefix="mjobs-two-tab-469-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'two-tab.sqlite').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = deepcopy(PROFILE)
            profile["id"] = PROFILE_ID
            profile["name"] = "Synthetic two-tab profile"
            profile["facts"] = [{
                "id": "two-tab-469-fact",
                "text": "Maintained synthetic Python support systems and documented a practice handoff.",
                "kind": "accomplishment",
                "source": "Synthetic two-tab fixture",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }]
            store.save_profile(profile)
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "two-tab-469-company", "name": "Synthetic Practice Systems",
                    "domain": "practice.example.test",
                })
                upsert(connection, m.jobs, {
                    "id": JOB_ID, "company_id": "two-tab-469-company", "requisition": JOB_ID,
                    "title": JOB_TITLE, "description": "Synthetic practice role for Python support.",
                    "skills": ["Python", "support"], "location": "Remote", "remote_type": "REMOTE",
                    "attributes": {},
                })
                upsert(connection, m.routes, {
                    "id": f"route-{JOB_ID}", "job_id": JOB_ID, "company_id": "two-tab-469-company",
                    "provider": "fixture", "tenant": "two-tab-469", "requisition": JOB_ID,
                    "url": f"https://jobs.example.test/{JOB_ID}",
                })
            self.assertTrue(create_interview_prep_pack(store, PROFILE_ID, JOB_ID, [])["questions"])

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), "Two-tab proof API did not stop")

            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Two-tab proof API did not start")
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

                        def open_tab():
                            page = context.new_page()
                            page.set_default_timeout(8000)
                            page.goto(origin, wait_until="domcontentloaded")
                            open_job(page)
                            return page

                        def open_job(page):
                            page.get_by_role("navigation", name="Main navigation").get_by_role(
                                "button", name=re.compile(r"^Jobs")).click()
                            page.locator(".job-card").filter(has_text=JOB_TITLE).first.click()
                            expect(page.get_by_role(
                                "article", name=re.compile(r"Interview prep pack version"))).to_be_visible()

                        def region(page):
                            return page.get_by_role("region", name="Private mock interview sessions", exact=True)

                        def articles(page):
                            return region(page).get_by_role("article", name=re.compile(r"^Practice session "))

                        def session_with(page, answer):
                            label = next(row for row in stored(page)
                                         if any(item["text"] == answer for item in row["responses"]))
                            return region(page).get_by_role(
                                "article", name=f"Practice session {label['startedAt']}", exact=True)

                        def box(article):
                            return article.locator("textarea").first

                        def stored(page):
                            return page.evaluate("key => JSON.parse(localStorage.getItem(key) || '[]')", TEXT_KEY)

                        def clips(page):
                            return page.evaluate(READ_CLIPS)

                        def start_session(page, answer, retention):
                            region(page).get_by_role("checkbox").first.check()
                            region(page).get_by_role(
                                "checkbox", name=re.compile(r"Keep audio recordings in this browser")).check()
                            region(page).get_by_label("Keep sessions").select_option(retention)
                            region(page).get_by_role(
                                "button", name="Start practice session with local audio", exact=True).click()
                            active = articles(page).filter(has=page.get_by_role(
                                "button", name="Stop practice session", exact=True))
                            expect(active).to_have_count(1)
                            article = region(page).get_by_role(
                                "article", name=active.get_attribute("aria-label"), exact=True)
                            box(article).fill(answer)
                            expect(box(article)).to_have_value(answer)
                            return article

                        def start_recording(article):
                            article.get_by_role(
                                "button", name="Request microphone and start audio recording", exact=True).click()
                            expect(article.get_by_role("status").filter(
                                has_text="Microphone recording is active")).to_be_visible()

                        def save_recording(article):
                            start_recording(article)
                            article.get_by_role("button", name="Stop audio recording", exact=True).click()
                            expect(article.get_by_role("status").filter(
                                has_text="Audio saved in this browser only")).to_be_visible()

                        def download(page, article, button):
                            with page.expect_download() as event:
                                article.get_by_role("button", name=button, exact=True).click()
                            return event.value.suggested_filename, Path(event.value.path()).read_bytes()

                        def tracks_stopped(page):
                            page.wait_for_function(
                                "window.__syntheticMedia.tracks.every(track => track.stopped)")

                        # Tab B is opened before any session exists, so everything it shows arrives live.
                        tab_a, tab_b = open_tab(), open_tab()
                        expect(articles(tab_b)).to_have_count(0)

                        # 1. A session and its edits cross tabs in both directions without a reload.
                        first_a = start_session(tab_a, "First answer typed in tab A.", "30")
                        expect(articles(tab_b)).to_have_count(1)
                        first_b = articles(tab_b).first
                        expect(box(first_b)).to_have_value("First answer typed in tab A.")
                        box(first_b).fill("First answer revised in tab B.")
                        expect(box(first_a)).to_have_value("First answer revised in tab B.")

                        # 2. Retention: the opted-in clip carries the session's 30-day limit.
                        save_recording(first_a)
                        saved = clips(tab_a)
                        self.assertEqual([(c["bytes"], c["retainedDays"]) for c in saved], [(len(AUDIO_BYTES), 30)])
                        first_id = saved[0]["sessionId"]

                        # A saved clip alone raises no storage event, so tab B learns of it on the next text write.
                        box(first_a).fill("First answer final.")
                        expect(box(first_b)).to_have_value("First answer final.")
                        expect(first_b.get_by_role("status").filter(
                            has_text="Saved audio in this browser")).to_be_visible()

                        # 3. Export from the other tab: the exact clip bytes and the stored text record.
                        name, data = download(tab_b, first_b, "Export saved audio")
                        self.assertRegex(name, r"^mock-interview-audio-\d{4}-\d{2}-\d{2}\.webm$")
                        self.assertEqual(data, AUDIO_BYTES)
                        name, data = download(tab_b, first_b, "Export private session")
                        self.assertRegex(name, r"^mock-interview-\d{4}-\d{2}-\d{2}\.json$")
                        exported = json.loads(data)
                        self.assertEqual((exported["id"], exported["profileId"], exported["jobId"]),
                                         (first_id, PROFILE_ID, JOB_ID))
                        self.assertEqual([r["text"] for r in exported["responses"]], ["First answer final."])
                        self.assertEqual(exported["retentionDays"], 30)
                        self.assertNotIn(AUDIO_BYTES, data)

                        # 4. Delete saved audio in tab B. Tab A still holds the recording in memory and shows the old
                        # saved state (deleting audio raises no storage event), but cannot export either copy.
                        first_b.get_by_role("button", name="Delete saved audio", exact=True).click()
                        no_audio = "No audio is saved in this browser for this session."
                        expect(first_b.get_by_role("status").filter(has_text=no_audio)).to_be_visible()
                        self.assertEqual(clips(tab_b), [])
                        downloads = []
                        tab_a.on("download", lambda item: downloads.append(item))
                        first_a.get_by_role("button", name="Export audio recording", exact=True).click()
                        expect(first_a.get_by_role("status").filter(
                            has_text="was deleted, possibly in another tab, so it was not exported.")).to_be_visible()
                        expect(first_a.get_by_role("button", name="Export audio recording", exact=True)).to_have_count(0)
                        expect(first_a.get_by_role("button", name="Export saved audio", exact=True)).to_have_count(0)
                        expect(first_a.get_by_role("status").filter(has_text=no_audio)).to_be_visible()
                        tab_a.wait_for_timeout(500)
                        self.assertEqual(downloads, [], "Deleted audio must not be exported")

                        # Deleting in the recording tab itself drops its in-memory copy at once.
                        save_recording(first_a)
                        first_a.get_by_role("button", name="Delete saved audio", exact=True).click()
                        expect(first_a.get_by_role("status").filter(has_text=no_audio)).to_be_visible()
                        expect(first_a.get_by_role("button", name="Export audio recording", exact=True)).to_have_count(0)
                        self.assertEqual(clips(tab_a), [])

                        # Keep a clip on the first session again, then stop it, for the expiry check below.
                        save_recording(first_a)
                        first_a.get_by_role("button", name="Stop practice session", exact=True).click()
                        expect(box(first_b)).to_have_js_property("readOnly", True)

                        # 5. Tab B stops a session while tab A records it: the microphone closes, nothing is saved.
                        second_a = start_session(tab_a, "Second answer survives a remote stop.", "forever")
                        start_recording(second_a)
                        second_b = session_with(tab_b, "Second answer survives a remote stop.")
                        second_b.get_by_role("button", name="Stop practice session", exact=True).click()
                        tracks_stopped(tab_a)
                        expect(tab_a.get_by_role("alert").filter(
                            has_text="The recording in this tab was stopped and not kept.")).to_be_visible()
                        expect(second_a.get_by_role("button", name="Stop audio recording", exact=True)).to_have_count(0)
                        expect(box(second_a)).to_have_value("Second answer survives a remote stop.")
                        self.assertEqual([c["sessionId"] for c in clips(tab_a)], [first_id])

                        # 6. Tab B deletes a session while tab A records it: gone from both tabs, no audio left.
                        third_a = start_session(tab_a, "Third answer is deleted remotely.", "90")
                        save_recording(third_a)
                        self.assertEqual(sorted(c["retainedDays"] for c in clips(tab_a)), [30, 90])
                        start_recording(third_a)
                        session_with(tab_b, "Third answer is deleted remotely.").get_by_role(
                            "button", name="Delete session", exact=True).click()
                        tracks_stopped(tab_a)
                        for page in (tab_a, tab_b):
                            expect(articles(page)).to_have_count(2)
                            expect(region(page)).not_to_contain_text("Third answer is deleted remotely.")
                        tab_a.wait_for_function(f"({READ_CLIPS})().then(rows => rows.length === 1)")
                        self.assertEqual([c["sessionId"] for c in clips(tab_a)], [first_id])
                        self.assertNotIn("Third answer", json.dumps(stored(tab_a)))

                        # 7. Retention elapses: the 30-day session and its audio go from both tabs; the kept one stays.
                        tab_b.evaluate(AGE_SESSIONS, [TEXT_KEY, 31])
                        tab_b.reload(wait_until="domcontentloaded")
                        open_job(tab_b)
                        for page in (tab_a, tab_b):
                            expect(articles(page)).to_have_count(1)
                            expect(region(page)).not_to_contain_text("First answer")
                            expect(box(articles(page).first)).to_have_value("Second answer survives a remote stop.")
                        tab_b.wait_for_function(f"({READ_CLIPS})().then(rows => rows.length === 0)")
                        self.assertEqual([row["retentionDays"] for row in stored(tab_b)], [None])

                        # 8. Deleting the last session in one tab removes the stored record for both.
                        articles(tab_a).first.get_by_role("button", name="Delete session", exact=True).click()
                        for page in (tab_a, tab_b):
                            expect(articles(page)).to_have_count(0)
                        self.assertIsNone(tab_b.evaluate("key => localStorage.getItem(key)", TEXT_KEY))
                        self.assertEqual(external_requests, [], "Two-tab proof attempted external traffic")
                        context.close()
                    finally:
                        browser.close()
            finally:
                stop_server()
                sock.close()
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
