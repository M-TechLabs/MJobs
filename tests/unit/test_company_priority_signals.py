"""Focused regression coverage for MJ-REQ-074 company source priority persistence and overrides.

Automatic multi-signal priority calculation has no approved threshold contract
or production recalculation consumer yet. These unit tests verify priority class
normalization, DORMANT persistence, manual pin/watch demotion protection, and
profile-scoped signal isolation without assuming unpinned AUTO_DISCOVERED
sources stay frozen if automatic ranking is added later.
"""
from __future__ import annotations

from copy import deepcopy

import pytest

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.sources import (
    list_company_job_sources,
    list_company_source_view,
    set_company_source_pin,
    set_company_source_watch,
    upsert_company_job_source,
)
from services.matching.company_preferences import get_company_preference, set_company_preference
from tests.integration.test_spine import PROFILE


_VALID_PRIORITIES = {"USER_PINNED", "HIGH", "NORMAL", "LOW", "DORMANT"}


def _make_store(tmp_path, name: str = "company-priority.db") -> Store:
    store = Store(f"sqlite:///{(tmp_path / name).as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {"id": "acme", "name": "Acme Corp", "domain": ""})
    return store


def test_all_documented_priority_classes_normalize_persist_and_reject_invalid_values(tmp_path):
    store = _make_store(tmp_path, "classes.db")
    try:
        expected = [
            ("pinned", "  user_pinned  ", "USER_PINNED"),
            ("high", "High", "HIGH"),
            ("normal", "normal", "NORMAL"),
            ("low", "low", "LOW"),
            ("dormant", "  dormant ", "DORMANT"),
        ]
        created_ids = {}
        for portal, raw_priority, canonical in expected:
            row = upsert_company_job_source(
                store,
                company_id="acme",
                provider="rss",
                tenant_identifier="acme",
                career_url=f"https://careers.acme.example/{portal}",
                feed_url=f"https://careers.acme.example/{portal}/jobs.xml",
                collection_strategy="RSS",
                discovered_automatically=True,
                priority=raw_priority,
            )
            assert row["priority"] == canonical
            assert row["origin"] == "AUTO_DISCOVERED"
            created_ids[row["id"]] = canonical

        assert {row["id"]: row["priority"] for row in list_company_job_sources(store, "acme")} == created_ids
        assert {row["id"]: row["priority"] for row in list_company_source_view(store, company_id="acme")} == created_ids

        for invalid in ("URGENT", "medium", "x" * 33):
            with pytest.raises(ValueError, match="COMPANY_SOURCE_PRIORITY_INVALID"):
                upsert_company_job_source(
                    store,
                    company_id="acme",
                    provider="rss",
                    tenant_identifier="acme",
                    career_url="https://careers.acme.example/invalid",
                    feed_url="https://careers.acme.example/invalid/jobs.xml",
                    collection_strategy="RSS",
                    priority=invalid,
                )

        for blank in ("", "   ", None):
            with pytest.raises(ValueError, match="COMPANY_SOURCE_PRIORITY_REQUIRED"):
                upsert_company_job_source(
                    store,
                    company_id="acme",
                    provider="rss",
                    tenant_identifier="acme",
                    career_url="https://careers.acme.example/blank",
                    feed_url="https://careers.acme.example/blank/jobs.xml",
                    collection_strategy="RSS",
                    priority=blank,
                )
    finally:
        store.engine.dispose()


def test_auto_discovered_pinned_source_resists_automatic_demotion_including_dormant(tmp_path):
    store = _make_store(tmp_path, "pin-protection.db")
    try:
        initial = upsert_company_job_source(
            store,
            company_id="acme",
            provider="greenhouse",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/eng",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/acme/jobs",
            collection_strategy="PUBLIC_API",
            discovered_automatically=True,
            priority="NORMAL",
        )
        pinned = set_company_source_pin(store, initial["id"], pinned=True)
        assert pinned["priority"] == "USER_PINNED"
        assert pinned["origin"] == "AUTO_DISCOVERED"

        for candidate_priority in ("DORMANT", "LOW", "NORMAL"):
            refreshed = upsert_company_job_source(
                store,
                company_id="acme",
                provider="greenhouse",
                tenant_identifier="acme",
                career_url="https://careers.acme.example/eng",
                public_api_url="https://boards-api.greenhouse.io/v1/boards/acme/jobs",
                collection_strategy="PUBLIC_API",
                discovered_automatically=True,
                priority=candidate_priority,
            )
            assert refreshed["priority"] == "USER_PINNED"
            assert refreshed["origin"] == "AUTO_DISCOVERED"

        # Negative control: unpinning restores automatic reprioritization eligibility.
        unpinned = set_company_source_pin(store, initial["id"], pinned=False)
        assert unpinned["priority"] == "NORMAL"

        demoted = upsert_company_job_source(
            store,
            company_id="acme",
            provider="greenhouse",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/eng",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/acme/jobs",
            collection_strategy="PUBLIC_API",
            discovered_automatically=True,
            priority="DORMANT",
        )
        assert demoted["priority"] == "DORMANT"
        assert demoted["origin"] == "AUTO_DISCOVERED"
    finally:
        store.engine.dispose()


def test_unwatching_pinned_source_retains_pin_and_collection_preserves_dormant(tmp_path):
    store = _make_store(tmp_path, "unwatch-pin-dormant.db")
    try:
        source = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/feed",
            feed_url="https://careers.acme.example/feed/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            priority="DORMANT",
        )
        set_company_source_watch(store, source["id"], watched=True)
        set_company_source_pin(store, source["id"], pinned=True)
        unwatched = set_company_source_watch(store, source["id"], watched=False)
        assert unwatched["origin"] == "AUTO_DISCOVERED"
        assert unwatched["priority"] == "USER_PINNED"

        protected = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/feed",
            feed_url="https://careers.acme.example/feed/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            priority="DORMANT",
        )
        assert protected["priority"] == "USER_PINNED"

        # Collection refresh with preserve_controls=True keeps DORMANT intact.
        set_company_source_pin(store, source["id"], pinned=False)
        dormant = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/feed",
            feed_url="https://careers.acme.example/feed/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            priority="DORMANT",
        )
        assert dormant["priority"] == "DORMANT"

        collected = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/feed",
            feed_url="https://careers.acme.example/feed/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=False,
            priority="NORMAL",
            preserve_controls=True,
        )
        assert collected["priority"] == "DORMANT"
        assert collected["origin"] == "AUTO_DISCOVERED"
    finally:
        store.engine.dispose()


