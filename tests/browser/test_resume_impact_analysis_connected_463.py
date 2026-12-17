"""Connected Chromium proof for resume impact analysis in the normal Job Detail (#463).

Fictional data only. The fixture server and browser are loopback; every other origin,
non-GET request outside the two impact routes, and submission marker is denied.
"""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from packages.persistence import models as m
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
SUPPORTED_TEXT = "Reduced reopen rate to 4% across 40 sites."
UNSUPPORTED_TEXT = "Cut incident backlog by 35%."


def _artifact_snapshot(store, root, profile_id, application_ids):
    """Pre/post readback: document rows, artifact bytes hashes, and profile version."""
    with store.engine.connect() as connection:
        rows = connection.execute(m.documents.select().where(
            m.documents.c.application_id.in_(application_ids)).order_by(m.documents.c.id)).mappings().all()
    snapshot = []
    for row in rows:
        files = {}
        for kind, relative in sorted(row["files"].items()):
            path = root / row["application_id"] / relative
            files[kind] = (relative, hashlib.sha256(path.read_bytes()).hexdigest())
        snapshot.append((row["id"], row["version"], row["profile_version"], row["kind"],
                         json.dumps(row["sha256"], sort_keys=True), json.dumps(files, sort_keys=True)))
    return {"profile_version": store.profile(profile_id)["version"], "documents": snapshot}


def _fact(fact_id, text, source, kind="accomplishment"):
    return {"id": fact_id, "fact_id": fact_id, "kind": kind, "text": text,
            "source": source, "verified": True, "user_approved": True, "confidence": 95}


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ConnectedResumeImpactBrowserTests(unittest.TestCase):
    def test_job_detail_shows_evidence_and_reviewed_decision_survives_reload(self):
        directory = tempfile.mkdtemp(prefix="mjobs-impact-connected-")
        self.addCleanup(shutil.rmtree, directory, True)
        root = Path(directory)
        store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE, facts=[
            _fact("impact-supported", SUPPORTED_TEXT, "Synthetic service report: 4% reopen rate across 40 sites."),
            _fact("impact-missing", UNSUPPORTED_TEXT, "Synthetic operations notebook, 2022."),
            # Skill facts are not impact bullets; they let the synthetic
            # posting match a cover letter during the artifact seed.
            _fact("skill-python", "Python", "Synthetic skills profile.", kind="skill"),
            _fact("skill-sql", "SQL", "Synthetic skills profile.", kind="skill"),
        ]))
        with fixture_server() as fixture:
            discover(store, fixture, "fixture")
        job = store.jobs("fixture")[0]
        initial_facts = store.profile("fixture")["facts"]
        # Seed a real generated resume/cover artifact through the existing helper.
        application_id = prepare(store, job["id"], "fixture", root)
        artifact_before = _artifact_snapshot(store, root, "fixture", [application_id])
        self.assertTrue(artifact_before["documents"], "prepare must create document rows")
        for _, _, _, _, _, files_json in artifact_before["documents"]:
            self.assertEqual(sorted(json.loads(files_json)), ["docx", "pdf", "txt"])

        app = create_app(store, "http://127.0.0.1:1", root,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        origin_netloc = urlsplit(origin).netloc
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        outside, mutations, denied, page_errors = [], [], [], []
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated resume impact API did not start")
                time.sleep(0.02)

            with sync_playwright() as playwright:
                # A fresh context has no user profile, no stored permissions (microphone denied).
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(permissions=[])
                context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                def local_only(route):
                    request = route.request
                    parsed = urlsplit(request.url)
                    if parsed.netloc != origin_netloc:
                        outside.append(request.url)
                        route.abort()
                        return
                    if request.method != "GET":
                        impact_route = (parsed.path.endswith("/resume-impact-analyses")
                                        or (parsed.path.endswith("/decisions")
                                            and "/resume-impact-analyses/" in parsed.path))
                        if not impact_route:
                            # Other app mutations (view logging, previews) are denied in this proof.
                            denied.append((request.method, parsed.path))
                            route.abort()
                            return
                        mutations.append((request.method, parsed.path))
                    route.continue_()

                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(8000)
                page.on("pageerror", lambda error: page_errors.append(str(error)))

                def open_job_detail():
                    page.goto(origin, wait_until="domcontentloaded")
                    page.get_by_role("navigation", name="Main navigation").get_by_role(
                        "button", name="Jobs", exact=False).click()
                    page.locator(".job-card").filter(has_text=job["title"]).click()
                    return page.get_by_role("region", name="Resume impact analysis", exact=True)

                impact = open_job_detail()
                expect(impact).to_be_visible()
                expect(impact).to_contain_text("No analysis is saved for this profile and job yet.")
                impact.get_by_role("button", name="Analyze approved resume bullets", exact=True).click()

                findings = impact.get_by_role("list", name="Resume impact findings")
                expect(findings).to_be_visible()
                supported = findings.get_by_role("listitem").filter(has_text=SUPPORTED_TEXT)
                missing = findings.get_by_role("listitem").filter(has_text=UNSUPPORTED_TEXT)
                expect(supported).to_contain_text("Verified source: Synthetic service report")
                expect(supported).to_contain_text("linked to verified fact impact-supported")
                expect(missing).to_contain_text("source confirmation needed")
                expect(missing).to_contain_text("Confirm this number against its source")
                expect(impact).to_contain_text("Analysis revision 1")

                decide = missing.locator('[aria-label="Decide on finding impact-missing"]')
                decide.get_by_role("button", name="Dismiss finding", exact=True).click()
                expect(missing.get_by_role("status")).to_have_text("Decision: Dismissed")
                expect(impact).to_contain_text("Analysis revision 2")
                self.assertEqual(store.profile("fixture")["facts"], initial_facts)
                self.assertEqual(_artifact_snapshot(store, root, "fixture", [application_id]), artifact_before)

                # Reload the normal app: the durable decision and original facts persist.
                impact = open_job_detail()
                expect(impact).to_contain_text("Analysis revision 2")
                reloaded_missing = impact.get_by_role("list", name="Resume impact findings") \
                    .get_by_role("listitem").filter(has_text=UNSUPPORTED_TEXT)
                expect(reloaded_missing.get_by_role("status")).to_have_text("Decision: Dismissed")
                expect(impact).to_contain_text(SUPPORTED_TEXT)
                self.assertEqual(store.profile("fixture")["facts"], initial_facts)
                self.assertEqual(_artifact_snapshot(store, root, "fixture", [application_id]), artifact_before)

                self.assertEqual(outside, [])
                self.assertFalse(page_errors, page_errors)
                self.assertEqual([method for method, _ in mutations], ["POST", "POST"], mutations)
                self.assertTrue(mutations[0][1].endswith("/resume-impact-analyses"), mutations)
                self.assertTrue(mutations[1][1].endswith("/decisions"), mutations)
                self.assertFalse(any(marker in path.lower() for _, path in denied
                                     for marker in ("/submit", "/apply", "/mock-run")), denied)
                context.close()
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
            store.engine.dispose()
        self.assertFalse(thread.is_alive(), "Isolated resume impact server must stop")


if __name__ == "__main__":
    unittest.main()
