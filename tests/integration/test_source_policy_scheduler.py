"""Source capability, policy, search-profile and scheduler acceptance."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import httpx

from fastapi.testclient import TestClient
from sqlalchemy import event, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.scheduler import (
    read_source_policy_schedule,
    schedule_due_search_profiles,
    schedule_due_sources,
)
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.contract import CollectionStrategy, SourceCapability
from services.discovery.sources.registry import source_adapter
from tests.integration.test_spine import PROFILE
from tests.integration.test_greenhouse import RAW
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation


class SourcePolicySchedulerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(PROFILE)
    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def second_profile(self):
        profile = {
            **PROFILE,
            "id": "fixture-two",
            "email": "second@example.test",
            "facts": [dict(row) for row in PROFILE["facts"]],
            "answers": [dict(row) for row in PROFILE.get("answers", [])],
        }
        self.store.save_profile(profile)
        return profile["id"]

    def add_source_policy_search(self, search_id, source_id, *, enabled=True, scheduler=None):
        save_search_profile(self.store, {
            "id": search_id, "profile_id": "fixture", "name": search_id,
            "enabled": enabled, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [source_id],
            **({"scheduler": scheduler} if scheduler is not None else {}),
        })

    def source_schedule(self, source_id, at):
        with self.store.engine.connect() as connection:
            sources = [dict(row) for row in connection.execute(select(m.job_sources)).mappings()]
        return next(row for row in read_source_policy_schedule(
            self.store, sources, at)["sources"] if row["source_id"] == source_id)

    def test_source_policy_schedule_reports_disabled_sources_as_paused(self):
        source_id = configure_source(
            self.store, "schedule-paused", enabled=False, jitter_seconds=0)

        projection = self.source_schedule(source_id, datetime(2026, 10, 1, 12, tzinfo=timezone.utc))

        self.assertEqual(projection, {
            "source_id": source_id, "state": "PAUSED",
            "eligible_after": None, "basis": "SOURCE_POLICY",
        })

    def test_source_policy_schedule_reports_backoff_as_an_eligibility_lower_bound(self):
        source_id = configure_source(
            self.store, "schedule-backoff", poll_interval=300, jitter_seconds=0)
        self.add_source_policy_search("backoff-search", source_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == source_id).values(
                    last_attempt="2026-10-01T12:00:00+00:00",
                    backoff_until="2026-10-01T12:15:00+00:00"))

        projection = self.source_schedule(
            source_id, datetime(2026, 10, 1, 12, 1, tzinfo=timezone.utc))

        self.assertEqual(projection, {
            "source_id": source_id, "state": "ELIGIBLE_AFTER",
            "eligible_after": "2026-10-01T12:15:00+00:00",
            "basis": "SOURCE_POLICY_LOWER_BOUND",
        })

    def test_source_policy_schedule_reports_current_queued_and_running_work(self):
        at = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        queued_source = configure_source(self.store, "schedule-queued", jitter_seconds=0)
        running_source = configure_source(self.store, "schedule-running", jitter_seconds=0)
        self.add_source_policy_search("queued-search", queued_source)
        self.add_source_policy_search("running-search", running_source)
        queued_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "source_id": queued_source, "profile_ids": ["fixture"],
            "scheduler": "source-policy-v1", "scheduled_for": "initial",
        })
        running_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "source_id": running_source, "profile_ids": ["fixture"],
            "scheduler": "source-policy-v1", "scheduled_for": "initial",
        })
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == running_id).values(
                    state="RUNNING", started_at=at.isoformat(), last_attempt_at=at.isoformat()))

        queued = self.source_schedule(queued_source, at)
        running = self.source_schedule(running_source, at)

        self.assertEqual(queued["state"], "ACTIVE_QUEUED")
        self.assertIsNone(queued["eligible_after"])
        self.assertEqual(running["state"], "ACTIVE_RUNNING")
        self.assertIsNone(running["eligible_after"])
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.operations.c.state).where(
                m.operations.c.id == queued_id)).scalar_one(), "QUEUED")

    def test_source_policy_schedule_does_not_label_unrelated_active_work_as_collection(self):
        source_id = configure_source(
            self.store, "schedule-unrelated-active", jitter_seconds=0)
        self.add_source_policy_search("unrelated-active-search", source_id)
        enqueue_operation(self.store, "PREPARE", "fixture", {"source_id": source_id})

        projection = self.source_schedule(
            source_id, datetime(2026, 10, 1, 12, tzinfo=timezone.utc))

        self.assertEqual(projection, {
            "source_id": source_id, "state": "UNKNOWN_OTHER_SCHEDULE",
            "eligible_after": None, "basis": None,
        })

    def test_source_policy_schedule_uses_unknown_when_profile_read_is_capped(self):
        source_id = configure_source(
            self.store, "schedule-profile-overflow", jitter_seconds=0)
        self.add_source_policy_search("overflow-search", source_id)

        with patch("services.discovery.scheduler.MAX_SOURCE_POLICY_PROFILES", 0):
            projection = self.source_schedule(
                source_id, datetime(2026, 10, 1, 12, tzinfo=timezone.utc))

        self.assertEqual(projection, {
            "source_id": source_id, "state": "UNKNOWN_OTHER_SCHEDULE",
            "eligible_after": None, "basis": None,
        })

    def test_source_policy_schedule_uses_unknown_when_active_operation_read_is_capped(self):
        source_id = configure_source(
            self.store, "schedule-active-overflow", jitter_seconds=0)
        self.add_source_policy_search("overflow-active-search", source_id)
        enqueue_operation(self.store, "DISCOVER", "fixture", {"source_id": source_id})
        enqueue_operation(self.store, "PREPARE", "fixture", {"source_id": source_id})

        with patch("services.discovery.scheduler.MAX_SOURCE_POLICY_ACTIVE_OPERATIONS", 1):
            projection = self.source_schedule(
                source_id, datetime(2026, 10, 1, 12, tzinfo=timezone.utc))

        self.assertEqual(projection, {
            "source_id": source_id, "state": "UNKNOWN_OTHER_SCHEDULE",
            "eligible_after": None, "basis": None,
        })

    def test_source_policy_schedule_uses_unknown_for_malformed_source_rows(self):
        source_id = configure_source(
            self.store, "schedule-malformed-source-row", jitter_seconds=0)
        self.add_source_policy_search("malformed-source-search", source_id)
        with self.store.engine.connect() as connection:
            sources = [dict(row) for row in connection.execute(select(m.job_sources)).mappings()]
        malformed = dict(sources[0])
        malformed.pop("id")

        projection = read_source_policy_schedule(
            self.store, [malformed], datetime(2026, 10, 1, 12, tzinfo=timezone.utc))

        self.assertEqual(projection["sources"], [{
            "source_id": None, "state": "UNKNOWN_OTHER_SCHEDULE",
            "eligible_after": None, "basis": None,
        }])

    def test_source_policy_schedule_batch_reads_bound_collectors_once(self):
        bound_source = configure_source(
            self.store, "schedule-bound-company", jitter_seconds=0)
        ordinary_source = configure_source(
            self.store, "schedule-unbound-company", jitter_seconds=0)
        self.add_source_policy_search("bound-company-search", bound_source)
        self.add_source_policy_search("unbound-company-search", ordinary_source)
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="schedule-bound-company-record", name="Bound Employer", domain=""))
            connection.execute(m.company_sources.insert().values(
                id="schedule-bound-company-row", company_id="schedule-bound-company-record",
                provider="greenhouse", tenant="schedule-bound-company",
                endpoint="https://boards-api.greenhouse.io/v1/boards/schedule-bound-company/jobs",
                career_url="https://employer.example/careers",
                discovered_automatically=True, collection_strategy="API",
                collector_source_id=bound_source,
            ))
            connection.execute(m.company_sources.insert().values(
                id="schedule-not-automatic-row", company_id="schedule-bound-company-record",
                provider="rss", tenant="schedule-not-automatic",
                endpoint="https://employer.example/jobs.rss",
                career_url="https://employer.example/careers",
                discovered_automatically=False, collection_strategy="RSS",
                collector_source_id=ordinary_source,
            ))
            connection.execute(m.company_sources.insert().values(
                id="schedule-no-careers-row", company_id="schedule-bound-company-record",
                provider="json_feed", tenant="schedule-no-careers",
                endpoint="https://employer.example/jobs.json",
                career_url="", discovered_automatically=True,
                collection_strategy="PUBLIC_JSON", collector_source_id=ordinary_source,
            ))
        with self.store.engine.connect() as connection:
            sources = [dict(row) for row in connection.execute(select(m.job_sources)).mappings()]

        company_source_queries = []
        def capture_company_source_query(_conn, _cursor, statement, _parameters, _context, _executemany):
            if "company_job_sources" in statement.casefold():
                company_source_queries.append(statement)

        event.listen(self.store.engine, "before_cursor_execute", capture_company_source_query)
        try:
            projections = read_source_policy_schedule(
                self.store, sources, datetime(2026, 10, 1, 12, tzinfo=timezone.utc))["sources"]
        finally:
            event.remove(self.store.engine, "before_cursor_execute", capture_company_source_query)

        by_source = {row["source_id"]: row for row in projections}
        self.assertEqual(by_source[bound_source]["state"], "UNKNOWN_OTHER_SCHEDULE")
        self.assertEqual(by_source[ordinary_source]["state"], "ELIGIBLE_NOW")
        self.assertEqual(len(company_source_queries), 1)

    def test_source_policy_schedule_reports_no_enabled_matching_search_profile(self):
        source_id = configure_source(
            self.store, "schedule-no-profile", jitter_seconds=0)
        self.add_source_policy_search("disabled-search", source_id, enabled=False)

        projection = self.source_schedule(
            source_id, datetime(2026, 10, 1, 12, tzinfo=timezone.utc))

        self.assertEqual(projection, {
            "source_id": source_id, "state": "NO_ELIGIBLE_PROFILE",
            "eligible_after": None, "basis": "SOURCE_POLICY",
        })

    def test_source_policy_schedule_does_not_claim_a_source_wide_time_for_saved_search_lanes(self):
        source_id = configure_source(
            self.store, "schedule-other-lane", jitter_seconds=0)
        self.add_source_policy_search(
            "saved-search-lane", source_id,
            scheduler={"enabled": True, "interval_seconds": 600})

        projection = self.source_schedule(
            source_id, datetime(2026, 10, 1, 12, tzinfo=timezone.utc))

        self.assertEqual(projection, {
            "source_id": source_id, "state": "UNKNOWN_OTHER_SCHEDULE",
            "eligible_after": None, "basis": None,
        })

    def test_source_policy_schedule_does_not_claim_a_time_for_malformed_saved_search_settings(self):
        source_id = configure_source(
            self.store, "schedule-malformed-lane", jitter_seconds=0)
        self.add_source_policy_search(
            "malformed-search-lane", source_id,
            scheduler={"enabled": True, "interval_seconds": 600})
        with self.store.engine.begin() as connection:
            criteria = dict(connection.execute(select(m.search_profiles.c.criteria).where(
                m.search_profiles.c.id == "malformed-search-lane")).scalar_one())
            criteria["scheduler"] = {"enabled": True, "interval_seconds": 0}
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "malformed-search-lane").values(criteria=criteria))

        projection = self.source_schedule(
            source_id, datetime(2026, 10, 1, 12, tzinfo=timezone.utc))

        self.assertEqual(projection, {
            "source_id": source_id, "state": "UNKNOWN_OTHER_SCHEDULE",
            "eligible_after": None, "basis": None,
        })

    def test_source_policy_schedule_reports_due_sources_as_eligible_now_without_mutation(self):
        at = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        source_id = configure_source(
            self.store, "schedule-now", poll_interval=300, jitter_seconds=0)
        self.add_source_policy_search("current-search", source_id)
        before = self.store.workspace_status()

        projection = self.source_schedule(source_id, at)

        self.assertEqual(projection, {
            "source_id": source_id, "state": "ELIGIBLE_NOW",
            "eligible_after": None, "basis": "SOURCE_POLICY_LOWER_BOUND",
        })
        self.assertEqual(self.store.workspace_status(), before)

    def set_discovery_switch(self, enabled):
        self.store.save_profile({**PROFILE, "preferences": {"automation_switches": {
            "discovery_enabled": enabled,
            "company_discovery_enabled": True,
            "ai_processing_enabled": False,
            "document_generation_enabled": True,
            "application_prep_enabled": True,
            "auto_submit_enabled": False,
        }}})

    def test_source_policy_schedule_ignores_discovery_off_profiles(self):
        at = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        source_id = configure_source(self.store, "schedule-switch", poll_interval=300, jitter_seconds=0)
        self.add_source_policy_search("off-search", source_id)
        self.set_discovery_switch(False)

        off = self.source_schedule(source_id, at)
        self.assertEqual(off, {
            "source_id": source_id, "state": "NO_ELIGIBLE_PROFILE",
            "eligible_after": None, "basis": "SOURCE_POLICY",
        })

        second = self.second_profile()
        save_search_profile(self.store, {
            "id": "on-search", "profile_id": second, "name": "on-search",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [source_id],
        })
        on = self.source_schedule(source_id, at)
        self.assertEqual(on, {
            "source_id": source_id, "state": "ELIGIBLE_NOW",
            "eligible_after": None, "basis": "SOURCE_POLICY_LOWER_BOUND",
        })

    def test_scheduled_source_skips_off_profile_and_still_schedules_on_profile(self):
        at = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        second = self.second_profile()
        source_id = configure_source(self.store, "switch-lane", poll_interval=900, jitter_seconds=0)
        for identifier, profile_id in (("one", "fixture"), ("two", second)):
            save_search_profile(self.store, {
                "id": identifier, "profile_id": profile_id, "name": identifier,
                "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
                "employment_types": [], "source_ids": [],
            })
        self.set_discovery_switch(False)

        result = schedule_due_sources(self.store, at)

        scheduled = [row for row in result["scheduled"] if row["source_id"] == source_id]
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0]["profile_ids"], [second])
        with self.store.engine.connect() as connection:
            names = {row.id: row.enabled for row in connection.execute(select(
                m.search_profiles.c.id, m.search_profiles.c.enabled)).all()}
        self.assertEqual(names, {"one": True, "two": True})

    def test_source_is_not_scheduled_when_every_matching_profile_is_discovery_off(self):
        at = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        source_id = configure_source(self.store, "all-off-lane", poll_interval=900, jitter_seconds=0)
        self.add_source_policy_search("only-search", source_id)
        self.set_discovery_switch(False)

        result = schedule_due_sources(self.store, at)

        self.assertFalse(any(row["source_id"] == source_id for row in result["scheduled"]))
        self.assertIn(source_id, {row["source_id"] for row in result["skipped"]})
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER")).all(), [])

    def test_stale_discovery_off_profile_stays_fail_closed(self):
        at = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        legacy_source = configure_source(
            self.store, "stale-off-legacy", poll_interval=900, jitter_seconds=0)
        saved_source = configure_source(
            self.store, "stale-off-saved", poll_interval=900, jitter_seconds=0)
        self.add_source_policy_search("stale-off-legacy-search", legacy_source)
        self.add_source_policy_search(
            "stale-off-saved-search", saved_source,
            scheduler={"enabled": True, "interval_seconds": 600})
        self.set_discovery_switch(False)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.profiles).where(
                m.profiles.c.id == "fixture").values(version="e" * 64))

        for source_id in (legacy_source, saved_source):
            self.assertEqual(self.source_schedule(source_id, at), {
                "source_id": source_id, "state": "NO_ELIGIBLE_PROFILE",
                "eligible_after": None, "basis": "SOURCE_POLICY",
            })
        result = schedule_due_sources(self.store, at)
        self.assertEqual(result["scheduled"], [])
        self.assertEqual(result["saved_searches"]["scheduled"], [])
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER")).all(), [])

    def test_stale_profile_with_unknown_discovery_switch_fails_closed(self):
        at = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        source_id = configure_source(
            self.store, "stale-unknown", poll_interval=900, jitter_seconds=0)
        self.add_source_policy_search("stale-unknown-search", source_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.profiles).where(
                m.profiles.c.id == "fixture").values(version="e" * 64))
            connection.execute(m.profile_versions.delete().where(
                m.profile_versions.c.profile_id == "fixture"))

        self.assertEqual(self.source_schedule(source_id, at), {
            "source_id": source_id, "state": "NO_ELIGIBLE_PROFILE",
            "eligible_after": None, "basis": "SOURCE_POLICY",
        })
        result = schedule_due_sources(self.store, at)
        self.assertEqual(result["scheduled"], [])
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER")).all(), [])

    def test_source_declares_typed_capabilities_and_persists_complete_policy(self):
        source_id = configure_source(
            self.store, "example", poll_interval=1800, concurrency=2,
            request_timeout=12, rate_limit=30, jitter_seconds=17,
        )
        with self.store.engine.connect() as connection:
            source = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id)).mappings().one())
        capabilities = source_adapter(source).capabilities()
        self.assertEqual(capabilities.strategy, CollectionStrategy.API)
        self.assertTrue(capabilities.supports(SourceCapability.DISCOVERY))
        self.assertTrue(capabilities.supports(SourceCapability.SALARY))
        self.assertTrue(capabilities.supports(SourceCapability.APPLICATION_REDIRECT))
        self.assertFalse(capabilities.supports(SourceCapability.DIRECT_APPLICATION))
        self.assertEqual(source["capabilities"], capabilities.as_dict())
        self.assertEqual(
            (source["poll_interval"], source["concurrency"], source["request_timeout"],
             source["rate_limit"], source["jitter_seconds"]),
            (1800, 2, 12, 30, 17),
        )
        adapter = source_adapter(source)
        self.assertEqual((adapter.request_timeout, adapter.rate_limit, adapter.concurrency), (12, 30, 2))

    def test_search_profiles_are_data_driven_persistent_and_source_scoped(self):
        first = configure_source(self.store, "first")
        second = configure_source(self.store, "second")
        with TestClient(create_app(
                self.store, "http://127.0.0.1:8090", self.root,
                "redis://127.0.0.1:1/0", operation_mode="PERSONAL")) as client:
            response = client.put("/search-profiles", json={
                "id": "infra", "profile_id": "fixture", "name": "Remote Infrastructure",
                "include_titles": ["System Administrator", "system administrator", "NOC Engineer"],
                "exclude_titles": ["Senior"],
                "required_keywords": ["Active Directory", "Microsoft 365"],
                "optional_keywords": ["Azure"], "excluded_keywords": ["commission"],
                "exact_phrases": ["Group Policy"], "technology_aliases": {"Microsoft 365": ["M365"]},
                "required_skills": ["M365", "Active Directory"], "optional_skills": ["Rubrik"], "excluded_skills": ["AWS"],
                "company_include": ["Example"], "company_exclude": ["Staffing"],
                "remote": "REQUIRED", "work_arrangements": ["REMOTE"],
                "countries": ["US"], "states": ["TX"], "cities": ["Sherman"],
                "remote_regions": ["TX", "OK"], "employment_types": ["FULL_TIME"],
                "experience_levels": ["MID", "SENIOR"], "salary_min": 90000, "salary_max": 180000,
                "salary_period": "YEAR", "salary_known_only": True, "salary_unknown_allowed": False,
                "date_window": "CUSTOM", "date_start": "2026-09-01T00:00:00Z", "date_end": "2026-10-31T23:59:59Z",
                "clearance_levels": ["NONE_STATED", "PUBLIC_TRUST"], "exclude_clearance_required": False,
                "excluded_work_authorization_flags": ["NO_SPONSORSHIP", "US_CITIZENSHIP_REQUIRED"],
                "excluded_conditions": ["ON_CALL", "NIGHT_SHIFT", "COMMISSION"], "max_travel_percent": 25,
                "source_ids": [first],
            })
            self.assertEqual(response.status_code, 200)
            client.put("/search-profiles", json={
                "id": "support", "profile_id": "fixture", "name": "Support",
                "include_titles": ["Technical Support Engineer"], "source_ids": [second],
            }).raise_for_status()
            rows = client.get("/search-profiles", params={"profile_id": "fixture"}).json()["search_profiles"]
        self.assertEqual(len(rows), 2)
        infra = next(row for row in rows if row["id"] == "infra")
        self.assertEqual(infra["criteria"]["include_titles"], ["System Administrator", "NOC Engineer"])
        self.assertEqual(infra["criteria"]["remote"], "REQUIRED")
        self.assertEqual(infra["criteria"]["exclude_titles"], ["Senior"])
        self.assertEqual(infra["criteria"]["required_keywords"], ["Active Directory", "Microsoft 365"])
        self.assertEqual(infra["criteria"]["technology_aliases"], {"Microsoft 365": ["M365"]})
        self.assertEqual(infra["criteria"]["required_skills"], ["MICROSOFT_365", "ACTIVE_DIRECTORY"])
        self.assertEqual(infra["criteria"]["optional_skills"], ["RUBRIK"])
        self.assertEqual(infra["criteria"]["excluded_skills"], ["AWS"])
        self.assertEqual(infra["criteria"]["work_arrangements"], ["REMOTE"])
        self.assertEqual(infra["criteria"]["remote_regions"], ["TX", "OK"])
        self.assertEqual(infra["criteria"]["experience_levels"], ["MID", "SENIOR"])
        self.assertEqual((infra["criteria"]["salary_min"], infra["criteria"]["salary_max"], infra["criteria"]["salary_period"]), (90000.0, 180000.0, "YEAR"))
        self.assertEqual(infra["criteria"]["date_window"], "CUSTOM")
        self.assertTrue(infra["criteria"]["date_start"].endswith("+00:00"))
        self.assertEqual(infra["criteria"]["clearance_levels"], ["NONE_STATED", "PUBLIC_TRUST"])
        self.assertEqual(infra["criteria"]["excluded_work_authorization_flags"], ["NO_SPONSORSHIP", "US_CITIZENSHIP_REQUIRED"])
        self.assertEqual(infra["criteria"]["excluded_conditions"], ["ON_CALL", "NIGHT_SHIFT", "COMMISSION"])
        self.assertEqual(infra["criteria"]["max_travel_percent"], 25.0)
        self.assertEqual(infra["source_ids"], [first])
        self.assertEqual(self.store.count("search_profiles"), 2)

    def test_scheduler_respects_independent_source_cadence_and_deduplicates_ticks(self):
        second_profile = self.second_profile()
        fast = configure_source(self.store, "fast", poll_interval=900, jitter_seconds=0)
        slow = configure_source(self.store, "slow", poll_interval=1800, jitter_seconds=0)
        for identifier, profile_id in (("one", "fixture"), ("two", second_profile)):
            save_search_profile(self.store, {
                "id": identifier, "profile_id": profile_id, "name": identifier,
                "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
                "employment_types": [], "source_ids": [],
            })
        at = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        first_tick = schedule_due_sources(self.store, at)
        self.assertEqual({row["source_id"] for row in first_tick["scheduled"]}, {fast, slow})
        self.assertTrue(all(row["profile_ids"] == ["fixture", "fixture-two"] for row in first_tick["scheduled"]))
        self.assertEqual({row["operation_id"] for row in first_tick["scheduled"]}, {
            identity("operation-task", "DISCOVER", f"collect:{fast}:initial"),
            identity("operation-task", "DISCOVER", f"collect:{slow}:initial"),
        })
        self.assertEqual(schedule_due_sources(self.store, at)["scheduled"], [])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).values(state="COMPLETED"))
            connection.execute(update(m.job_sources).values(last_attempt=at.isoformat()))
        later = schedule_due_sources(self.store, at + timedelta(minutes=15))
        self.assertEqual([row["source_id"] for row in later["scheduled"]], [fast])
        reasons = {row["source_id"]: row["reason"] for row in later["skipped"]}
        self.assertEqual(reasons[slow], "NOT_DUE")

    def test_same_collection_window_replay_keeps_original_operation_when_profiles_change(self):
        source_id = configure_source(self.store, "profile-change", poll_interval=900,
                                     jitter_seconds=0)
        save_search_profile(self.store, {
            "id": "one", "profile_id": "fixture", "name": "one", "enabled": True,
            "include_titles": ["Engineer"], "remote": "ANY", "employment_types": [],
            "source_ids": [],
        })
        at = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        first = schedule_due_sources(self.store, at)["scheduled"][0]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == first["operation_id"]).values(state="COMPLETED"))

        second_profile = self.second_profile()
        save_search_profile(self.store, {
            "id": "two", "profile_id": second_profile, "name": "two", "enabled": True,
            "include_titles": ["Engineer"], "remote": "ANY", "employment_types": [],
            "source_ids": [],
        })
        replay = schedule_due_sources(self.store, at)["scheduled"][0]

        self.assertEqual(replay["operation_id"], first["operation_id"])
        with self.store.engine.connect() as connection:
            operations = list(connection.execute(select(m.operations)).mappings())
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["params"]["profile_ids"], ["fixture"])

    def test_scheduled_collection_fetches_once_then_rescores_other_profiles(self):
        second_profile = self.second_profile()
        source_id = configure_source(self.store, "scheduled", jitter_seconds=0)
        operation = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "source_id": source_id, "profile_ids": ["fixture", second_profile],
            "scheduled_for": "initial", "scheduler": "source-policy-v1",
        })
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }
        with patch.dict("os.environ", environment), \
                patch("workers.tasks.collect_source") as collect, \
                patch("workers.tasks.recalculate") as recalculate:
            result = execute_operation(operation)
        self.assertEqual(result["status"], "COMPLETED")
        collect.assert_called_once()
        # The worker opens its own Store; verify the source/profile arguments.
        self.assertEqual(collect.call_args.args[1:3], (source_id, "fixture"))
        recalculate.assert_called_once()
        self.assertEqual(recalculate.call_args.args[1], second_profile)

    def test_scheduled_search_history_counts_new_unchanged_and_updated_source_rows(self):
        source_id = configure_source(self.store, "example", jitter_seconds=0)
        search_id = "morning-proof"
        save_search_profile(self.store, {
            "id": search_id, "profile_id": "fixture", "name": "Morning discovery", "enabled": True,
            "source_ids": [source_id], "scheduler": {"enabled": True, "interval_seconds": 300},
        })
        initial = {**RAW, "id": 1235, "internal_job_id": 5679, "title": "Platform Engineer",
                   "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1235"}
        extra = {**initial, "id": 1236, "internal_job_id": 5680, "title": "Support Engineer",
                 "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1236"}
        rows = [RAW, initial]

        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "boards-api.greenhouse.io")
            data = {"jobs": rows} if request.url.path.endswith("/jobs") else {"name": "Example"}
            return httpx.Response(200, json=data)

        transport = httpx.MockTransport(respond)

        def capture(*args, **kwargs):
            return collect_source(*args, **kwargs, transport=transport)

        tick = datetime.now(timezone.utc)
        environment = {
            "MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1", "MJOBS_OUTPUT_DIR": str(self.root),
        }
        with patch.dict(os.environ, environment), patch("workers.tasks.collect_source", side_effect=capture):
            first, = schedule_due_search_profiles(self.store, tick)["scheduled"]
            self.assertEqual(execute_operation(first["operation_id"])["status"], "COMPLETED")
            # Set the fixture's persisted provider clock back so two scheduled
            # reads can exercise the real cooldown check without waiting.
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id)
                                   .values(last_attempt=(tick - timedelta(minutes=6)).isoformat()))
            rows = [RAW, {**initial, "content": "<p>Updated description</p>"}, extra]
            second, = schedule_due_search_profiles(self.store, tick + timedelta(minutes=6))["scheduled"]
            self.assertEqual(execute_operation(second["operation_id"])["status"], "COMPLETED")

        reopened = Store(self.store.url)
        try:
            with TestClient(create_app(reopened, "http://127.0.0.1:1", self.root,
                                       operation_mode="PERSONAL")) as client:
                response = client.get("/profiles/fixture/search-history", params={"search_profile_id": search_id})
                response.raise_for_status()
                latest, original = response.json()["items"]
                self.assertEqual(latest["posting_activity"], {"new": 1, "unchanged": 1, "updated": 1})
                # An unchanged posting in a later batch is a re-observation.
                self.assertEqual(latest["duplicates"], 0)
                self.assertEqual(original["posting_activity"], {"new": 2, "unchanged": 0, "updated": 0})
                self.assertEqual(original["duplicates"], 0)
        finally:
            reopened.engine.dispose()

    def test_due_discovery_survives_store_restart_and_completes_once(self):
        source_id = configure_source(self.store, "restart-synthetic", jitter_seconds=0)
        save_search_profile(self.store, {
            "id": "restart-synthetic", "profile_id": "fixture", "name": "Restart synthetic",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [source_id],
        })
        self.store.engine.dispose()

        scheduler_once = """
