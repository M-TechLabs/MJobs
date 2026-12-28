"""Synthetic loopback browser proof for mounted Automation company-wide pause (Refs #154).

All browser traffic is restricted to the owned loopback origin. No provider
traffic, external submission, or real applicant data is used.
"""
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now as store_now
from services.audit_history import record_company_discovered
from services.company_discovery.monitoring import (
    configure_monitoring,
    queue_refresh,
    source_version,
)
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.pause import COMPANY_AUTOMATION_PAUSE_ACTION
from services.tracking.job_tasks import (
    create_job_task,
    pending_job_task_reminders,
    queue_due_job_task_reminders,
)
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


def _audit_pause_events(store):
    with store.engine.connect() as connection:
        return list(connection.execute(
            select(m.audit.c.entity_id, m.audit.c.action, m.audit.c.payload, m.audit.c.timestamp)
            .where(m.audit.c.action == COMPANY_AUTOMATION_PAUSE_ACTION)
            .order_by(m.audit.c.timestamp, m.audit.c.id)
        ).mappings())


def _table_rows(store, table):
    with store.engine.connect() as connection:
        return [dict(row) for row in connection.execute(
            select(table).order_by(table.c.id)
        ).mappings()]


def _pause_requests(page_requests, method=None):
    return [
        row for row in page_requests
        if row["method"] in {"GET", "PUT"}
        and "/pause" in urlsplit(row["url"]).path
        and (method is None or row["method"] == method)
    ]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CompanyPauseAutomationMount154BrowserTests(unittest.TestCase):
    def test_synthetic_loopback_company_pause_reload_refusal_conflict_and_resume_once(self):
        temp = tempfile.TemporaryDirectory(prefix="mjobs-company-pause-mount-154-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        database_url = f"sqlite:///{(root / 'company-pause-mount.db').as_posix()}"
        store = Store(database_url)
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        store.save_profile(copy.deepcopy(PROFILE))
        store.save_profile({
            **copy.deepcopy(PROFILE),
            "id": "other-154",
            "name": "Other Synthetic Applicant",
            "email": "other@example.test",
            "facts": [dict(fact) for fact in PROFILE["facts"]],
            "answers": [dict(answer) for answer in PROFILE["answers"]],
        })
        store.save_profile({
            **copy.deepcopy(PROFILE),
            "id": "peer-154",
            "name": "Peer Synthetic Applicant",
            "email": "peer@example.test",
            "facts": [dict(fact) for fact in PROFILE["facts"]],
            "answers": [dict(answer) for answer in PROFILE["answers"]],
        })
        target_company_id = identity("public-company-origin", "https://employer.example")
        other_company_id = identity("public-company-origin", "https://other.example")
        fixture_profile_version = store.profile("fixture")["version"]
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=target_company_id, name="Pause Automation Fixture Employer", domain="",
            ))
            connection.execute(m.companies.insert().values(
                id=other_company_id, name="Untouched Automation Fixture Employer", domain="",
            ))
            connection.execute(m.jobs.insert().values(
                id="pause-job-154", company_id=target_company_id,
                requisition="PAUSE-154", title="Synthetic Pause Role",
                description="Synthetic fixture role.", skills=[], location="Remote",
                remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id="pause-route-154", job_id="pause-job-154",
                company_id=target_company_id, provider="GREENHOUSE",
                tenant="example", requisition="PAUSE-154",
                url="https://employer.example/jobs/PAUSE-154",
            ))
            connection.execute(m.applications.insert().values(
                id="pause-app-154", job_id="pause-job-154",
                route_id="pause-route-154", profile_id="fixture",
                profile_version=fixture_profile_version, state="QUEUED",
                target="MOCK", fact_ids=[], trace=[], document_version=1,
                confirmation=None, created_at=store_now(), submitted_at=None,
            ))

        source_a = upsert_company_job_source(
            store, company_id=target_company_id, provider="json_feed",
            tenant_identifier=target_company_id,
            career_url="https://employer.example/careers/a",
            feed_url="https://employer.example/jobs-a.json",
            collection_strategy="PUBLIC_JSON", confidence=0.45, enabled=True,
            discovered_automatically=True, profile_id="fixture",
        )
        source_b = upsert_company_job_source(
            store, company_id=target_company_id, provider="rss",
            tenant_identifier=target_company_id,
            career_url="https://employer.example/careers/b",
            feed_url="https://employer.example/jobs-b.xml",
            collection_strategy="RSS", confidence=0.45, enabled=True,
            discovered_automatically=True, profile_id="fixture",
        )
        other_source = upsert_company_job_source(
            store, company_id=other_company_id, provider="json_feed",
            tenant_identifier=other_company_id,
            career_url="https://other.example/careers",
            feed_url="https://other.example/jobs.json",
            collection_strategy="PUBLIC_JSON", confidence=0.45, enabled=True,
            discovered_automatically=True, profile_id="fixture",
        )
        with store.engine.begin() as connection:
            record_company_discovered(connection, "peer-154", target_company_id)
        self.assertNotEqual(source_a["id"], target_company_id)
        self.assertNotEqual(source_b["id"], target_company_id)
        self.assertNotEqual(source_a["id"], source_b["id"])
        self.assertNotEqual(other_source["id"], other_company_id)
        for source in (source_a, source_b, other_source):
            configure_monitoring(store, source["id"], source_version(source), 0, 3600)
        queued_refresh = queue_refresh(store, source_a["id"], "fixture")

        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        due_local = (now - timedelta(minutes=2)).replace(tzinfo=None).isoformat(timespec="minutes")
        task = create_job_task(
            store, "fixture", "pause-job-154", "Synthetic reminder stays unchanged",
            due_local, "UTC", "pause-reminder-154",
        )
        reminders_before = queue_due_job_task_reminders(store, "fixture", at=now)
        self.assertEqual([row["task_id"] for row in reminders_before], [task["id"]])
        self.assertEqual(len(pending_job_task_reminders(store, "fixture")), 1)

        baseline_sources = _table_rows(store, m.company_sources)
        baseline_monitoring = _table_rows(store, m.company_source_monitoring)
        baseline_operations = _table_rows(store, m.operations)
        baseline_applications = _table_rows(store, m.applications)
        self.assertEqual([row["id"] for row in baseline_operations], [queued_refresh["operation_id"]])
        self.assertTrue(all(row["enabled"] for row in baseline_sources))

        environment = {
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(root / "outputs"),
            "MJOBS_MOCK_ORIGIN": "",
        }
        app = create_app(
            store, "http://127.0.0.1:1", root / "outputs",
            redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        client = httpx.Client(base_url=origin, timeout=5.0, trust_env=False)
        target_path = f"/profiles/fixture/companies/{target_company_id}/pause"
        other_path = f"/profiles/fixture/companies/{other_company_id}/pause"
        try:
            with patch.dict(os.environ, environment):
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated loopback API did not start")
                    time.sleep(0.02)

                settings_before = client.get("/settings").json()
                self.assertIs(settings_before["external_submission_enabled"], False)
                policy_before = client.get(
                    "/profiles/fixture/source-submission-policy").json()
                self.assertIs(policy_before["external_submission_enabled"], False)
                manual_mode_before = client.get(
                    "/profiles/fixture/applications/pause-app-154/automation-mode").json()
                self.assertIsNone(manual_mode_before["mode"])
                self.assertEqual(manual_mode_before["revision"], 0)
                self.assertIs(manual_mode_before["external_submission_enabled"], False)
                self.assertEqual(
                    next(option for option in manual_mode_before["available_modes"]
                         if option["mode"] == "MANUAL")["available"],
                    True,
                )
                self.assertEqual(
                    next(option for option in manual_mode_before["available_modes"]
                         if option["mode"] == "AUTO_SUBMIT"),
                    {"mode": "AUTO_SUBMIT", "available": False,
                     "reason": "EXTERNAL_SUBMISSION_DISABLED"},
                )

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = None
                    try:
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        external = []
                        page_requests = []
                        pause_responses = []

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.on("request", lambda request: page_requests.append({
                            "method": request.method,
                            "url": request.url,
                            "body": request.post_data,
                        }) if "/pause" in urlsplit(request.url).path else None)

                        def record_pause_response(response):
                            if "/pause" in urlsplit(response.url).path:
                                pause_responses.append({
                                    "status": response.status,
                                    "method": response.request.method,
                                    "url": response.url,
                                })

                        page.on("response", record_pause_response)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.locator("#active-profile").select_option("fixture")
                        page.get_by_role("button", name="Automation", exact=True).click()
                        automation = page.get_by_role("region", name="Automation overview")
                        expect(automation).to_be_visible()
                        scope_label = automation.locator('.automation-company-pause-scope')
                        expect(scope_label).to_be_visible()
                        expect(scope_label).to_contain_text("Company-wide pause")
                        expect(automation).to_contain_text(
                            "These rows are preferences, not submission consent")
                        expect(automation).to_contain_text("External submission OFF")
                        expect(automation).to_contain_text(
                            "Company-wide pause stops every source and queued automation")
                        expect(automation).to_contain_text("associated profiles")
                        expect(automation).to_contain_text("Source-level pauses, monitoring settings")
                        expect(automation).to_contain_text("manual review")
                        expect(automation).to_contain_text("submit it yourself")
                        table = automation.get_by_role("table", name="Company discovery schedule")
                        target_rows = table.get_by_role("row").filter(
                            has_text="Pause Automation Fixture Employer")
                        other_row = table.get_by_role("row").filter(
                            has_text="Untouched Automation Fixture Employer")
                        expect(target_rows).to_have_count(2)
                        expect(other_row).to_have_count(1)
                        pause_button = target_rows.first.get_by_role(
                            "button", name="Pause all automation for Pause Automation Fixture Employer")
                        expect(pause_button).to_be_enabled()
                        expect(other_row.get_by_role(
                            "button", name="Pause all automation for Untouched Automation Fixture Employer",
                        )).to_be_enabled()

                        initial_gets = _pause_requests(page_requests, "GET")
                        self.assertEqual(
                            {row["url"].split("?", 1)[0] for row in initial_gets},
                            {f"{origin}{target_path}", f"{origin}{other_path}"},
                        )
                        for row in page_requests:
                            self.assertNotIn(source_a["id"], row["url"])
                            self.assertNotIn(source_b["id"], row["url"])
                            self.assertNotIn(other_source["id"], row["url"])

                        with page.expect_response(
                            lambda response: response.request.method == "PUT"
                            and response.url.endswith(target_path)
                        ) as paused_info:
                            pause_button.click()
                        paused_body = paused_info.value.json()
                        self.assertEqual(paused_body["profile_id"], "fixture")
                        self.assertEqual(paused_body["company_id"], target_company_id)
                        self.assertIs(paused_body["paused"], True)
                        self.assertEqual(paused_body["revision"], 1)
                        self.assertIsNone(paused_body["reason"])
                        self.assertIsInstance(paused_body["updated_at"], str)
                        expect(target_rows.nth(0)).to_contain_text("Company paused")
                        expect(target_rows.nth(0)).to_contain_text("PAUSED")
                        expect(target_rows.nth(1)).to_contain_text("Company paused")
                        expect(target_rows.nth(1)).to_contain_text("PAUSED")
                        expect(other_row).to_contain_text("Enabled")
                        expect(other_row).not_to_contain_text("Company paused")

                        browser_puts = _pause_requests(page_requests, "PUT")
                        self.assertEqual(len(browser_puts), 1)
                        self.assertEqual(json.loads(browser_puts[0]["body"]), {
                            "paused": True, "expected_revision": 0,
                        })
                        self.assertTrue(browser_puts[0]["url"].endswith(target_path))
                        target_gets = [
                            row for row in _pause_requests(page_requests, "GET")
                            if row["url"].endswith(target_path)
                        ]
                        self.assertEqual(len(target_gets), 2)

                        events = _audit_pause_events(store)
                        self.assertEqual(len(events), 1)
                        self.assertEqual(events[0]["entity_id"], target_company_id)
                        self.assertEqual(events[0]["payload"], {
                            "company_id": target_company_id,
                            "paused": True,
                            "previous_paused": False,
                            "revision": 1,
                            "reason": None,
                            "updated_at": paused_body["updated_at"],
                        })
                        self.assertEqual(_table_rows(store, m.company_sources), baseline_sources)
                        self.assertEqual(_table_rows(store, m.company_source_monitoring), baseline_monitoring)
                        self.assertEqual(_table_rows(store, m.operations), baseline_operations)
                        self.assertEqual(_table_rows(store, m.applications), baseline_applications)
                        self.assertEqual(client.get("/settings").json(), settings_before)
                        self.assertEqual(
                            client.get("/profiles/fixture/source-submission-policy").json(),
                            policy_before,
                        )
                        self.assertEqual(
                            client.get(
                                "/profiles/fixture/applications/pause-app-154/automation-mode",
                            ).json(),
                            manual_mode_before,
                        )
                        self.assertEqual(pending_job_task_reminders(store, "fixture"), reminders_before)
                        self.assertEqual(
                            queue_due_job_task_reminders(store, "fixture", at=now),
                            reminders_before,
                        )
                        automation_text = automation.inner_text()
                        self.assertNotIn("fixture", automation_text)
                        self.assertNotIn("other-154", automation_text)
                        self.assertNotIn("alex@example.test", automation_text)
                        self.assertNotIn("Other Synthetic Applicant", automation_text)

                        # Reload reads the durable company-wide pause back from the API.
                        page.reload(wait_until="domcontentloaded")
                        expect(page.locator("#active-profile")).to_have_value("fixture")
                        page.get_by_role("button", name="Automation", exact=True).click()
                        automation = page.get_by_role("region", name="Automation overview")
                        table = automation.get_by_role("table", name="Company discovery schedule")
                        target_rows = table.get_by_role("row").filter(
                            has_text="Pause Automation Fixture Employer")
                        expect(target_rows).to_have_count(2)
                        expect(target_rows.first).to_contain_text("Company paused")
                        expect(target_rows.first.get_by_role(
                            "button", name="Resume all automation for Pause Automation Fixture Employer",
                        )).to_be_enabled()
                        self.assertEqual(
                            client.get(target_path).json()["revision"], 1,
                        )

                        # The company-wide pause is shared by another associated profile.
                        page.locator("#active-profile").select_option("peer-154")
                        expect(target_rows.first).to_contain_text("Company paused")
                        expect(target_rows.first.get_by_role(
                            "button", name="Resume all automation for Pause Automation Fixture Employer",
                        )).to_be_enabled()
                        self.assertEqual(client.get(target_path).json()["paused"], True)

                        # A profile without the company association gets a UI refusal and API 404.
                        page.locator("#active-profile").select_option("other-154")
                        expect(target_rows.first).to_contain_text("Unavailable for this profile")
                        expect(automation).to_contain_text(
                            "Company-wide pause is unavailable for this profile.")
                        expect(table.get_by_role(
                            "button", name="Pause all automation for Pause Automation Fixture Employer",
                        )).to_have_count(0)
                        refusal_url = f"{origin}/profiles/other-154/companies/{target_company_id}/pause"
                        refusal_get = client.get(
                            f"/profiles/other-154/companies/{target_company_id}/pause")
                        self.assertEqual(refusal_get.status_code, 404)
                        self.assertEqual(refusal_get.json(), {"detail": {"code": "COMPANY_NOT_FOUND"}})
                        refusal_put = client.put(
                            f"/profiles/other-154/companies/{target_company_id}/pause",
                            json={"paused": True, "expected_revision": 0},
                        )
                        self.assertEqual(refusal_put.status_code, 404)
                        self.assertEqual(refusal_put.json(), {"detail": {"code": "COMPANY_NOT_FOUND"}})
                        self.assertEqual(len(_audit_pause_events(store)), 1)
                        self.assertTrue(any(
                            row["status"] == 404 and row["url"].startswith(refusal_url)
                            for row in pause_responses
                        ))

                        page.locator("#active-profile").select_option("fixture")
                        expect(target_rows.first.get_by_role(
                            "button", name="Resume all automation for Pause Automation Fixture Employer",
                        )).to_be_enabled()

                        # Another tab resumes first: the UI passes stale revision, gets 409,
                        # reloads the latest state, and does not write a duplicate event.
                        external_resume = client.put(target_path, json={
                            "paused": False, "expected_revision": 1,
                        })
                        self.assertEqual(external_resume.status_code, 200)
                        self.assertEqual(external_resume.json()["revision"], 2)
                        self.assertIs(external_resume.json()["paused"], False)
                        with page.expect_response(
                            lambda response: response.request.method == "PUT"
                            and response.url.endswith(target_path)
                        ) as conflict_info:
                            target_rows.first.get_by_role(
                                "button", name="Resume all automation for Pause Automation Fixture Employer",
                            ).click()
                        self.assertEqual(conflict_info.value.status, 409)
                        self.assertEqual(conflict_info.value.json(), {
                            "detail": {"code": "COMPANY_PAUSE_REVISION_CONFLICT"},
                        })
                        expect(target_rows.first.locator(
                            '.automation-company-pause-message[role="status"]',
                        )).to_contain_text("Reloaded the latest state before retrying.")
                        expect(target_rows.first).to_contain_text("Enabled")
                        expect(target_rows.first.get_by_role(
                            "button", name="Pause all automation for Pause Automation Fixture Employer",
                        )).to_be_enabled()
                        self.assertEqual(len(_audit_pause_events(store)), 2)
                        target_responses = [
                            row for row in pause_responses if row["url"].endswith(target_path)
                        ]
                        self.assertEqual(
                            [row["status"] for row in target_responses[-2:]],
                            [409, 200],
                        )
                        self.assertEqual(_table_rows(store, m.operations), baseline_operations)

                        # Pause again with the reloaded revision, then double-click resume.
                        with page.expect_response(
                            lambda response: response.request.method == "PUT"
                            and response.url.endswith(target_path)
                        ) as paused_again_info:
                            target_rows.first.get_by_role(
                                "button", name="Pause all automation for Pause Automation Fixture Employer",
                            ).click()
                        self.assertEqual(paused_again_info.value.status, 200)
                        self.assertEqual(paused_again_info.value.json()["revision"], 3)
                        expect(target_rows.first).to_contain_text("Company paused")
                        expect(target_rows.first.get_by_role(
                            "button", name="Resume all automation for Pause Automation Fixture Employer",
                        )).to_be_enabled()
                        resume_button = target_rows.first.get_by_role(
                            "button", name="Resume all automation for Pause Automation Fixture Employer")
                        with page.expect_response(
                            lambda response: response.request.method == "PUT"
                            and response.url.endswith(target_path)
                        ) as resumed_once_info:
                            resume_button.evaluate("(element) => { element.click(); element.click(); }")
                        self.assertEqual(resumed_once_info.value.status, 200)
                        self.assertIs(resumed_once_info.value.json()["paused"], False)
                        self.assertEqual(resumed_once_info.value.json()["revision"], 4)
                        expect(target_rows.first.get_by_role(
                            "button", name="Pause all automation for Pause Automation Fixture Employer",
                        )).to_be_enabled()
                        expect(target_rows.first).to_contain_text("Enabled")
                        expect(target_rows.nth(1)).to_contain_text("Enabled")
                        expect(other_row).to_contain_text("Enabled")

                        final_put_bodies = [
                            json.loads(row["body"]) for row in _pause_requests(page_requests, "PUT")
                            if row["url"].endswith(target_path)
                        ]
                        self.assertEqual(final_put_bodies, [
                            {"paused": True, "expected_revision": 0},
                            {"paused": False, "expected_revision": 1},
                            {"paused": True, "expected_revision": 2},
                            {"paused": False, "expected_revision": 3},
                        ])
                        events = _audit_pause_events(store)
                        self.assertEqual([event["payload"]["revision"] for event in events], [1, 2, 3, 4])
                        self.assertEqual(
                            [event["payload"]["paused"] for event in events],
                            [True, False, True, False],
                        )
                        self.assertEqual({event["entity_id"] for event in events}, {target_company_id})
                        self.assertEqual(_table_rows(store, m.company_sources), baseline_sources)
                        self.assertEqual(_table_rows(store, m.company_source_monitoring), baseline_monitoring)
                        self.assertEqual(_table_rows(store, m.operations), baseline_operations)
                        self.assertEqual(_table_rows(store, m.applications), baseline_applications)
                        self.assertEqual(client.get("/settings").json(), settings_before)
                        self.assertEqual(
                            client.get("/profiles/fixture/source-submission-policy").json(),
                            policy_before,
                        )
                        self.assertEqual(
                            client.get(
                                "/profiles/fixture/applications/pause-app-154/automation-mode",
                            ).json(),
                            manual_mode_before,
                        )
                        self.assertEqual(pending_job_task_reminders(store, "fixture"), reminders_before)
                        self.assertEqual(
                            queue_due_job_task_reminders(store, "fixture", at=now),
                            reminders_before,
                        )
                        self.assertEqual(client.get(target_path).json()["revision"], 4)
                        self.assertIs(client.get(target_path).json()["paused"], False)
                        self.assertEqual(external, [])
                    finally:
                        try:
                            if context is not None:
                                context.close()
                        finally:
                            browser.close()
        finally:
            client.close()
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
            store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated loopback API must stop")


if __name__ == "__main__":
    unittest.main()