def test_protected_preferences_and_profile_signals_stay_isolated_across_profiles(tmp_path):
    store = _make_store(tmp_path, "profile-isolation.db")
    try:
        store.save_profile(deepcopy(PROFILE))
        store.save_profile({**deepcopy(PROFILE), "id": "other", "email": "other@example.test"})
        fixture_version = store.profile("fixture")["version"]

        auto_source = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/auto",
            feed_url="https://careers.acme.example/auto/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            priority="NORMAL",
        )
        pinned_source = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/pinned",
            feed_url="https://careers.acme.example/pinned/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            priority="USER_PINNED",
        )
        watched_source = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/watched",
            feed_url="https://careers.acme.example/watched/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=False,
            priority="DORMANT",
        )

        with store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": "job-1",
                "company_id": "acme",
                "requisition": "job-1",
                "title": "Engineer",
                "description": "Python",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.postings, {
                "id": "posting-1",
                "job_id": "job-1",
                "source": "company-feed:" + auto_source["id"],
                "source_job_id": "posting-1",
                "source_url": auto_source["feed_url"],
                "application_url": "https://careers.acme.example/jobs/1",
                "raw": {"id": "posting-1"},
                "fetched_at": "2026-10-02T00:00:00Z",
            })
            upsert(connection, m.matches, {
                "id": "match-1",
                "job_id": "job-1",
                "profile_id": "fixture",
                "profile_version": fixture_version,
                "score": 96.0,
                "missing": [],
                "components": {},
            })
            upsert(connection, m.routes, {
                "id": "route-1",
                "job_id": "job-1",
                "company_id": "acme",
                "provider": "rss",
                "tenant": "acme",
                "requisition": "job-1",
                "url": "https://careers.acme.example/jobs/1",
            })
            upsert(connection, m.applications, {
                "id": "app-1",
                "job_id": "job-1",
                "route_id": "route-1",
                "profile_id": "fixture",
                "profile_version": fixture_version,
                "state": "PREPARED",
                "target": "MOCK",
                "fact_ids": [],
                "trace": [],
                "created_at": "2026-10-08T00:00:00Z",
            })

        set_company_preference(store, "fixture", "acme", "BLACKLISTED", "pref-fixture-1")
        set_company_preference(store, "other", "acme", "PREFERRED", "pref-other-1")

        assert get_company_preference(store, "fixture", "acme")["status"] == "BLACKLISTED"
        assert get_company_preference(store, "other", "acme")["status"] == "PREFERRED"

        fixture_rows = {row["id"]: row for row in list_company_source_view(store, "fixture", company_id="acme")}
        other_rows = {row["id"]: row for row in list_company_source_view(store, "other", company_id="acme")}

        assert fixture_rows[auto_source["id"]]["relevant_jobs"] == 1
        assert fixture_rows[auto_source["id"]]["applications"] == 1
        assert other_rows[auto_source["id"]]["relevant_jobs"] == 0
        assert other_rows[auto_source["id"]]["applications"] == 0

        assert fixture_rows[auto_source["id"]]["priority"] == "DORMANT"
        assert other_rows[auto_source["id"]]["priority"] == "HIGH"
        assert {row["id"]: row["priority"] for row in list_company_job_sources(store, "acme")}[
            auto_source["id"]] == "NORMAL"
        assert fixture_rows[pinned_source["id"]]["priority"] == "USER_PINNED"
        assert other_rows[pinned_source["id"]]["priority"] == "USER_PINNED"
        assert fixture_rows[watched_source["id"]]["priority"] == "DORMANT"
        assert other_rows[watched_source["id"]]["priority"] == "DORMANT"

        # Negative control: an unpinned AUTO_DISCOVERED source remains eligible
        # for automatic reprioritization while manual pin and watch stay protected.
        for source_row, candidate in (
            (auto_source, "HIGH"),
            (pinned_source, "LOW"),
            (watched_source, "HIGH"),
        ):
            upsert_company_job_source(
                store,
                company_id="acme",
                provider="rss",
                tenant_identifier="acme",
                career_url=source_row["career_url"],
                feed_url=source_row["feed_url"],
                collection_strategy="RSS",
                discovered_automatically=True,
                priority=candidate,
            )

        after = {row["id"]: row for row in list_company_job_sources(store, "acme")}
        assert after[auto_source["id"]]["priority"] == "HIGH"
        assert after[pinned_source["id"]]["priority"] == "USER_PINNED"
        assert after[watched_source["id"]]["priority"] == "DORMANT"
    finally:
        store.engine.dispose()