import json
import os
from pathlib import Path
from services.discovery import scheduler
from types import SimpleNamespace
# This process test owns SQLite/outbox persistence; Redis transport is a
# bounded recorder, not an ambient workstation service.
class HeartbeatRecorder:
    def set(self, key, value, ex):
        Path(os.environ["MJOBS_SCHEDULER_TICK_REPORT"] + ".heartbeat").write_text(
            json.dumps({"key": key, "value": json.loads(value), "ttl": ex}), encoding="utf-8")
    def close(self):
        pass
scheduler.Redis = SimpleNamespace(from_url=lambda *args, **kwargs: HeartbeatRecorder())
schedule_due_sources = scheduler.schedule_due_sources
def capture_tick(*args, **kwargs):
    result = schedule_due_sources(*args, **kwargs)
    Path(os.environ["MJOBS_SCHEDULER_TICK_REPORT"]).write_text(
        json.dumps(result, sort_keys=True), encoding="utf-8")
    return result
scheduler.schedule_due_sources = capture_tick
def stop_after_tick(_seconds):
    raise SystemExit(0)
scheduler.time.sleep = stop_after_tick
scheduler.run_forever()
"""
        environment = {
            key: os.environ[key]
            for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
            if key in os.environ
        }
        environment.update({
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_SCHEDULER_TICK_SECONDS": "5",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/15",
        })
        project_root = Path(__file__).resolve().parents[2]

        def run_scheduler_process(name):
            report_path = self.root / f"{name}-tick.json"
            report_path.unlink(missing_ok=True)
            process_environment = {**environment, "MJOBS_SCHEDULER_TICK_REPORT": str(report_path)}
            completed = subprocess.run(
                [sys.executable, "-c", scheduler_once], cwd=project_root, env=process_environment,
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(report_path.is_file(), "scheduler process did not execute a tick")
            heartbeat = json.loads(Path(str(report_path) + ".heartbeat").read_text(encoding="utf-8"))
            self.assertEqual(heartbeat["key"], "mjobs:runtime:scheduler:last_success")
            self.assertEqual(heartbeat["value"]["interval_seconds"], 5)
            self.assertTrue(heartbeat["value"]["timestamp"])
            self.assertGreater(heartbeat["ttl"], 5)
            return json.loads(report_path.read_text(encoding="utf-8"))

        first_tick = run_scheduler_process("scheduler-first")
        restarted = Store(self.store.url)
        try:
            self.assertEqual(len(first_tick["scheduled"]), 1)
            self.assertEqual(first_tick["scheduled"][0]["source_id"], source_id)
            with restarted.engine.connect() as connection:
                operations = list(connection.execute(select(m.operations)).mappings())
            self.assertEqual(len(operations), 1, "first scheduler restart must persist one operation")
            operation_id = operations[0]["id"]
            self.assertEqual(operations[0]["state"], "QUEUED")
            self.assertEqual(operations[0]["params"]["source_id"], source_id)
            self.assertNotIn("search_profile_id", operations[0]["params"])

            restarted.engine.dispose()
            second_tick = run_scheduler_process("scheduler-restarted")
            self.assertEqual(second_tick["scheduled"], [])
            self.assertIn({"source_id": source_id, "reason": "ACTIVE_OPERATION"}, second_tick["skipped"])
            with restarted.engine.connect() as connection:
                self.assertEqual(connection.execute(select(m.operations.c.id)).all(), [(operation_id,)])

            worker_once = """
