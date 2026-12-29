"""The Activity tab reads safe audit summaries for only the selected profile."""
from pathlib import Path
import tempfile
import threading
import time
import unittest

import httpx
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.company_feed import import_company_feed_jobs
from fixtures.mock_server import fixture_server
from services.applications.mock_adapter import apply_mock
from services.documents.generate import prepare
from services.discovery.pipeline import discover
from services.discovery.search_profiles import save_search_profile
from services.tracking.applications import add_application_note, set_application_pipeline_status
from workers.dispatch import enqueue_operation
from workers.operations import claim
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.test_fleet_t11_audit_failure_recovery import (
    PRIVATE_ERROR_CANARY, exercise_public_prepare_failure_recovery,
)
from cli.ui_navigation import navigate_to_tab


ROOT = Path(__file__).resolve().parents[2]


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


class AuditHistoryBrowserTests(unittest.TestCase):
    def test_activity_history_is_profile_scoped_and_survives_reload(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-audit-history-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Synthetic Applicant",
                                "email": "other@example.invalid"})
            save_search_profile(store, {
                "id": "browser-audit-search-profile",
                "profile_id": "fixture",
                "name": "Synthetic saved search",
                "include_titles": ["Private synthetic search phrase"],
            })
            with fixture_server() as fixture_origin:
                discover(store, fixture_origin, "fixture")
                verify_discovered_jobs(store)
                application_id = prepare(store, store.jobs("fixture")[0]["id"],
                                         "fixture", root)
                record_mock_slot_reviews(store, application_id, fixture_origin)
                submitted = apply_mock(store, application_id, fixture_origin, root,
                                       submit=True)
                self.assertEqual(submitted["state"], "CONFIRMED")
            preparation = enqueue_operation(store, "PREPARE", "fixture", {
                "job_id": store.jobs("fixture")[0]["id"]})
            set_application_pipeline_status(store, "fixture", application_id,
                                            "APPLIED", "browser-audit-status")
            add_application_note(store, "fixture", application_id,
                                 "Private synthetic recruiter note", "browser-audit-note")
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "browser-audit-merge-company", "name": "Browser Merge Employer",
                    "domain": "browser-merge.example",
                })
            first_source = upsert_company_job_source(
                store, company_id="browser-audit-merge-company", provider="rss",
                tenant_identifier="rss-board", public_api_url="https://browser-merge.example/rss.json",
                collection_strategy="PUBLIC_JSON", discovered_automatically=True,
                profile_id="fixture",
            )
            second_source = upsert_company_job_source(
                store, company_id="browser-audit-merge-company", provider="greenhouse",
                tenant_identifier="gh-board", public_api_url="https://browser-merge.example/greenhouse.json",
                collection_strategy="PUBLIC_JSON",
            )
            application_url = "https://browser-merge.example/careers/apply/req-1"
            for source, provider, tenant, external_id in (
                (first_source, "rss", "rss-board", "rss-req-1"),
                (second_source, "greenhouse", "gh-board", "gh-req-1"),
            ):
                import_company_feed_jobs(
                    store, company_id="browser-audit-merge-company", source_id=source["id"],
                    provider=provider, tenant=tenant, endpoint=source["endpoint"],
                    strategy="PUBLIC_JSON", profile_id="fixture",
                    items=[{"id": external_id, "title": "Systems Administrator",
                            "description": "Manage synthetic systems", "location": "Remote",
                            "url": application_url}],
                )
            with store.engine.begin() as connection:
                connection.execute(m.audit.insert().values(
                    id="other-history", entity_id="other", action="PROFILE_SAVED",
                    payload={"value": "other-private-setting"},
                    timestamp="2026-10-07T10:01:00+00:00"))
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
                        self.fail("Isolated audit-history API did not start")
                    time.sleep(0.02)
                # Produce real failure/success events through this uvicorn API,
                # then recreate Store+API before the mounted Activity proof.
                failure_job = next(row for row in store.jobs("fixture")
                                   if row["id"] != store.application(application_id)["job_id"])
                with httpx.Client(base_url=origin, trust_env=False, timeout=10) as api_client:
                    recovery = exercise_public_prepare_failure_recovery(
                        api_client, store, root, failure_job["id"])
                claim(store, preparation)
                server.should_exit = True
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), "owned pre-reopen API must stop")
                saved_url = store.url
                store.engine.dispose()
                store = Store(saved_url)
                app = create_app(store, "http://127.0.0.1:1", root,
                                 "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
                thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Reopened audit-history API did not start")
                    time.sleep(0.02)
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context()
                    external = []

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "AI Settings")
                    page.get_by_label("Job scoring provider", exact=True).select_option("ollama")
                    page.get_by_label("Job scoring model", exact=True).fill("llama3.2:3b")
                    page.get_by_role("button", name="Save AI task settings", exact=True).click()
                    expect(page.get_by_text("AI task settings saved for this profile.", exact=True)).to_be_visible()
                    before_cost_policy_ids = page.evaluate("""async () => {
                        const response = await fetch('/profiles/fixture/audit-history');
                        const history = await response.json();
                        return history.events.filter(event => event.type === 'SETTING_CHANGED')
                            .map(event => event.id);
                    }""")
                    cost_panel = page.get_by_role("region", name="AI cost controls")
                    cost_panel.get_by_role("button", name="Save AI cost policy", exact=True).click()
                    expect(page.get_by_text("AI cost policy saved for this profile.", exact=True)).to_be_visible()
                    after_default_cost_policy_ids = page.evaluate("""async () => {
                        const response = await fetch('/profiles/fixture/audit-history');
                        const history = await response.json();
                        return history.events.filter(event => event.type === 'SETTING_CHANGED')
                            .map(event => event.id);
                    }""")
                    self.assertEqual(after_default_cost_policy_ids, before_cost_policy_ids)
                    cost_panel.get_by_label("Minimum deterministic score", exact=True).fill("74")
                    cost_panel.get_by_role("button", name="Save AI cost policy", exact=True).click()
                    expect(page.get_by_text("AI cost policy saved for this profile.", exact=True)).to_be_visible()
                    after_changed_cost_policy_ids = page.evaluate("""async () => {
                        const response = await fetch('/profiles/fixture/audit-history');
                        const history = await response.json();
                        return history.events.filter(event => event.type === 'SETTING_CHANGED')
                            .map(event => event.id);
                    }""")
                    new_cost_policy_ids = [event_id for event_id in after_changed_cost_policy_ids
                                           if event_id not in before_cost_policy_ids]
                    self.assertEqual(len(new_cost_policy_ids), 1)
                    cost_panel.get_by_role("button", name="Save AI cost policy", exact=True).click()
                    expect(page.get_by_text("AI cost policy saved for this profile.", exact=True)).to_be_visible()
                    after_repeated_cost_policy_ids = page.evaluate("""async () => {
                        const response = await fetch('/profiles/fixture/audit-history');
                        const history = await response.json();
                        return history.events.filter(event => event.type === 'SETTING_CHANGED')
                            .map(event => event.id);
                    }""")
                    self.assertEqual(after_repeated_cost_policy_ids, after_changed_cost_policy_ids)
                    navigate_to_tab(page, "Activity")
                    history = page.get_by_role("list", name="Audit history")
                    expect(history).to_contain_text("A profile setting changed")
                    expect(history).to_contain_text("Job added to this profile's search")
                    expect(history).to_contain_text("Job match scored")
                    expect(history).to_contain_text("Application status reported by you")
                    expect(history).to_contain_text("Application note added")
                    expect(history).to_contain_text("Application preparation queued")
                    expect(history).to_contain_text("Application preparation started")
                    expect(history).to_contain_text("Application preparation failed")
                    expect(history).to_contain_text("Resume prepared")
                    expect(history).to_contain_text("Cover letter prepared")
                    self.assertEqual(history.locator("li").filter(
                        has_text="Application preparation failed").count(), 1)
                    expect(history).not_to_contain_text(PRIVATE_ERROR_CANARY)
                    expect(history).not_to_contain_text("audit-private-retry-request")
                    expect(history).not_to_contain_text("NotADirectoryError")
                    expect(history).not_to_contain_text("FileExistsError")
                    expect(history).to_contain_text("Application submitted to the local mock ATS")
                    expect(history).to_contain_text("Fictional mock application outcome confirmed")
                    expect(history).to_contain_text(
                        "New source posting attached to an existing job")
                    expect(history).not_to_contain_text(application_url)
                    expect(history).not_to_contain_text("Private synthetic recruiter note")
                    expect(history).not_to_contain_text("job_scoring")
                    expect(history).not_to_contain_text("ollama")
                    expect(history).not_to_contain_text("llama3.2:3b")
                    expect(history).not_to_contain_text("Minimum deterministic score")
                    before_search_setting_ids = page.evaluate("""async () => {
                        const response = await fetch('/profiles/fixture/audit-history');
                        const history = await response.json();
                        return history.events.filter(event => event.type === 'SETTING_CHANGED')
                            .map(event => event.id);
                    }""")
                    page.get_by_role("button", name="Sources", exact=True).click()
                    page.get_by_role("button", name="Pause search", exact=True).click()
                    expect(page.get_by_role("button", name="Resume search", exact=True)).to_be_visible()
                    after_search_settings = page.evaluate("""async () => {
                        const response = await fetch('/profiles/fixture/audit-history');
                        const history = await response.json();
                        return history.events.filter(event => event.type === 'SETTING_CHANGED')
                            .map(event => event.id);
                    }""")
                    new_search_setting_ids = [event_id for event_id in after_search_settings
                                              if event_id not in before_search_setting_ids]
                    self.assertEqual(len(new_search_setting_ids), 1)
                    before_source_setting_ids = after_search_settings
                    page.get_by_role("button", name="Sources", exact=True).click()
                    source_card = page.locator(f'[data-source-id="{first_source["id"]}"]')
                    expect(source_card).to_be_visible()
                    source_card.get_by_role(
                        "button", name="Pin Browser Merge Employer source", exact=True
                    ).click()
                    source_card.get_by_role(
                        "button", name="Disable Browser Merge Employer source", exact=True
                    ).click()
                    source_card.get_by_role(
                        "button", name="Watch Browser Merge Employer source", exact=True
                    ).click()
                    # Hold the last write before it reaches the API so this ordering
                    # regression is exercised even on a fast local machine.
                    pending_unwatch = []
                    watch_url = f'{origin}/company-sources/{first_source["id"]}/watch'

                    def hold_unwatch(route):
                        self.assertEqual(route.request.method, "PUT")
                        self.assertEqual(route.request.post_data_json, {"watched": False})
                        pending_unwatch.append(route)

                    page.route(watch_url, hold_unwatch)
                    unwatch = source_card.get_by_role(
                        "button", name="Unwatch Browser Merge Employer source", exact=True)
                    unwatch.click()
                    deadline = time.monotonic() + 5
                    while not pending_unwatch and time.monotonic() < deadline:
                        page.wait_for_timeout(20)
                    self.assertEqual(len(pending_unwatch), 1)
                    expect(unwatch).to_be_disabled()
                    pending_unwatch[0].continue_()
                    page.unroute(watch_url, hold_unwatch)
                    # A click dispatches the write; it does not await its transaction.
                    # The refreshed, enabled control proves the saved state was read back
                    # before the independent audit-history request below.
                    expect(source_card.get_by_role(
                        "button", name="Watch Browser Merge Employer source", exact=True
                    )).to_be_enabled()
                    after_source_settings = page.evaluate("""async () => {
                        const response = await fetch('/profiles/fixture/audit-history');
                        const history = await response.json();
                        return history.events.filter(event => event.type === 'SETTING_CHANGED')
                            .map(event => event.id);
                    }""")
                    self.assertEqual(len([event_id for event_id in after_source_settings
                                          if event_id not in before_source_setting_ids]), 4)
                    navigate_to_tab(page, "Activity")
                    history = page.get_by_role("list", name="Audit history")
                    expect(history).to_contain_text("A profile setting changed")
                    expect(history).not_to_contain_text("Private synthetic search phrase")
                    expect(history).not_to_contain_text(first_source["id"])
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Activity")
                    reloaded_history = page.get_by_role("list", name="Audit history")
                    expect(reloaded_history).to_contain_text("A profile setting changed")
                    self.assertEqual(reloaded_history.locator("li").filter(
                        has_text="A profile setting changed").count(),
                        len(before_source_setting_ids) + 4)
                    expect(reloaded_history).not_to_contain_text("other-private-setting")
                    expect(reloaded_history).to_contain_text("Application status reported by you")
                    expect(reloaded_history).to_contain_text("Application preparation failed")
                    expect(reloaded_history).to_contain_text("Resume prepared")
                    expect(reloaded_history).to_contain_text("Cover letter prepared")
                    expect(reloaded_history).not_to_contain_text(PRIVATE_ERROR_CANARY)
                    reloaded_events = page.evaluate("""async () => {
                        const response = await fetch('/profiles/fixture/audit-history');
                        return (await response.json()).events;
                    }""")
                    self.assertEqual([event["id"] for event in reloaded_events
                                      if event["type"] == "APPLICATION_FAILED"], recovery["failure_ids"])
                    self.assertTrue(set(recovery["generated_ids"]).issubset(
                        {event["id"] for event in reloaded_events}))
                    expect(reloaded_history).to_contain_text(
                        "Application submitted to the local mock ATS")
                    expect(reloaded_history).to_contain_text(
                        "New source posting attached to an existing job")
                    navigate_to_tab(page, "Profile")
                    page.get_by_label("Active profile", exact=True).select_option("other")
                    navigate_to_tab(page, "Activity")
                    other_history = page.get_by_role("list", name="Audit history")
                    expect(other_history).to_contain_text("Profile details updated")
                    expect(other_history).not_to_contain_text("A profile setting changed")
                    expect(other_history).not_to_contain_text("Application status reported by you")
                    expect(other_history).not_to_contain_text("Application preparation failed")
                    expect(other_history).not_to_contain_text("Resume prepared")
                    expect(other_history).not_to_contain_text("Cover letter prepared")
                    expect(other_history).not_to_contain_text(PRIVATE_ERROR_CANARY)
                    expect(other_history).not_to_contain_text(
                        "Application submitted to the local mock ATS")
                    expect(other_history).not_to_contain_text(
                        "Fictional mock application outcome confirmed")
                    expect(other_history).not_to_contain_text(
                        "New source posting attached to an existing job")
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                store.engine.dispose()
