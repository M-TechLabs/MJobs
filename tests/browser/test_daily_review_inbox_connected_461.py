"""Mounted browser proof for the profile-scoped daily review inbox (#461)."""
from datetime import datetime, time as datetime_time, timedelta, timezone
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.daily_review_inbox import read_review_decisions
from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
ZONE = "UTC"
NOW = datetime.now(timezone.utc)


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class DailyReviewInboxConnectedBrowserTests(unittest.TestCase):
    def test_profile_scoped_review_decision_persists_after_reload_without_application_effects(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-review-inbox-461-") as directory, ExitStack() as resources:
            root = Path(directory)
            database = root / "daily-review-inbox.sqlite"
            store = Store(f"sqlite:///{database.as_posix()}")
            resources.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other-profile", "name": "Other synthetic profile",
                                "email": "other@example.invalid"})

            profile = store.profile("fixture")
            day = NOW.astimezone(ZoneInfo(ZONE)).date().isoformat()
            reviewed_job_id = "daily-review-synthetic-reviewed-job"
            snoozed_job_id = "daily-review-synthetic-snoozed-job"
            jobs = (
                (reviewed_job_id, "Synthetic Reviewed Systems Engineer", 80,
                 "daily-review-synthetic-reviewed"),
                (snoozed_job_id, "Synthetic Snoozed Systems Engineer", 75,
                 "daily-review-synthetic-snoozed"),
            )
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert(), {
                    "id": "daily-review-synthetic-company", "name": "Synthetic Review Employer",
                    "domain": "example.invalid", "parent_company_id": None,
                    "relationship_type": None,
                })
                for job_id, title, score, prefix in jobs:
                    connection.execute(m.jobs.insert(), {
                        "id": job_id, "company_id": "daily-review-synthetic-company",
                        "requisition": f"{prefix}-requisition",
                        "title": title, "description": "Synthetic role description",
                        "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                        "attributes": {},
                    })
                    connection.execute(m.routes.insert(), {
                        "id": f"{prefix}-route", "job_id": job_id,
                        "company_id": "daily-review-synthetic-company", "provider": "fixture",
                        "tenant": "fixture", "requisition": f"{prefix}-requisition",
                        "url": f"https://jobs.example.invalid/{job_id}",
                    })
                    connection.execute(m.postings.insert(), {
                        "id": f"{prefix}-posting", "job_id": job_id,
                        "source": "Synthetic fixture board",
                        "source_job_id": f"{prefix}-source-job",
                        "source_url": f"https://jobs.example.invalid/{job_id}",
                        "application_url": f"https://jobs.example.invalid/{job_id}",
                        "raw": {"posted_at": day}, "fetched_at": NOW.isoformat(),
                    })
                    connection.execute(m.matches.insert(), {
                        "id": f"{prefix}-match", "job_id": job_id,
                        "profile_id": "fixture", "profile_version": profile["version"],
                        "score": score, "missing": ["salary not provided"],
                        "components": {"matched": ["Python matches approved evidence"]},
                    })
                    connection.execute(m.audit.insert(), {
                        "id": identity("profile-audit", "MATCH_SCORED", "fixture", job_id,
                                        profile["version"]),
                        "entity_id": "fixture", "action": "MATCH_SCORED",
                        "payload": {"job_id": job_id, "profile_version": profile["version"]},
                        "timestamp": NOW.isoformat(),
                    })

            before = self._application_operation_state(store)
            self.assertEqual(before, ([], []))
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            resources.callback(sock.close)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True,
            )
            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive(), "Isolated daily review inbox API did not stop")

            resources.callback(stop_server)
            external_requests = []
            unexpected_writes = []
            decision_writes = []
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated daily review inbox API did not start")
                time.sleep(0.02)

            with sync_playwright() as playwright, ExitStack() as browser_resources:
                browser = playwright.chromium.launch(headless=True)
                browser_resources.callback(browser.close)
                context = browser.new_context(service_workers="block", timezone_id=ZONE)
                browser_resources.callback(context.close)

                expected_decision_paths = {
                    f"/profiles/fixture/daily-review-inbox/{job_id}/decision"
                    for job_id in (reviewed_job_id, snoozed_job_id)
                }

                def local_only(route):
                    request = route.request
                    if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                        external_requests.append((request.method, request.url))
                        route.abort()
                        return
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        path = urlsplit(request.url).path
                        if request.method != "PUT" or path not in expected_decision_paths:
                            unexpected_writes.append((request.method, path))
                            route.abort()
                            return
                        decision_writes.append((request.method, path))
                    route.continue_()

                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(10000)
                page.clock.install(time=NOW)
                page_errors = []
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.goto(origin, wait_until="domcontentloaded")
                page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                page.reload(wait_until="domcontentloaded")
                expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                page.get_by_role("button", name="Review Queue", exact=False).click()
                inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                reviewed_item = inbox.get_by_role(
                    "article", name="Synthetic Reviewed Systems Engineer at Synthetic Review Employer", exact=True,
                )
                snoozed_item = inbox.get_by_role(
                    "article", name="Synthetic Snoozed Systems Engineer at Synthetic Review Employer", exact=True,
                )
                expect(reviewed_item).to_be_visible()
                expect(reviewed_item).to_contain_text("New match")
                expect(reviewed_item).to_contain_text("Python matches approved evidence")
                expect(reviewed_item).to_contain_text("Synthetic fixture board")
                expect(reviewed_item).to_contain_text("salary not provided")
                expect(snoozed_item).to_be_visible()
                expect(inbox.get_by_role("article")).to_have_count(2)

                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/profiles/fixture/daily-review-inbox/{reviewed_job_id}/decision"
                        and response.request.method == "PUT") as reviewed_response:
                    reviewed_item.get_by_role("button", name="Mark reviewed", exact=True).click()
                self.assertEqual(reviewed_response.value.status, 200, reviewed_response.value.text())
                self.assertEqual(reviewed_response.value.json()["status"], "REVIEWED")
                expect(inbox.get_by_role("article")).to_have_count(1)
                expect(snoozed_item).to_be_visible()
                self.assertEqual(self._application_operation_state(store), before)

                next_midnight = datetime.combine(
                    NOW.date() + timedelta(days=1), datetime_time.min, tzinfo=timezone.utc,
                )
                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/profiles/fixture/daily-review-inbox/{snoozed_job_id}/decision"
                        and response.request.method == "PUT") as snoozed_response:
                    snoozed_item.get_by_role("button", name="Snooze", exact=True).click()
                self.assertEqual(snoozed_response.value.status, 200, snoozed_response.value.text())
                snoozed_readback = snoozed_response.value.json()
                self.assertEqual(snoozed_readback["status"], "SNOOZED")
                self.assertEqual(datetime.fromisoformat(snoozed_readback["snooze_until"]), next_midnight)
                expect(inbox.get_by_role("article")).to_have_count(0)
                self.assertEqual(self._application_operation_state(store), before)

                page.reload(wait_until="domcontentloaded")
                page.get_by_role("button", name="Review Queue", exact=False).click()
                persisted_inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                expect(persisted_inbox).to_contain_text(
                    "No new matched jobs or review items in this daily window.")
                expect(persisted_inbox.get_by_role("article")).to_have_count(0)

                page.get_by_label("Active profile", exact=True).select_option("other-profile")
                page.get_by_role("button", name="Review Queue", exact=False).click()
                foreign_inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                expect(foreign_inbox).to_contain_text(
                    "No new matched jobs or review items in this daily window.")
                expect(foreign_inbox.get_by_role("article")).to_have_count(0)
                self.assertEqual(external_requests, [])
                self.assertEqual(unexpected_writes, [])
                self.assertEqual(decision_writes, [
                    ("PUT", f"/profiles/fixture/daily-review-inbox/{reviewed_job_id}/decision"),
                    ("PUT", f"/profiles/fixture/daily-review-inbox/{snoozed_job_id}/decision"),
                ])
                self.assertEqual(page_errors, [])

            resources.close()

            reopened = Store(f"sqlite:///{database.as_posix()}")
            try:
                decisions = read_review_decisions(reopened, "fixture", [reviewed_job_id, snoozed_job_id])
                self.assertEqual(decisions[reviewed_job_id]["status"], "REVIEWED")
                self.assertEqual(decisions[snoozed_job_id]["status"], "SNOOZED")
                self.assertEqual(datetime.fromisoformat(decisions[snoozed_job_id]["snooze_until"]), next_midnight)
                self.assertEqual(read_review_decisions(reopened, "other-profile",
                                                       [reviewed_job_id, snoozed_job_id]), {})
                self.assertEqual(self._application_operation_state(reopened), before)
            finally:
                reopened.engine.dispose()

    @staticmethod
    def _application_operation_state(store):
        with store.engine.connect() as connection:
            applications = [tuple(row) for row in connection.execute(
                select(m.applications.c.id, m.applications.c.profile_id,
                       m.applications.c.job_id).order_by(m.applications.c.id))]
            operations = [tuple(row) for row in connection.execute(
                select(m.operations.c.id, m.operations.c.kind, m.operations.c.entity_id)
                .order_by(m.operations.c.id))]
        return applications, operations