import json
import os
from pathlib import Path
from sqlalchemy import update
from packages.persistence import models as m
from packages.persistence.store import now
from workers import tasks
def synthetic_collect(store, source_id, profile_id, profile_version=None, check=None, transport=None,
                      *, refresh_matches=True, parent_operation_id=None, parent_operation_attempt=None):
    assert refresh_matches is True, "Generic source polling must retain ingestion scoring"
    assert parent_operation_id == os.environ["MJOBS_TEST_OPERATION_ID"]
    assert type(parent_operation_attempt) is int and parent_operation_attempt == 1
    if check:
        check()
    with store.engine.begin() as connection:
        connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id).values(
            last_attempt=now(), health_status="HEALTHY", consecutive_failures=0,
            last_error=None, backoff_until=None))
    return {"status": "SYNTHETIC_NO_NETWORK"}
tasks.collect_source = synthetic_collect
result = tasks.execute_operation(os.environ["MJOBS_TEST_OPERATION_ID"])
Path(os.environ["MJOBS_WORKER_REPORT"]).write_text(
    json.dumps(result, sort_keys=True), encoding="utf-8")
"""
            worker_report = self.root / "worker-result.json"
            worker_environment = {
                key: os.environ[key]
                for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
                if key in os.environ
            }
            worker_environment.update({
                "MJOBS_DATABASE_URL": self.store.url,
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
                "MJOBS_OUTPUT_DIR": str(self.root),
                "MJOBS_OPERATION_MODE": "PERSONAL",
                "MJOBS_TEST_OPERATION_ID": operation_id,
                "MJOBS_WORKER_REPORT": str(worker_report),
            })
            worker = subprocess.run(
                [sys.executable, "-c", worker_once], cwd=project_root, env=worker_environment,
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(worker.returncode, 0, worker.stderr)
            self.assertTrue(worker_report.is_file(), "worker process did not complete the operation")
            worker_result = json.loads(worker_report.read_text(encoding="utf-8"))
            self.assertEqual(worker_result["status"], "COMPLETED")

            final_tick = run_scheduler_process("scheduler-after-worker-restart")
            self.assertEqual(final_tick["scheduled"], [])
            self.assertTrue(any(row["source_id"] == source_id and row["reason"] == "NOT_DUE"
                                for row in final_tick["skipped"]))
            with restarted.engine.connect() as connection:
                completed = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one()
                self.assertEqual(connection.execute(select(m.operations.c.id)).all(), [(operation_id,)])
            self.assertEqual(completed["state"], "COMPLETED")
        finally:
            restarted.engine.dispose()

    def test_compose_recovery_restarts_scheduler_service(self):
        from cli.compose_recovery import RECOVERY_RESTART_SERVICES, restart_recovery_services

        with patch("cli.compose_recovery.compose") as compose:
            restart_recovery_services("mjobs-fixture-012345abcdef", 18877)

        self.assertIn("scheduler", RECOVERY_RESTART_SERVICES)
        compose.assert_called_once_with("mjobs-fixture-012345abcdef", 18877, "restart", *RECOVERY_RESTART_SERVICES, config_files=None)


if __name__ == "__main__":
    unittest.main()
