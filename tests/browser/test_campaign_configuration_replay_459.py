"""Mounted #459 campaign pause/resume, profile pin and checkpoint replay witness.

Uses only production seams: mounted Chromium saved-search UI, the production
saved-search scheduler, a fictional SourceAdapterRegistry adapter, and the
production worker execute_operation and collection checkpoint path. No direct
database write completes an operation or fabricates worker state.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.parse import urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_history import list_search_history
from services.discovery.sources.collect import configure_source
from services.discovery.sources.contract import (
    CollectionStrategy,
    SearchBatch,
    SourceCapabilities,
    SourceCapability,
    SourceCompany,
    SourceItem,
)
from services.discovery.sources.registry import SourceAdapterRegistry
from services.discovery.sources.remoteok import RemoteOK
from tests.integration.test_spine import PROFILE
from workers import tasks as worker_tasks
from workers.tasks import execute_operation

ROOT = Path(__file__).resolve().parents[2]
JOBS_SEEN = 1
SNAPSHOT_FIELDS = ("id", "name", "criteria", "source_ids", "updated_at")


class _FictionalCampaignAdapter(RemoteOK):
    """Synthetic non-aggregator API adapter; no network or transport is used."""

    def __init__(self, _source, *, transport=None, check=None, calls=None, fail=False):
        if transport is not None:
            raise AssertionError("The fictional campaign adapter never accepts a transport")
        super().__init__(transport=None, check=check)
        self.calls = calls
        self.fail = fail

    def capabilities(self):
        return SourceCapabilities(
            CollectionStrategy.API,
            frozenset({SourceCapability.DISCOVERY}),
        )

    def search(self):
        if self.calls is not None:
            self.calls["search"] += 1
        if self.fail:
            raise AssertionError("Checkpoint replay must not re-enter provider collection")
        company = SourceCompany(
            identity_parts=("campaign-replay-company", "synthetic-employer"),
            name="Synthetic Campaign Employer",
            domain="https://campaign-fixture.invalid",
        )
        item = SourceItem({
            "id": 45901,
            "position": "Synthetic Systems Engineer",
            "company": "Synthetic Campaign Employer",
            "location": "Remote",
            "description": "Maintain synthetic fixture systems and Python services.",
            "tags": ["full-time"],
            "url": "https://campaign-fixture.invalid/jobs/45901",
        }, company)
        return SearchBatch(
            endpoint="https://fixture.invalid/jobs",
            items=(item,),
            complete_inventory=True,
        )


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CampaignConfigurationReplayTests(unittest.TestCase):
    def test_mounted_campaign_pause_resume_checkpoint_replay_pins_snapshots_without_duplicates(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-campaign-replay-browser-") as directory:
            root = Path(directory)
            (root / "outputs").mkdir()
            profile_id = "campaign-replay-browser-profile"
            search_name = "Mounted replay campaign"
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            calls = {"factory": 0, "search": 0}

            def fixture_factory(source, *, transport=None, check=None):
                calls["factory"] += 1
                return _FictionalCampaignAdapter(
                    source, transport=transport, check=check, calls=calls,
                )

            registry = SourceAdapterRegistry((("fixture_campaign", fixture_factory),))
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile({**PROFILE, "id": profile_id})
                expected_profile_version = store.profile(profile_id)["version"]
                source_id = configure_source(
                    store, "campaign-replay-source", provider="fixture_campaign",
                    registry=registry, enabled=True, poll_interval=300, jitter_seconds=0,
                )
            except BaseException:
                store.engine.dispose()
                raise

            def read_operation(operation_id, target=None):
                active = target or store
                with active.engine.connect() as connection:
                    return dict(connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id,
                    )).mappings().one())

            def count_rows(table, target=None):
                active = target or store
                with active.engine.connect() as connection:
                    return len(list(connection.execute(select(table.c.id))))

            worker_env = {
                "MJOBS_DATABASE_URL": store.url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            }
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
                           source_registry=registry),
                log_level="error", timeout_graceful_shutdown=3,
            ))
            server_thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True,
            )
            external_requests = []
            observed_requests = []
            due_at = datetime(2030, 1, 1, tzinfo=timezone.utc)
            try:
                server_thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not server_thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated campaign-replay API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    try:
                        def local_only(route):
                            request = route.request
                            parts = urlsplit(request.url)
                            if (parts.scheme in ("http", "https")
                                    and parts.netloc != urlsplit(origin).netloc):
                                external_requests.append(request.url)
                                route.abort()
                            else:
                                route.continue_()

                        def capture_request(request):
                            observed_requests.append(
                                (request.method, urlsplit(request.url).path),
                            )

                        context.route("**/*", local_only)
                        context.on("request", capture_request)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.evaluate(
                            f"localStorage.setItem('mjobs-profile', {profile_id!r})",
                        )
                        page.reload(wait_until="domcontentloaded")
                        expect(page.get_by_label(
                            "Active profile", exact=True)).to_have_value(profile_id)
                        page.get_by_role("button", name="Sources", exact=True).click()
                        expect(page.get_by_role(
                            "heading", name="Scheduled search profiles")).to_be_visible()

                        page.get_by_label("Search name", exact=True).fill(search_name)
                        page.get_by_label("Include titles", exact=True).fill(
                            "Synthetic systems engineer",
                        )
                        page.get_by_label(
                            "Campaign document policy", exact=True,
                        ).select_option("USER_REQUESTED_REVIEWED_DRAFTS")
                        page.get_by_label(
                            "Allow scheduled discovery for this campaign", exact=True,
                        ).check()
                        page.get_by_label("Campaign daily limit", exact=True).fill("7")
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path == "/search-profiles"
                                and response.request.method == "PUT") as created:
                            page.get_by_role("button", name="Save search", exact=True).click()
                        self.assertEqual(created.value.status, 200, created.value.text())
                        search_id = created.value.json()["id"]

                        def read_search():
                            response = page.request.get(
                                origin + f"/search-profiles/{search_id}",
                            )
                            self.assertEqual(response.status, 200, response.text())
                            return response.json()

                        def configuration(search):
                            return search["criteria"]["campaign_configuration"]

                        schedule = page.get_by_role(
                            "region", name=f'Schedule “{search_name}”',
                        )
                        schedule.get_by_label(
                            "Enable scheduled discovery", exact=True,
                        ).check()
                        schedule.get_by_label(
                            "Interval (seconds)", exact=True,
                        ).fill("300")
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path == "/search-profiles"
                                and response.request.method == "PUT") as schedule_saved:
                            page.get_by_role("button", name="Save schedule", exact=True).click()
                        self.assertEqual(schedule_saved.value.status, 200,
                                         schedule_saved.value.text())

                        created_search = read_search()
                        created_config = configuration(created_search)
                        self.assertEqual(created_config["document_policy"], {
                            "mode": "USER_REQUESTED_REVIEWED_DRAFTS",
                            "require_user_review": True,
                        })
                        self.assertEqual(created_config["automation_policy"], {
                            "allow_scheduled_discovery": True,
                            "require_user_review": True,
                            "external_submission_enabled": False,
                        })
                        self.assertEqual(created_config["limits"], {
                            "hourly": None, "daily": 7, "company": None,
                        })
                        self.assertEqual(created_search["criteria"]["scheduler"], {
                            "enabled": True, "interval_seconds": 300,
                        })

                        page.reload(wait_until="domcontentloaded")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        card = page.locator(".document").filter(has_text=search_name)
                        card.get_by_role("button", name="Edit search", exact=True).click()
                        expect(page.get_by_label(
                            "Campaign document policy", exact=True,
                        )).to_have_value("USER_REQUESTED_REVIEWED_DRAFTS")
                        expect(page.get_by_label(
                            "Allow scheduled discovery for this campaign", exact=True,
                        )).to_be_checked()
                        expect(page.get_by_label(
                            "Campaign daily limit", exact=True,
                        )).to_have_value("7")
                        page.get_by_label(
                            "Campaign document policy", exact=True,
                        ).select_option("APPROVED_PROFILE_ONLY")
                        page.get_by_label("Campaign daily limit", exact=True).fill("9")
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path == "/search-profiles"
                                and response.request.method == "PUT") as edited:
                            page.get_by_role("button", name="Update search", exact=True).click()
                        self.assertEqual(edited.value.status, 200, edited.value.text())
                        self.assertIn(
                            "campaign_configuration", edited.value.request.post_data_json,
                        )

                        edited_search = read_search()
                        edited_config = configuration(edited_search)
                        self.assertEqual(edited_config["document_policy"], {
                            "mode": "APPROVED_PROFILE_ONLY",
                            "require_user_review": True,
                        })
                        self.assertEqual(edited_config["automation_policy"], {
                            "allow_scheduled_discovery": True,
                            "require_user_review": True,
                            "external_submission_enabled": False,
                        })
                        self.assertEqual(edited_config["limits"], {
                            "hourly": None, "daily": 9, "company": None,
                        })
                        self.assertRegex(
                            edited_config["configuration_version"],
                            r"^sha256:[0-9a-f]{64}$",
                        )
                        self.assertNotEqual(
                            edited_config["configuration_version"],
                            created_config["configuration_version"],
                        )
                        self.assertEqual(edited_search["criteria"]["scheduler"], {
                            "enabled": True, "interval_seconds": 300,
                        })

                        page.reload(wait_until="domcontentloaded")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        card = page.locator(".document").filter(has_text=search_name)
                        card.get_by_role("button", name="Edit search", exact=True).click()
                        expect(page.get_by_label(
                            "Campaign document policy", exact=True,
                        )).to_have_value("APPROVED_PROFILE_ONLY")
                        expect(page.get_by_label(
                            "Allow scheduled discovery for this campaign", exact=True,
                        )).to_be_checked()
                        expect(page.get_by_label(
                            "Campaign daily limit", exact=True,
                        )).to_have_value("9")
                        page.get_by_role("button", name="Cancel editing", exact=True).click()

                        with store.engine.connect() as connection:
                            self.assertIsNotNone(connection.execute(select(
                                m.profile_versions.c.id,
                            ).where(
                                m.profile_versions.c.profile_id == profile_id,
                                m.profile_versions.c.version == expected_profile_version,
                            )).scalar_one_or_none())

                        expected_snapshot_one = {
                            key: edited_search[key] for key in SNAPSHOT_FIELDS
                        }
                        first_tick = schedule_due_search_profiles(store, due_at)
                        self.assertEqual(len(first_tick["scheduled"]), 1, first_tick)
                        queued_one = first_tick["scheduled"][0]
                        operation_one_id = queued_one["operation_id"]
                        self.assertEqual(queued_one["search_profile_id"], search_id)
                        self.assertEqual(queued_one["source_id"], source_id)
                        operation_one_queued = read_operation(operation_one_id)
                        self.assertEqual(operation_one_queued["state"], "QUEUED")
                        self.assertEqual(operation_one_queued["attempt_count"], 0)
                        self.assertEqual(operation_one_queued["kind"], "DISCOVER")
                        queued_one_params = operation_one_queued["params"]
                        self.assertEqual(queued_one_params["search_profile_id"], search_id)
                        self.assertEqual(queued_one_params["source_id"], source_id)
                        self.assertEqual(
                            queued_one_params["profile_version"],
                            expected_profile_version,
                        )
                        self.assertEqual(
                            queued_one_params["campaign_snapshot"],
                            expected_snapshot_one,
                        )
                        self.assertEqual(
                            queued_one_params["campaign_snapshot"]["criteria"]
                            ["campaign_configuration"],
                            edited_config,
                        )

                        # Pause the existing queued run through the mounted UI.
                        card = page.locator(".document").filter(has_text=search_name)
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path == "/search-profiles"
                                and response.request.method == "PUT") as paused_queued:
                            card.get_by_role("button", name="Pause search", exact=True).click()
                        self.assertEqual(paused_queued.value.status, 200,
                                         paused_queued.value.text())
                        paused_search = read_search()
                        self.assertFalse(paused_search["enabled"])
                        self.assertEqual(configuration(paused_search), edited_config)
                        expect(card.get_by_text("Search paused", exact=True)).to_be_visible()

                        with patch.dict(os.environ, worker_env):
                            deferred_one = execute_operation(
                                operation_one_id, source_registry=registry,
                            )
                        self.assertEqual(deferred_one["status"], "PAUSED", deferred_one)
                        self.assertEqual(
                            deferred_one.get("error"), "SAVED_SEARCH_PAUSED", deferred_one,
                        )
                        operation_one_paused = read_operation(operation_one_id)
                        self.assertEqual(
                            (operation_one_paused["state"],
                             operation_one_paused["attempt_count"],
                             operation_one_paused["error"]),
                            ("QUEUED", 0, None),
                        )
                        self.assertEqual(operation_one_paused["params"], queued_one_params)
                        self.assertEqual(calls["search"], 0)
                        self.assertEqual(count_rows(m.jobs), 0)
                        self.assertEqual(count_rows(m.postings), 0)

                        card = page.locator(".document").filter(has_text=search_name)
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path == "/search-profiles"
                                and response.request.method == "PUT") as resumed_queued:
                            card.get_by_role("button", name="Resume search", exact=True).click()
                        self.assertEqual(resumed_queued.value.status, 200,
                                         resumed_queued.value.text())
                        resumed_search = read_search()
                        self.assertTrue(resumed_search["enabled"])
                        self.assertEqual(configuration(resumed_search), edited_config)
                        expect(card.get_by_text("Search enabled", exact=True)).to_be_visible()

                        with patch.dict(os.environ, worker_env):
                            completed_one = execute_operation(
                                operation_one_id, source_registry=registry,
                            )
                        self.assertEqual(completed_one["status"], "COMPLETED", completed_one)
                        self.assertIsNone(completed_one.get("error_category"), completed_one)
                        operation_one_completed = read_operation(operation_one_id)
                        self.assertEqual(
                            (operation_one_completed["state"],
                             operation_one_completed["attempt_count"],
                             operation_one_completed["error"]),
                            ("COMPLETED", 1, None),
                        )
                        self.assertNotIn(
                            "resume_collection_checkpoint",
                            operation_one_completed["params"],
                        )
                        self.assertEqual(
                            operation_one_completed["params"]["campaign_snapshot"],
                            expected_snapshot_one,
                        )
                        self.assertEqual(
                            operation_one_completed["params"]["profile_version"],
                            expected_profile_version,
                        )
                        self.assertEqual(calls["search"], 1)
                        self.assertEqual(count_rows(m.jobs), JOBS_SEEN)
                        self.assertEqual(count_rows(m.postings), JOBS_SEEN)
                        self.assertEqual(count_rows(m.applications), 0)

                        duplicate_tick = schedule_due_search_profiles(store, due_at)
                        self.assertEqual(duplicate_tick["scheduled"], [])
                        with store.engine.connect() as connection:
                            self.assertEqual(len(list(connection.execute(
                                select(m.operations.c.id).where(
                                    m.operations.c.kind == "DISCOVER",
                                ),
                            ))), 1)

                        current_search = read_search()
                        expected_snapshot_two = {
                            key: current_search[key] for key in SNAPSHOT_FIELDS
                        }
                        self.assertTrue(current_search["enabled"])
                        self.assertEqual(configuration(current_search), edited_config)
                        # Simulate the source poll interval elapsed between the
                        # two scheduled runs without changing the campaign.
                        with store.engine.begin() as connection:
                            connection.execute(update(m.job_sources).where(
                                m.job_sources.c.id == source_id,
                            ).values(
                                last_attempt=(
                                    datetime.now(timezone.utc)
                                    - timedelta(minutes=10)
                                ).isoformat(),
                            ))
                        due_at_two = due_at + timedelta(minutes=10)
                        second_tick = schedule_due_search_profiles(store, due_at_two)
                        self.assertEqual(len(second_tick["scheduled"]), 1, second_tick)
                        queued_two = second_tick["scheduled"][0]
                        operation_two_id = queued_two["operation_id"]
                        self.assertNotEqual(operation_two_id, operation_one_id)
                        operation_two_queued = read_operation(operation_two_id)
                        self.assertEqual(
                            (operation_two_queued["state"],
                             operation_two_queued["attempt_count"]),
                            ("QUEUED", 0),
                        )
                        queued_two_params = operation_two_queued["params"]
                        self.assertEqual(
                            queued_two_params["campaign_snapshot"],
                            expected_snapshot_two,
                        )
                        self.assertEqual(
                            queued_two_params["profile_version"],
                            expected_profile_version,
                        )
                        self.assertEqual(
                            queued_two_params["campaign_snapshot"]["criteria"]
                            ["campaign_configuration"],
                            edited_config,
                        )

                        # Commit the collection checkpoint, then pause the run
                        # through mounted Chromium before scoring completes.
                        collection_committed = threading.Event()
                        pause_clicked = threading.Event()
                        worker_outcome = {}
                        original_recalculate = worker_tasks.recalculate

                        def pause_before_recalculate(worker_store, worker_profile_id,
                                                     *args, **kwargs):
                            # Synchronization barrier only: after the mounted
                            # pause PUT commits, the original production
                            # recalculate runs and observes the real pause gate.
                            collection_committed.set()
                            if not pause_clicked.wait(timeout=30):
                                raise AssertionError("Mounted pause was not triggered")
                            return original_recalculate(
                                worker_store, worker_profile_id, *args, **kwargs,
                            )

                        def run_checkpoint_worker():
                            try:
                                with patch.dict(os.environ, worker_env), \
                                        patch.object(
                                            worker_tasks, "recalculate",
                                            side_effect=pause_before_recalculate,
                                        ):
                                    worker_outcome["result"] = execute_operation(
                                        operation_two_id, source_registry=registry,
                                    )
                            except BaseException as failure:
                                worker_outcome["error"] = failure

                        checkpoint_thread = threading.Thread(
                            target=run_checkpoint_worker, daemon=True,
                        )
                        checkpoint_thread.start()
                        try:
                            self.assertTrue(
                                collection_committed.wait(20),
                                f"Worker did not commit the campaign checkpoint: {worker_outcome}",
                            )
                            running = read_operation(operation_two_id)
                            self.assertEqual(
                                (running["state"], running["attempt_count"]),
                                ("RUNNING", 1),
                            )
                            self.assertIn(
                                "resume_collection_checkpoint", running["params"],
                            )
                            checkpoint = running["params"][
                                "resume_collection_checkpoint"
                            ]
                            self.assertEqual(
                                (checkpoint["jobs_seen"], checkpoint["duplicates"]),
                                (JOBS_SEEN, 0),
                            )
                            self.assertEqual(calls["search"], 2)
                            self.assertEqual(count_rows(m.jobs), JOBS_SEEN)
                            self.assertEqual(count_rows(m.postings), JOBS_SEEN)

                            card = page.locator(".document").filter(has_text=search_name)
                            with page.expect_response(
                                    lambda response: urlsplit(response.url).path == "/search-profiles"
                                    and response.request.method == "PUT") as paused_run:
                                card.get_by_role(
                                    "button", name="Pause search", exact=True,
                                ).click()
                            self.assertEqual(paused_run.value.status, 200,
                                             paused_run.value.text())
                            paused_run_search = read_search()
                            self.assertFalse(paused_run_search["enabled"])
                            self.assertEqual(
                                configuration(paused_run_search), edited_config,
                            )
                            expect(card.get_by_text(
                                "Search paused", exact=True)).to_be_visible()

                            page.reload(wait_until="domcontentloaded")
                            page.get_by_role("button", name="Sources", exact=True).click()
                            card = page.locator(".document").filter(has_text=search_name)
                            expect(card.get_by_text(
                                "Search paused", exact=True)).to_be_visible()
                            card.get_by_role(
                                "button", name="Edit search", exact=True,
                            ).click()
                            expect(page.get_by_label(
                                "Campaign document policy", exact=True,
                            )).to_have_value("APPROVED_PROFILE_ONLY")
                            expect(page.get_by_label(
                                "Campaign daily limit", exact=True,
                            )).to_have_value("9")
                            expect(page.get_by_label(
                                "Allow scheduled discovery for this campaign", exact=True,
                            )).to_be_checked()
                            page.get_by_role(
                                "button", name="Cancel editing", exact=True,
                            ).click()
                        finally:
                            pause_clicked.set()
                            checkpoint_thread.join(timeout=30)
                        self.assertFalse(
                            checkpoint_thread.is_alive(),
                            "Checkpointed campaign worker did not settle",
                        )
                        if "error" in worker_outcome:
                            raise worker_outcome["error"]
                        deferred_two = worker_outcome["result"]
                        self.assertEqual(deferred_two["status"], "PAUSED", deferred_two)
                        self.assertEqual(
                            deferred_two.get("error_category"),
                            "SAVED_SEARCH_PAUSED",
                            deferred_two,
                        )
                        operation_two_paused = read_operation(operation_two_id)
                        self.assertEqual(
                            (operation_two_paused["state"],
                             operation_two_paused["attempt_count"],
                             operation_two_paused["error"],
                             operation_two_paused["retry_count"]),
                            ("QUEUED", 1, "SAVED_SEARCH_PAUSED", 0),
                        )
                        self.assertEqual(
                            operation_two_paused["recovery_metadata"],
                            {"action": "RESUME"},
                        )
                        self.assertIsNone(operation_two_paused["next_attempt_at"])
                        self.assertEqual(
                            operation_two_paused["params"]["campaign_snapshot"],
                            expected_snapshot_two,
                        )
                        self.assertEqual(
                            operation_two_paused["params"]["profile_version"],
                            expected_profile_version,
                        )
                        self.assertIn(
                            "resume_collection_checkpoint",
                            operation_two_paused["params"],
                        )
                        self.assertEqual(
                            operation_two_paused["params"]
                            ["resume_collection_checkpoint"]["jobs_seen"],
                            JOBS_SEEN,
                        )
                        self.assertEqual(calls["search"], 2)
                        self.assertEqual(count_rows(m.jobs), JOBS_SEEN)
                        self.assertEqual(count_rows(m.postings), JOBS_SEEN)

                        public_paused = page.request.get(
                            origin + f"/operations/{operation_two_id}",
                        )
                        self.assertEqual(public_paused.status, 200, public_paused.text())
                        public_paused_body = public_paused.json()
                        self.assertEqual(
                            (public_paused_body["state"], public_paused_body["error"]),
                            ("QUEUED", "SAVED_SEARCH_PAUSED"),
                        )
                        self.assertNotIn(
                            "resume_collection_checkpoint",
                            public_paused_body["params"],
                        )
                        self.assertEqual(
                            public_paused_body["params"]["campaign_snapshot"],
                            expected_snapshot_two,
                        )
                        self.assertEqual(
                            public_paused_body["params"]["profile_version"],
                            expected_profile_version,
                        )

                        card = page.locator(".document").filter(has_text=search_name)
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path == "/search-profiles"
                                and response.request.method == "PUT") as resumed_run:
                            card.get_by_role(
                                "button", name="Resume search", exact=True,
                            ).click()
                        self.assertEqual(resumed_run.value.status, 200,
                                         resumed_run.value.text())
                        resumed_run_search = read_search()
                        self.assertTrue(resumed_run_search["enabled"])
                        self.assertEqual(
                            configuration(resumed_run_search), edited_config,
                        )
                        expect(card.get_by_text(
                            "Search enabled", exact=True)).to_be_visible()

                        replay_calls = {"factory": 0, "search": 0}

                        def replay_factory(source, *, transport=None, check=None):
                            replay_calls["factory"] += 1
                            return _FictionalCampaignAdapter(
                                source, transport=transport, check=check,
                                calls=replay_calls, fail=True,
                            )

                        replay_registry = SourceAdapterRegistry((
                            ("fixture_campaign", replay_factory),
                        ))
                        with patch.dict(os.environ, worker_env):
                            completed_two = execute_operation(
                                operation_two_id, source_registry=replay_registry,
                            )
                        self.assertEqual(completed_two["status"], "COMPLETED", completed_two)
                        self.assertIsNone(completed_two.get("error_category"), completed_two)
                        self.assertEqual(replay_calls, {"factory": 0, "search": 0})
                        self.assertEqual(calls["search"], 2)
                        operation_two_completed = read_operation(operation_two_id)
                        self.assertEqual(
                            (operation_two_completed["state"],
                             operation_two_completed["attempt_count"],
                             operation_two_completed["retry_count"],
                             operation_two_completed["error"]),
                            ("COMPLETED", 2, 0, None),
                        )
                        self.assertEqual(operation_two_completed["progress"], 100)
                        self.assertNotIn(
                            "resume_collection_checkpoint",
                            operation_two_completed["params"],
                        )
                        self.assertEqual(
                            operation_two_completed["params"]["campaign_snapshot"],
                            expected_snapshot_two,
                        )
                        self.assertEqual(
                            operation_two_completed["params"]["profile_version"],
                            expected_profile_version,
                        )

                        with patch.dict(os.environ, worker_env):
                            self.assertEqual(
                                execute_operation(
                                    operation_two_id, source_registry=replay_registry,
                                )["status"],
                                "ALREADY_CLAIMED_OR_CAPACITY",
                            )
                            self.assertEqual(
                                execute_operation(
                                    operation_one_id, source_registry=registry,
                                )["status"],
                                "ALREADY_CLAIMED_OR_CAPACITY",
                            )
                        self.assertEqual(
                            schedule_due_search_profiles(store, due_at_two)["scheduled"],
                            [],
                        )
                        self.assertEqual(replay_calls, {"factory": 0, "search": 0})
                        self.assertEqual(count_rows(m.jobs), JOBS_SEEN)
                        self.assertEqual(count_rows(m.postings), JOBS_SEEN)
                        self.assertEqual(count_rows(m.applications), 0)

                        with page.expect_response(
                                lambda response: urlsplit(response.url).path
                                == f"/profiles/{profile_id}/search-history") as history_loaded:
                            navigate_to_tab(page, "Activity")
                        self.assertEqual(history_loaded.value.status, 200,
                                         history_loaded.value.text())
                        panel = page.get_by_role(
                            "region", name="Search history", exact=True,
                        )
                        expect(panel.get_by_role(
                            "heading", name="Search history", exact=True,
                        )).to_be_visible()
                        table = panel.get_by_role(
                            "table",
                            name=f"Saved search runs for profile {profile_id}",
                        )
                        expect(table).to_be_visible()
                        rows = table.locator("tbody tr").filter(has_text=search_name)
                        expect(rows).to_have_count(2)
                        expect(rows.nth(0)).to_contain_text("COMPLETED")
                        expect(rows.nth(1)).to_contain_text("COMPLETED")
                        history_response = page.request.get(
                            origin + f"/profiles/{profile_id}/search-history",
                            params={"search_profile_id": search_id},
                        )
                        self.assertEqual(
                            history_response.status, 200, history_response.text(),
                        )
                        history_items = history_response.json()["items"]
                        self.assertEqual(len(history_items), 2)
                        self.assertEqual({
                            item["status"] for item in history_items
                        }, {"COMPLETED"})
                        self.assertEqual({
                            item["search_profile_id"] for item in history_items
                        }, {search_id})
                        self.assertEqual(external_requests, [])
                        self.assertFalse(any(
                            method == "POST" and (
                                path.endswith("/collect")
                                or path == "/discovery"
                                or path == "/applications"
                                or "submit" in path.casefold()
                                or "apply" in path.casefold()
                            )
                            for method, path in observed_requests
                        ), observed_requests)
                    finally:
                        context.close()
                        browser.close()
            finally:
                server.should_exit = True
                server_thread.join(timeout=10)
                if server_thread.is_alive():
                    server.force_exit = True
                    server_thread.join(timeout=5)
                sock.close()
                store.engine.dispose()

            self.assertFalse(
                server_thread.is_alive(),
                "Isolated campaign-replay API did not stop",
            )
            self.assertEqual(external_requests, [])
            reopened = Store(store.url)
            try:
                operation_one_final = read_operation(operation_one_id, reopened)
                operation_two_final = read_operation(operation_two_id, reopened)
                self.assertEqual(
                    (operation_one_final["state"], operation_one_final["attempt_count"]),
                    ("COMPLETED", 1),
                )
                self.assertEqual(
                    (operation_two_final["state"],
                     operation_two_final["attempt_count"],
                     operation_two_final["retry_count"]),
                    ("COMPLETED", 2, 0),
                )
                self.assertEqual(
                    operation_one_final["params"]["campaign_snapshot"],
                    expected_snapshot_one,
                )
                self.assertEqual(
                    operation_two_final["params"]["campaign_snapshot"],
                    expected_snapshot_two,
                )
                self.assertEqual(
                    operation_one_final["params"]["profile_version"],
                    expected_profile_version,
                )
                self.assertEqual(
                    operation_two_final["params"]["profile_version"],
                    expected_profile_version,
                )
                self.assertEqual(count_rows(m.jobs, reopened), JOBS_SEEN)
                self.assertEqual(count_rows(m.postings, reopened), JOBS_SEEN)
                self.assertEqual(count_rows(m.applications, reopened), 0)
                with reopened.engine.connect() as connection:
                    search_row = connection.execute(select(
                        m.search_profiles.c.enabled,
                        m.search_profiles.c.criteria,
                    ).where(
                        m.search_profiles.c.id == search_id,
                    )).mappings().one()
                    self.assertTrue(search_row["enabled"])
                    self.assertEqual(
                        search_row["criteria"]["campaign_configuration"],
                        edited_config,
                    )

                    def audit_count(action, entity_id=None):
                        statement = select(m.audit.c.id).where(m.audit.c.action == action)
                        if entity_id is not None:
                            statement = statement.where(m.audit.c.entity_id == entity_id)
                        return len(list(connection.execute(statement)))

                    self.assertEqual(
                        audit_count("SOURCE_COLLECTION_COMPLETE", source_id), 2,
                    )
                    self.assertEqual(
                        audit_count("SEARCH_PROFILE_SCHEDULE_ENQUEUED", search_id), 2,
                    )
                    self.assertEqual(
                        audit_count("SEARCH_RUN_COMPLETED", profile_id), 2,
                    )
                    self.assertEqual(
                        audit_count("SEARCH_RUN_FAILED", profile_id), 0,
                    )
                    self.assertEqual(
                        audit_count("DISCOVER_PAUSED_AFTER_FAILURE", operation_two_id), 1,
                    )
                    self.assertEqual(
                        audit_count("OPERATION_ATTEMPT_STARTED", operation_one_id), 1,
                    )
                    self.assertEqual(
                        audit_count("OPERATION_ATTEMPT_STARTED", operation_two_id), 2,
                    )

                runs = list_search_history(
                    reopened, profile_id, search_profile_id=search_id,
                )["runs"]
                self.assertEqual(len(runs), 2)
                by_id = {run["run_id"]: run for run in runs}
                self.assertEqual(set(by_id), {
                    f"{operation_one_id}:1", f"{operation_two_id}:2",
                })
                first_run = by_id[f"{operation_one_id}:1"]
                second_run = by_id[f"{operation_two_id}:2"]
                for run, snapshot in (
                    (first_run, expected_snapshot_one),
                    (second_run, expected_snapshot_two),
                ):
                    self.assertEqual(run["status"], "COMPLETED")
                    self.assertEqual(run["profile_id"], profile_id)
                    self.assertEqual(run["campaign_id"], search_id)
                    self.assertEqual(run["campaign_snapshot"], snapshot)
                    self.assertEqual(run["profile_version"], expected_profile_version)
                    self.assertEqual(run["results"], JOBS_SEEN)
                    self.assertEqual(run["duplicates"], 0)
                    self.assertEqual(run["errors"], [])
                self.assertEqual(first_run["new_jobs"], 1)
                self.assertEqual(second_run["new_jobs"], 0)
            finally:
                reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