def test_profile_scoped_signals_do_not_silently_recompute_global_source_priority(tmp_path):
    store = _make_store(tmp_path, "profile-signals-boundary.db")
    try:
        store.save_profile(deepcopy(PROFILE))
        profile_version = store.profile("fixture")["version"]

        normal_source = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/normal",
            feed_url="https://careers.acme.example/normal/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            priority="NORMAL",
        )
        pinned_source = upsert_company_job_source(
            store,
            company_id="acme",
            provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/pinned",
            feed_url="https://careers.acme.example/pinned/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            priority="USER_PINNED",
        )
        with store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": "job-1",
                "company_id": "acme",
                "requisition": "job-1",
                "title": "Engineer",
                "description": "Python",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.postings, {
                "id": "posting-1",
                "job_id": "job-1",
                "source": "company-feed:" + normal_source["id"],
                "source_job_id": "posting-1",
                "source_url": normal_source["feed_url"],
                "application_url": "https://careers.acme.example/jobs/1",
                "raw": {"id": "posting-1"},
                "fetched_at": "2026-10-02T00:00:00Z",
            })
            upsert(connection, m.matches, {
                "id": "match-1",
                "job_id": "job-1",
                "profile_id": "fixture",
                "profile_version": profile_version,
                "score": 96.0,
                "missing": [],
                "components": {},
            })

        set_company_preference(store, "fixture", "acme", "BLACKLISTED", "pref-req-1")
        assert get_company_preference(store, "fixture", "acme")["status"] == "BLACKLISTED"

        rows = {row["id"]: row for row in list_company_source_view(store, "fixture", company_id="acme")}
        assert rows[normal_source["id"]]["relevant_jobs"] == 1
        assert rows[normal_source["id"]]["priority"] == "DORMANT"
        assert {row["id"]: row["priority"] for row in list_company_job_sources(store, "acme")}[
            normal_source["id"]] == "NORMAL"
        assert rows[pinned_source["id"]]["priority"] == "USER_PINNED"
    finally:
        store.engine.dispose()
