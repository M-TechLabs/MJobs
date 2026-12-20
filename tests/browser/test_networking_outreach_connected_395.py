"""Mounted Jobs Detail proof for local, selected-fact outreach drafts."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class NetworkingOutreachConnectedBrowserTests(unittest.TestCase):
    def test_jobs_detail_creates_and_reads_back_local_reviewed_fact_draft(self):
        with ExitStack() as stack:
            directory = tempfile.TemporaryDirectory(prefix="mjobs-networking-outreach-browser-")
            stack.callback(directory.cleanup)
            root = Path(directory.name)
            database_url = f"sqlite:///{(root / 'browser.sqlite').as_posix()}"
            config = Config(str(ROOT / "alembic.ini"))
            config.set_main_option("script_location", str(ROOT / "migrations"))
            config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
            with patch.dict(os.environ, {"MJOBS_DATABASE_URL": database_url}):
                command.upgrade(config, "head")

            store = Store(database_url)
            stack.callback(store.engine.dispose)
            # Bind the migrated empty workspace before the normal profile/job
            # seed path, matching the mounted integration fixture.
            app = create_app(store, "http://127.0.0.1:1", root,
                             operation_mode="PERSONAL")
            store.save_profile({
                "id": "outreach-owner", "name": "Synthetic Outreach Owner",
                "email": "owner@example.test", "answers": [{
                    "id": "browser-answer", "question": "Synthetic question",
                    "text": "Profile answer remains untouched.",
                    "source": "Synthetic browser profile", "verified": True,
                    "user_approved": True, "confidence": 100,
                }],
                "facts": [
                    {"id": "browser-approved", "kind": "experience",
                     "text": "Built synthetic services; contact outreach@example.test, visit https://private.example.test/path, or call +1 (415) 555-0123.",
                     "source": "Synthetic approved profile evidence", "verified": True,
                     "user_approved": True, "confidence": 96},
                    {"id": "browser-unselected", "kind": "skill",
                     "text": "BROWSER_UNSELECTED_FACT_MUST_NOT_LEAK",
                     "source": "Synthetic approved profile evidence", "verified": True,
                     "user_approved": True, "confidence": 93},
                    {"id": "browser-unapproved", "kind": "skill",
                     "text": "BROWSER_UNAPPROVED_FACT_MUST_NOT_LEAK",
                     "source": "Synthetic profile evidence", "verified": True,
                     "user_approved": False, "confidence": 99},
                ],
            })
            store.save_profile({
                "id": "outreach-other", "name": "Other Synthetic Owner",
                "email": "other@example.test", "answers": [], "facts": [],
            })
            with TestClient(app) as seed_client:
                captured = seed_client.post("/jobs/manual", json={
                    "request_id": "networking-outreach-browser-job",
                    "title": "Synthetic Software Engineer",
                    "company": "Synthetic Employer",
                    "description": "Build synthetic services. Contact hiring@example.test at https://private.example.test/job or +1 (212) 555-0188.",
                    "application_url": "https://employer.example.test/jobs/synthetic-role",
                    "profile_id": "outreach-owner",
                })
            self.assertEqual(captured.status_code, 201, captured.text)
            job_id = captured.json()["job"]["id"]
            answers_before = store.profile("outreach-owner")["answers"]
            application_count = store.count("applications")
            self.assertEqual(application_count, 0)

            sock = bound_browser_socket()
            stack.callback(sock.close)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            origin_netloc = urlsplit(origin).netloc
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", access_log=False,
            ))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True,
            )
            thread.start()

            def stop_server():
                server.should_exit = True
                thread.join(timeout=10)
                if thread.is_alive():
                    raise AssertionError("Networking outreach API server did not stop")

            stack.callback(stop_server)
            outside = []
            forbidden_writes = []
            requests = []
            draft_path = f"/profiles/outreach-owner/jobs/{job_id}/networking-outreach-drafts"
            view_path = f"/profiles/outreach-owner/jobs/{job_id}/view"
            start_deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= start_deadline:
                    self.fail("Mounted networking outreach API did not start")
                time.sleep(0.02)

            playwright = sync_playwright().start()
            stack.callback(playwright.stop)
            browser = playwright.chromium.launch(headless=True)
            stack.callback(browser.close)
            context = browser.new_context()
            stack.callback(context.close)
            context.add_init_script(
                "localStorage.setItem('mjobs-profile', 'outreach-owner')"
            )

            def local_only(route):
                request = route.request
                parsed = urlsplit(request.url)
                requests.append((request.method, parsed.path))
                if parsed.netloc != origin_netloc:
                    outside.append(request.url)
                    route.abort()
                    return
                if request.method not in {"GET", "HEAD"} and not (
                        request.method == "POST"
                        and (parsed.path in {draft_path, view_path}
                             or parsed.path.endswith("/resume-alignment-preview"))):
                    forbidden_writes.append((request.method, parsed.path))
                    route.abort()
                    return
                route.continue_()

            context.route("**/*", local_only)
            page = context.new_page()
            page.set_default_timeout(8000)
            page_errors = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.goto(origin, wait_until="domcontentloaded")
            active_profile = page.get_by_label("Active profile", exact=True)
            expect(active_profile).to_have_value("outreach-owner")
            jobs_tab = page.get_by_role("navigation", name="Main navigation").locator(
                'button[data-navigation-destination="Jobs"]:not([data-navigation-anchor])')
            expect(jobs_tab).to_have_count(1)
            jobs_tab.click()
            card = page.locator(".job-card").filter(has_text="Synthetic Software Engineer")
            expect(card).to_be_visible()
            card.click()

            outreach = page.get_by_role(
                "region", name="Networking outreach drafts", exact=True,
            )
            expect(outreach).to_be_visible()
            expect(outreach).to_contain_text("Synthetic Software Engineer")
            expect(outreach).to_contain_text("Synthetic Employer")
            expect(outreach).to_contain_text("Synthetic approved profile evidence")
            expect(outreach).not_to_contain_text("BROWSER_UNAPPROVED_FACT_MUST_NOT_LEAK")
            fact_boxes = outreach.get_by_role("checkbox")
            expect(fact_boxes).to_have_count(2)
            fact_boxes.nth(0).check()
            expect(fact_boxes.nth(0)).to_be_checked()
            expect(fact_boxes.nth(1)).not_to_be_checked()
            create = outreach.get_by_role(
                "button", name="Create networking draft", exact=True,
            )
            expect(create).to_be_enabled()
            create.click()

            article = page.get_by_role("article", name="Networking draft version 1", exact=True)
            expect(article).to_be_visible()
            expect(article).to_contain_text("Synthetic Software Engineer")
            expect(article).to_contain_text("Synthetic Employer")
            expect(article).to_contain_text("Built synthetic services")
            expect(article).to_contain_text("canonical_job:")
            expect(article).to_contain_text("career_fact:browser-approved")
            expect(article).to_contain_text("Recruiter, Talent acquisition partner, Hiring manager")
            expect(article).to_contain_text("No message was sent.")
            rendered = article.inner_text()
            for private_value in (
                "outreach@example.test", "hiring@example.test", "private.example.test",
                "415", "212", "555-0123", "555-0188",
                "BROWSER_UNSELECTED_FACT_MUST_NOT_LEAK",
                "BROWSER_UNAPPROVED_FACT_MUST_NOT_LEAK",
            ):
                self.assertNotIn(private_value, rendered)
            expect(article.get_by_role("button", name="Send", exact=True)).to_have_count(0)

            page.reload(wait_until="domcontentloaded")
            expect(active_profile).to_have_value("outreach-owner")
            jobs_tab.click()
            card = page.locator(".job-card").filter(has_text="Synthetic Software Engineer")
            expect(card).to_be_visible()
            card.click()
            outreach = page.get_by_role(
                "region", name="Networking outreach drafts", exact=True,
            )
            expect(outreach.get_by_role("button", name="Version 1", exact=True)).to_be_visible()
            outreach.get_by_role("button", name="Version 1", exact=True).click()
            persisted = page.get_by_role("article", name="Networking draft version 1", exact=True)
            expect(persisted).to_contain_text("Built synthetic services")
            expect(persisted).to_contain_text("No message was sent.")
            self.assertEqual(outside, [])
            self.assertEqual(forbidden_writes, [])
            self.assertCountEqual(
                [(method, path) for method, path in requests
                 if method not in {"GET", "HEAD"} and not path.endswith("/resume-alignment-preview")],
                [("POST", draft_path), ("POST", view_path), ("POST", view_path)],
                requests,
            )
            self.assertEqual(store.count("applications"), application_count)
            self.assertEqual(store.profile("outreach-owner")["answers"], answers_before)
            self.assertFalse(page_errors, page_errors)


if __name__ == "__main__":
    unittest.main()
