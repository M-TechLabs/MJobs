"""Durable normalization/dedupe -> matching handoff through the real worker.

The configured source is an in-memory seeded fixture adapter; no external
network, Redis, Docker or real provider is used. External submission remains
OFF.
"""
from contextlib import ExitStack
from copy import deepcopy
import contextlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text, update

from fixtures.postgres_ci_template import disposable_url
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.discovery import match_handoff as handoff_module
from services.discovery.match_handoff import (
    MATCH_HANDOFF_CONSUMED_ACTION,
    find_operation_match_handoff,
    consume_match_handoff,
    read_match_handoff,
    stage_match_handoff,
)
from services.discovery.scheduler import scheduler_tick
from services.discovery.search_profiles import save_search_profile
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
from unittest.mock import Mock, patch
from workers import tasks as tasks_module
from workers.operations import (
    OperationCancelled,
    claim,
    recover_expired,
    request_cancel,
    retry_dead_letter,
)

POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")


class _SeededHandoffAdapter(RemoteOK):
    """Return deterministic seeded postings without any provider I/O."""

    search_calls = 0

    def __init__(self, _source, *, transport=None, check=None):
        if transport is not None:
            raise AssertionError("Seeded handoff fixture never accepts a transport")
        super().__init__(transport=None, check=check)

    def capabilities(self):
        return SourceCapabilities(
            CollectionStrategy.API,
            frozenset({SourceCapability.DISCOVERY}),
        )

    def search(self):
        type(self).search_calls += 1
        company = SourceCompany(
            identity_parts=("seeded-handoff-company", "synthetic-employer"),
            name="Synthetic Employer",
            domain="https://synthetic.example.invalid",
        )
        system_engineer = {
            "id": 15601,
            "position": "Synthetic Systems Engineer",
            "company": "Synthetic Employer",
            "location": "Remote",
            "description": "Maintain synthetic fixture systems and Python services.",
            "url": "https://synthetic.example.invalid/jobs/15601",
        }
        data_engineer = {
            "id": 15602,
            "position": "Synthetic Data Engineer",
            "company": "Synthetic Employer",
            "location": "Remote",
            "description": "Build synthetic data pipelines with Python and SQL.",
            "url": "https://synthetic.example.invalid/jobs/15602",
        }
        sales = {
            "id": 15603,
            "position": "Synthetic Sales Representative",
            "company": "Synthetic Employer",
            "location": "Remote",
            "description": "Sell synthetic products to synthetic customers.",
            "url": "https://synthetic.example.invalid/jobs/15603",
        }
        return SearchBatch(
            endpoint="https://fixture.invalid/jobs",
            items=(
                SourceItem(system_engineer, company),
                # One exact repeated raw posting deduplicates within the batch.
                SourceItem(dict(system_engineer), company),
                SourceItem(data_engineer, company),
                SourceItem(sales, company),
            ),
            complete_inventory=True,
        )


def _seed_workspace(url, registry):
    store = Store(url)
    if url.startswith("sqlite:"):
        store.migrate()
    else:
        # Opt-in PostgreSQL fixtures use an isolated applied schema in tests;
        # production and deployment still use versioned Alembic migrations.
        from packages.persistence import (  # noqa: F401
            ats_compatibility, job_decision_briefs,
            profile_section_recommendations, resume_impact, resume_outcomes,
            resume_workspace,
        )
        m.metadata.create_all(store.engine)
    store.bind_workspace_mode("FIXTURE")
    profile = deepcopy(PROFILE)
    profile.setdefault("preferences", {})["automation_switches"] = {
        "discovery_enabled": True,
        "company_discovery_enabled": True,
        "ai_processing_enabled": False,
        "document_generation_enabled": False,
        "application_prep_enabled": False,
        "auto_submit_enabled": False,
    }
    store.save_profile(profile)
    source_id = configure_source(
        store, "seeded-handoff", provider="fixture_handoff",
        registry=registry, poll_interval=300, jitter_seconds=0,
    )
    save_search_profile(store, {
        "id": "handoff-search",
        "profile_id": "fixture",
        "name": "Seeded handoff search",
        "enabled": True,
        "include_titles": ["Engineer"],
        "source_ids": [source_id],
        "scheduler": {"enabled": True, "interval_seconds": 300},
    })
    version = store.profile("fixture")["version"]
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": "preexisting-company",
            "name": "Preexisting Example",
            "domain": "preexisting.example",
        })
        upsert(connection, m.jobs, {
            "id": "preexisting-job",
            "company_id": "preexisting-company",
            "requisition": "PREEXISTING",
            "title": "Preexisting Sales Representative",
            "description": "Seeded unrelated canonical job.",
            "skills": [],
            "location": "Remote",
            "remote_type": "REMOTE",
            "attributes": {},
        })
        upsert(connection, m.matches, {
            "id": identity("preexisting-job", "fixture", version),
            "job_id": "preexisting-job",
            "profile_id": "fixture",
            "profile_version": version,
            "score": 73.0,
            "missing": ["preserve this history"],
            "components": {"origin": "prior-match"},
        })
    return store, source_id


def test_scheduled_handoff_survives_pause_and_reopen_without_recollection(
        tmp_path, monkeypatch):
    _SeededHandoffAdapter.search_calls = 0
    url = f"sqlite:///{(tmp_path / 'handoff.sqlite').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_MOCK_ORIGIN", "http://127.0.0.1:1")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path / "outputs"))
    registry = SourceAdapterRegistry((
        ("fixture_handoff", _SeededHandoffAdapter),
    ))
    with ExitStack() as guards:
        for target in (
            "socket.getaddrinfo",
            "socket.create_connection",
            "socket.socket.connect",
            "subprocess.Popen",
            "subprocess.run",
        ):
            guards.enter_context(patch(
                target,
                side_effect=AssertionError(f"forbidden external I/O: {target}"),
            ))
        store, source_id = _seed_workspace(url, registry)
        tick = scheduler_tick(store, Mock())
        scheduled = [
            row for row in tick["saved_searches"]["scheduled"]
            if row["search_profile_id"] == "handoff-search"
        ]
        assert len(scheduled) == 1, tick
        assert scheduled[0]["source_id"] == source_id
        operation_id = scheduled[0]["operation_id"]
        with store.engine.connect() as connection:
            queued = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

        original_consume = tasks_module.consume_match_handoff
        paused_once = {"done": False}

        def pause_during_matching(store_arg, handoff_id, **kwargs):
            if not paused_once["done"]:
                paused_once["done"] = True
                with store_arg.engine.begin() as connection:
                    connection.execute(update(m.search_profiles).where(
                        m.search_profiles.c.id == "handoff-search",
                    ).values(enabled=False))
            return original_consume(store_arg, handoff_id, **kwargs)

        with patch.object(
                tasks_module, "consume_match_handoff",
                side_effect=pause_during_matching):
            first = tasks_module.execute_operation(
                operation_id, source_registry=registry,
            )
        assert first["status"] == "PAUSED", first
        assert first["error_category"] == "SAVED_SEARCH_PAUSED", first
        assert _SeededHandoffAdapter.search_calls == 1

        with store.engine.connect() as connection:
            paused = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
            jobs = {
                row["title"]: row["id"]
                for row in connection.execute(select(
                    m.jobs.c.id, m.jobs.c.title,
                )).mappings()
            }
            new_matches = list(connection.execute(select(m.matches.c.job_id).where(
                m.matches.c.job_id != "preexisting-job",
            )).scalars())
            preexisting = dict(connection.execute(select(m.matches).where(
                m.matches.c.job_id == "preexisting-job",
            )).mappings().one())
        assert paused["state"] == "QUEUED"
        assert paused["error"] == "SAVED_SEARCH_PAUSED"
        assert paused["attempt_count"] == 1
        assert paused["completed_at"] is None
        expected_job_ids = sorted((
            jobs["Synthetic Systems Engineer"],
            jobs["Synthetic Data Engineer"],
        ))
        sales_job_id = jobs["Synthetic Sales Representative"]
        assert sales_job_id not in expected_job_ids
        handoff = find_operation_match_handoff(store, operation_id)
        assert handoff is not None
        assert handoff["state"] == "PENDING"
        assert handoff["job_ids"] == expected_job_ids
        assert handoff["collection_summary"]["jobs_seen"] == 4
        assert handoff["collection_summary"]["duplicates"] == 1
        assert handoff["collection_summary"]["posting_activity"] == {
            "new": 3, "unchanged": 1, "updated": 0,
        }
        assert handoff["collection_summary"]["baseline_match_counts"] == {
            "fixture": 1,
        }
        assert new_matches == []
        assert preexisting["score"] == 73.0
        assert preexisting["components"] == {"origin": "prior-match"}
        store.engine.dispose()

        reopened = Store(url)
        try:
            pending = find_operation_match_handoff(reopened, operation_id)
            assert pending is not None
            assert pending["state"] == "PENDING"
            assert pending["job_ids"] == expected_job_ids
            with reopened.engine.begin() as connection:
                connection.execute(update(m.search_profiles).where(
                    m.search_profiles.c.id == "handoff-search",
                ).values(
                    enabled=True,
                    criteria={
                        "include_titles": ["Sales"],
                        "remote": "ANY",
                    },
                ))

            second = tasks_module.execute_operation(
                operation_id, source_registry=registry,
            )
            assert second["status"] == "COMPLETED", second
            assert _SeededHandoffAdapter.search_calls == 1

            consumed = read_match_handoff(reopened, handoff["handoff_id"])
            assert consumed["state"] == "CONSUMED"
            assert isinstance(consumed["consumed_at"], str)
            assert consumed["job_ids"] == expected_job_ids
            assert consumed["scoring_criteria"]["include_titles"] == [
                "Engineer",
            ]
            replay = consume_match_handoff(reopened, handoff["handoff_id"])
            assert replay["state"] == "CONSUMED"
            assert replay["replayed"] is True
            assert replay["matched_job_ids"] == expected_job_ids
            assert replay["external_submission_enabled"] is False

            with reopened.engine.connect() as connection:
                completed = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id,
                )).mappings().one())
                matches = {
                    row["job_id"]: dict(row)
                    for row in connection.execute(select(m.matches)).mappings()
                }
                consumed_events = list(connection.execute(
                    select(m.audit.c.id).where(
                        m.audit.c.action == MATCH_HANDOFF_CONSUMED_ACTION,
                        m.audit.c.entity_id == operation_id,
                    )
                ).scalars())
                history = [
                    dict(row) for row in connection.execute(
                        select(m.audit.c.action, m.audit.c.payload).where(
                            m.audit.c.action == "SEARCH_RUN_COMPLETED",
                            m.audit.c.entity_id == "fixture",
                        )
                    ).mappings()
                ]
            assert completed["state"] == "COMPLETED"
            assert completed["attempt_count"] == 2
            assert completed["error"] is None
            assert completed["params"] == queued["params"]
            assert expected_job_ids[0] in matches
            assert expected_job_ids[1] in matches
            for job_id in expected_job_ids:
                score = matches[job_id]["score"]
                assert isinstance(score, (int, float))
                assert 0 <= score <= 100
            assert sales_job_id not in matches
            assert matches["preexisting-job"]["score"] == 73.0
            assert matches["preexisting-job"]["missing"] == [
                "preserve this history",
            ]
            assert matches["preexisting-job"]["components"] == {
                "origin": "prior-match",
            }
            assert consumed_events == [
                identity(
                    "pipeline-match-handoff-consumed-v1",
                    handoff["handoff_id"],
                ),
            ]
            assert len(history) == 1
            payload = history[0]["payload"]
            assert payload["results"] == 4
            assert payload["duplicates"] == 1
            assert payload["new_jobs"] == 2
            assert payload["filters"] == handoff["scoring_criteria"]
            assert payload["status"] == "COMPLETED"
        finally:
            reopened.engine.dispose()


def test_handoff_events_remain_scoped_to_normalization_dedupe_and_matching(
        tmp_path, monkeypatch):
    _SeededHandoffAdapter.search_calls = 0
    url = f"sqlite:///{(tmp_path / 'handoff-scope.sqlite').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_MOCK_ORIGIN", "http://127.0.0.1:1")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path / "outputs"))
    registry = SourceAdapterRegistry((
        ("fixture_handoff", _SeededHandoffAdapter),
    ))
    store, _source_id = _seed_workspace(url, registry)
    try:
        tick = scheduler_tick(store, Mock())
        operation_id = next(
            row["operation_id"] for row in tick["saved_searches"]["scheduled"]
            if row["search_profile_id"] == "handoff-search"
        )
        with patch.object(
                tasks_module, "consume_match_handoff",
                side_effect=RuntimeError("synthetic interruption")):
            interrupted = tasks_module.execute_operation(
                operation_id, source_registry=registry,
            )
        assert interrupted["status"] == "DEAD_LETTERED"
        assert interrupted["error_category"] == "RuntimeError"
        handoff = find_operation_match_handoff(store, operation_id)
        assert handoff is not None
        assert handoff["state"] == "PENDING"
        # Only the staged normalization/dedupe handoff exists in audit events;
        # matching never ran and no submission route is enabled.
        with store.engine.connect() as connection:
            actions = list(connection.execute(select(m.audit.c.action).where(
                m.audit.c.entity_id == operation_id,
                m.audit.c.action.in_((
                    handoff_module.MATCH_HANDOFF_STAGED_ACTION,
                    MATCH_HANDOFF_CONSUMED_ACTION,
                )),
            )).scalars())
            settings = connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == "SETTING_CHANGED",
            )).all()
        assert actions == [handoff_module.MATCH_HANDOFF_STAGED_ACTION]
        assert settings == []

        assert retry_dead_letter(store, operation_id) == {
            "operation_id": operation_id, "state": "QUEUED",
        }
        recovered = tasks_module.execute_operation(
            operation_id, source_registry=registry,
        )
        assert recovered["status"] == "COMPLETED", recovered
        assert _SeededHandoffAdapter.search_calls == 1
        assert read_match_handoff(store, handoff["handoff_id"])["state"] == (
            "CONSUMED"
        )
        assert handoff["job_ids"]
        assert set(handoff["job_ids"]) <= set(_matched_job_ids(store))
        with store.engine.connect() as connection:
            completed = connection.execute(select(m.operations.c.state).where(
                m.operations.c.id == operation_id,
            )).scalar_one()
        assert completed == "COMPLETED"
    finally:
        store.engine.dispose()


def _matched_job_ids(store):
    with store.engine.connect() as connection:
        return list(connection.execute(select(m.matches.c.job_id).where(
            m.matches.c.job_id != "preexisting-job",
        )).scalars())


def _match_rows(store):
    with store.engine.connect() as connection:
        return [dict(row) for row in connection.execute(select(m.matches)).mappings()]


def _consumed_events(store, operation_id):
    with store.engine.connect() as connection:
        return list(connection.execute(
            select(m.audit.c.id).where(
                m.audit.c.action == MATCH_HANDOFF_CONSUMED_ACTION,
                m.audit.c.entity_id == operation_id,
            )
        ).scalars())


def _paused_handoff_workspace(tmp_path, monkeypatch, *, tag):
    _SeededHandoffAdapter.search_calls = 0
    url = f"sqlite:///{(tmp_path / f'{tag}.sqlite').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_MOCK_ORIGIN", "http://127.0.0.1:1")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path / "outputs"))
    registry = SourceAdapterRegistry((
        ("fixture_handoff", _SeededHandoffAdapter),
    ))
    store, _source_id = _seed_workspace(url, registry)
    tick = scheduler_tick(store, Mock())
    operation_id = next(
        row["operation_id"] for row in tick["saved_searches"]["scheduled"]
        if row["search_profile_id"] == "handoff-search"
    )
    with store.engine.connect() as connection:
        queued = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id,
        )).mappings().one())
    original_consume = tasks_module.consume_match_handoff
    paused_once = {"done": False}

    def pause_during_matching(store_arg, handoff_id, **kwargs):
        if not paused_once["done"]:
            paused_once["done"] = True
            with store_arg.engine.begin() as connection:
                connection.execute(update(m.search_profiles).where(
                    m.search_profiles.c.id == "handoff-search",
                ).values(enabled=False))
        return original_consume(store_arg, handoff_id, **kwargs)

    with patch.object(
            tasks_module, "consume_match_handoff",
            side_effect=pause_during_matching):
        first = tasks_module.execute_operation(
            operation_id, source_registry=registry,
        )
    assert first["status"] == "PAUSED", first
    assert _SeededHandoffAdapter.search_calls == 1
    handoff = find_operation_match_handoff(store, operation_id)
    assert handoff is not None
    assert handoff["state"] == "PENDING"
    assert len(handoff["job_ids"]) == 2
    return {
        "store": store,
        "url": url,
        "registry": registry,
        "operation_id": operation_id,
        "queued": queued,
        "handoff": handoff,
        "expected_job_ids": handoff["job_ids"],
    }


def _edit_profile_after_handoff_pause(store, staged_version):
    changed_profile = deepcopy(PROFILE)
    changed_profile["name"] = "Edited Before Handoff Retry"
    changed_profile.setdefault("preferences", {})["automation_switches"] = {
        "discovery_enabled": True,
        "company_discovery_enabled": True,
        "ai_processing_enabled": False,
        "document_generation_enabled": False,
        "application_prep_enabled": False,
        "auto_submit_enabled": False,
    }
    store.save_profile(changed_profile)
    edited_version = store.profile("fixture")["version"]
    assert edited_version != staged_version
    with store.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(
            enabled=True,
            criteria={"include_titles": ["Sales"], "remote": "ANY"},
        ))
    return edited_version


def test_cancelled_matching_commit_retry_after_profile_edit_has_no_duplicate_match(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(tmp_path, monkeypatch, tag="cancel-ack")
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    edited_version = _edit_profile_after_handoff_pause(reopened, staged_version)
    original_recalculate = tasks_module.recalculate

    def recalculate_then_cancel(store_arg, profile_id, *args, **kwargs):
        result = original_recalculate(store_arg, profile_id, *args, **kwargs)
        request_cancel(store_arg, case["operation_id"])
        return result

    with patch.object(
            tasks_module, "recalculate", side_effect=recalculate_then_cancel):
        cancelled = tasks_module.execute_operation(
            case["operation_id"], source_registry=case["registry"],
        )
    assert cancelled["status"] == "CANCELLED", cancelled
    assert _SeededHandoffAdapter.search_calls == 1
    with reopened.engine.connect() as connection:
        operation = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == case["operation_id"],
        )).mappings().one())
    assert operation["state"] == "CANCELLED"
    assert operation["error"] == "CANCEL_REQUESTED"
    assert operation["cancel_requested"] is True
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    assert _consumed_events(reopened, case["operation_id"]) == []
    rows = _match_rows(reopened)
    assert len(rows) == len({row["id"] for row in rows})
    assert len(rows) == len({
        (row["job_id"], row["profile_version"]) for row in rows
    })
    candidate_rows = [
        row for row in rows if row["job_id"] in set(expected_job_ids)
    ]
    assert len(candidate_rows) == len(expected_job_ids)
    assert {row["job_id"] for row in candidate_rows} == set(expected_job_ids)
    assert any(row["job_id"] == "preexisting-job" for row in rows)
    for row in rows:
        assert row["id"] == identity(
            row["job_id"], "fixture", row["profile_version"],
        )
    for row in candidate_rows:
        assert row["profile_version"] == staged_version
        assert row["profile_version"] != edited_version
    assert all(
        row["profile_version"] != edited_version
        for row in rows if row["job_id"] in set(expected_job_ids)
    )
    reopened.engine.dispose()

    retried = Store(case["url"])
    try:
        result = consume_match_handoff(retried, handoff["handoff_id"])
        assert result["state"] == "CONSUMED", result
        assert result["replayed"] is False
        assert result["profile_version"] == staged_version
        assert result["matched_job_ids"] == expected_job_ids
        retried_rows = _match_rows(retried)
        assert sorted([row["id"] for row in retried_rows]) == sorted(
            [row["id"] for row in rows],
        )
        retried_candidates = [
            row for row in retried_rows if row["job_id"] in set(expected_job_ids)
        ]
        for row in retried_candidates:
            assert row["profile_version"] == staged_version
            assert row["profile_version"] != edited_version
        assert len(_consumed_events(retried, case["operation_id"])) == 1
    finally:
        retried.engine.dispose()

    final = Store(case["url"])
    try:
        with patch.object(
                handoff_module, "_append_once",
                side_effect=AssertionError("replay wrote a second event")):
            replay = consume_match_handoff(final, handoff["handoff_id"])
        assert replay["replayed"] is True
        assert replay["matched_job_ids"] == expected_job_ids
        assert sorted([row["id"] for row in _match_rows(final)]) == sorted(
            [row["id"] for row in rows],
        )
        assert len(_consumed_events(final, case["operation_id"])) == 1
    finally:
        final.engine.dispose()


def test_worker_retry_after_cancelled_consumption_and_profile_edit_completes_once(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="cancel-before-commit",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    edited_version = _edit_profile_after_handoff_pause(reopened, staged_version)

    def cancelled_check():
        raise OperationCancelled("Operation no longer authorized to continue")

    with pytest.raises(OperationCancelled):
        consume_match_handoff(
            reopened, handoff["handoff_id"], check=cancelled_check,
        )
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    assert {row["job_id"] for row in _match_rows(reopened)} == {
        "preexisting-job",
    }
    reopened.engine.dispose()

    completed = tasks_module.execute_operation(
        case["operation_id"], source_registry=case["registry"],
    )
    assert completed["status"] == "COMPLETED", completed
    assert _SeededHandoffAdapter.search_calls == 1
    final = Store(case["url"])
    try:
        consumed = read_match_handoff(final, handoff["handoff_id"])
        assert consumed["state"] == "CONSUMED"
        assert consumed["profile_version"] == staged_version
        rows = _match_rows(final)
        assert len(rows) == len({row["id"] for row in rows})
        assert len(rows) == len({
            (row["job_id"], row["profile_version"]) for row in rows
        })
        candidate_rows = [
            row for row in rows if row["job_id"] in set(expected_job_ids)
        ]
        assert len(candidate_rows) == len(expected_job_ids)
        assert {row["job_id"] for row in candidate_rows} == set(expected_job_ids)
        assert any(row["job_id"] == "preexisting-job" for row in rows)
        for row in rows:
            assert row["id"] == identity(
                row["job_id"], "fixture", row["profile_version"],
            )
        for row in candidate_rows:
            assert row["profile_version"] == staged_version
            assert row["profile_version"] != edited_version
        assert len(_consumed_events(final, case["operation_id"])) == 1
        with final.engine.connect() as connection:
            history = [
                dict(row) for row in connection.execute(
                    select(m.audit.c.action, m.audit.c.payload).where(
                        m.audit.c.action == "SEARCH_RUN_COMPLETED",
                        m.audit.c.entity_id == "fixture",
                    )
                ).mappings()
            ]
        assert len(history) == 1
        payload = history[0]["payload"]
        assert payload["results"] == 4
        assert payload["duplicates"] == 1
        assert payload["new_jobs"] == 2
        assert payload["filters"] == handoff["scoring_criteria"]
        assert payload["status"] == "COMPLETED"
    finally:
        final.engine.dispose()


def test_expired_attempt_cutoff_loses_to_restarted_matching_attempt(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="expired-cutoff",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    assert claimed["attempt_count"] == 2
    expired_attempt = claimed["attempt_count"]
    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))

    with pytest.raises(ValueError) as cutoff:
        consume_match_handoff(reopened, handoff["handoff_id"])
    assert str(cutoff.value) == "MATCH_HANDOFF_CUTOFF"
    with pytest.raises(ValueError) as stale_cutoff:
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=expired_attempt,
        )
    assert str(stale_cutoff.value) == "MATCH_HANDOFF_CUTOFF"
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    assert _consumed_events(reopened, case["operation_id"]) == []
    assert {row["job_id"] for row in _match_rows(reopened)} == {
        "preexisting-job",
    }
    assert recover_expired(reopened) == 1
    with reopened.engine.connect() as connection:
        recovered = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == case["operation_id"],
        )).mappings().one())
    assert recovered["state"] == "QUEUED"
    assert recovered["error"] == "LEASE_EXPIRED"
    assert recovered["attempt_count"] == expired_attempt
    reopened.engine.dispose()

    completed = tasks_module.execute_operation(
        case["operation_id"], source_registry=case["registry"],
    )
    assert completed["status"] == "COMPLETED", completed
    assert _SeededHandoffAdapter.search_calls == 1
    final = Store(case["url"])
    try:
        consumed = read_match_handoff(final, handoff["handoff_id"])
        assert consumed["state"] == "CONSUMED"
        assert consumed["profile_version"] == staged_version
        with final.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == case["operation_id"],
            )).mappings().one())
        assert operation["state"] == "COMPLETED"
        assert operation["attempt_count"] == expired_attempt + 1
        rows = _match_rows(final)
        assert len(rows) == len({row["id"] for row in rows})
        candidate_rows = [
            row for row in rows if row["job_id"] in set(expected_job_ids)
        ]
        assert len(candidate_rows) == len(expected_job_ids)
        for row in candidate_rows:
            assert row["profile_version"] == staged_version
            assert row["id"] == identity(
                row["job_id"], "fixture", staged_version,
            )
        assert len(_consumed_events(final, case["operation_id"])) == 1

        def cancelled():
            raise OperationCancelled(
                "Operation no longer authorized to continue",
            )

        with pytest.raises(OperationCancelled):
            consume_match_handoff(
                final, handoff["handoff_id"], check=cancelled,
            )
        with pytest.raises(ValueError) as stale_replay:
            consume_match_handoff(
                final, handoff["handoff_id"],
                operation_attempt=expired_attempt,
            )
        assert str(stale_replay.value) == "MATCH_HANDOFF_CUTOFF"
        assert sorted([row["id"] for row in _match_rows(final)]) == sorted(
            [row["id"] for row in rows],
        )
        assert len(_consumed_events(final, case["operation_id"])) == 1
    finally:
        final.engine.dispose()


def test_cancelled_running_attempt_cutoff_before_restarted_handoff_retry(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="cancelled-cutoff",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    request_cancel(reopened, case["operation_id"])
    with reopened.engine.connect() as connection:
        cancelling = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == case["operation_id"],
        )).mappings().one())
    assert cancelling["state"] == "RUNNING"
    assert cancelling["cancel_requested"] is True

    with pytest.raises(ValueError) as cutoff:
        consume_match_handoff(reopened, handoff["handoff_id"])
    assert str(cutoff.value) == "MATCH_HANDOFF_CUTOFF"
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    assert _consumed_events(reopened, case["operation_id"]) == []
    assert {row["job_id"] for row in _match_rows(reopened)} == {
        "preexisting-job",
    }

    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    with reopened.engine.connect() as connection:
        cancelled = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == case["operation_id"],
        )).mappings().one())
    assert cancelled["state"] == "CANCELLED"
    assert cancelled["error"] == "CANCEL_REQUESTED"
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )

    retried = consume_match_handoff(reopened, handoff["handoff_id"])
    assert retried["state"] == "CONSUMED"
    assert retried["replayed"] is False
    assert retried["profile_version"] == staged_version
    rows = _match_rows(reopened)
    candidate_rows = [
        row for row in rows if row["job_id"] in set(expected_job_ids)
    ]
    assert len(candidate_rows) == len(expected_job_ids)
    for row in candidate_rows:
        assert row["profile_version"] == staged_version
        assert row["id"] == identity(
            row["job_id"], "fixture", staged_version,
        )
    assert len(_consumed_events(reopened, case["operation_id"])) == 1

    def cancelled_check():
        raise OperationCancelled(
            "Operation no longer authorized to continue",
        )

    with pytest.raises(OperationCancelled):
        consume_match_handoff(
            reopened, handoff["handoff_id"], check=cancelled_check,
        )
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_replacement_lease_cuts_off_old_attempt_with_atomic_replacement_ack(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="replacement-lease",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    old_attempt = claim(reopened, case["operation_id"])
    assert old_attempt is not None and old_attempt["state"] == "RUNNING"
    assert old_attempt["attempt_count"] == 2
    original_recalculate = tasks_module.recalculate
    replacement_attempt = {}

    def old_recalculate_after_replacement(store_arg, profile_id, *args, **kwargs):
        result = original_recalculate(store_arg, profile_id, *args, **kwargs)
        with store_arg.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == case["operation_id"],
            ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
        assert recover_expired(store_arg) == 1
        replacement = claim(store_arg, case["operation_id"])
        assert replacement is not None and replacement["state"] == "RUNNING"
        assert replacement["attempt_count"] == 3
        replacement_attempt["attempt_count"] = replacement["attempt_count"]
        return result

    with pytest.raises(ValueError) as cutoff:
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            recalculate_fn=old_recalculate_after_replacement,
        )
    assert str(cutoff.value) == "MATCH_HANDOFF_CUTOFF"
    assert replacement_attempt == {"attempt_count": 3}
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    assert _consumed_events(reopened, case["operation_id"]) == []
    rows = _match_rows(reopened)
    candidate_rows = [
        row for row in rows if row["job_id"] in set(expected_job_ids)
    ]
    assert len(candidate_rows) == len(expected_job_ids)
    for row in candidate_rows:
        assert row["profile_version"] == staged_version
        assert row["id"] == identity(
            row["job_id"], "fixture", staged_version,
        )
    assert len(rows) == len({row["id"] for row in rows})

    with patch.object(
            handoff_module, "_append_once",
            side_effect=RuntimeError("synthetic replacement ack failure")), \
            pytest.raises(RuntimeError):
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=replacement_attempt["attempt_count"],
        )
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    assert _consumed_events(reopened, case["operation_id"]) == []
    assert sorted([row["id"] for row in _match_rows(reopened)]) == sorted(
        [row["id"] for row in rows],
    )

    replacement_ack = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement_attempt["attempt_count"],
    )
    assert replacement_ack["state"] == "CONSUMED"
    assert replacement_ack["replayed"] is False
    assert replacement_ack["profile_version"] == staged_version
    assert replacement_ack["matched_job_ids"] == expected_job_ids
    assert sorted([row["id"] for row in _match_rows(reopened)]) == sorted(
        [row["id"] for row in rows],
    )
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    with patch.object(
            handoff_module, "_append_once",
            side_effect=AssertionError("replay wrote a second event")):
        replay = consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=replacement_attempt["attempt_count"],
        )
    assert replay["replayed"] is True
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_restarted_attempt_replays_completed_result_after_rolled_back_ack(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="replay-completed",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    old_attempt = claim(reopened, case["operation_id"])
    assert old_attempt is not None and old_attempt["state"] == "RUNNING"
    assert old_attempt["attempt_count"] == 2
    entered = threading.Event()
    resume = threading.Event()
    original_recalculate = tasks_module.recalculate

    def fenced_recalculate(store_arg, profile_id, *args, **kwargs):
        result = original_recalculate(store_arg, profile_id, *args, **kwargs)
        entered.set()
        if not resume.wait(10):
            raise TimeoutError("test did not release old matching attempt")
        return result

    old_result = {}

    def run_old_attempt():
        try:
            old_result["value"] = consume_match_handoff(
                reopened, handoff["handoff_id"],
                operation_attempt=old_attempt["attempt_count"],
                recalculate_fn=fenced_recalculate,
            )
        except ValueError as failure:
            old_result["error"] = failure

    worker = threading.Thread(target=run_old_attempt, daemon=True)
    worker.start()
    assert entered.wait(10), "old matching attempt did not complete scoring"
    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    replacement = claim(reopened, case["operation_id"])
    assert replacement is not None and replacement["state"] == "RUNNING"
    assert replacement["attempt_count"] == 3
    resume.set()
    worker.join(10)
    assert not worker.is_alive(), "old matching attempt did not finish"
    assert isinstance(old_result.get("error"), ValueError), old_result
    assert str(old_result["error"]) == "MATCH_HANDOFF_CUTOFF"
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    assert _consumed_events(reopened, case["operation_id"]) == []
    rows = _match_rows(reopened)
    candidate_rows = [
        row for row in rows if row["job_id"] in set(expected_job_ids)
    ]
    assert len(candidate_rows) == len(expected_job_ids)
    for row in candidate_rows:
        assert row["profile_version"] == staged_version
        assert row["id"] == identity(
            row["job_id"], "fixture", staged_version,
        )
    with reopened.engine.connect() as connection:
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars())) == 1
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == "MATCHES_RECALCULATED",
            m.audit.c.entity_id == "fixture",
        )).scalars())) == 1

    def completed_result_must_not_recompute(*_args, **_kwargs):
        raise AssertionError("completed matching result was recomputed")

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement["attempt_count"],
        recalculate_fn=completed_result_must_not_recompute,
    )
    assert result["state"] == "CONSUMED"
    assert result["replayed"] is False
    assert result["profile_version"] == staged_version
    assert result["matched_job_ids"] == expected_job_ids
    after_rows = _match_rows(reopened)
    assert sorted([row["id"] for row in after_rows]) == sorted(
        [row["id"] for row in rows],
    )
    for row in after_rows:
        if row["job_id"] in set(expected_job_ids):
            assert row["profile_version"] == staged_version
    with reopened.engine.connect() as connection:
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars())) == 1
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == "MATCHES_RECALCULATED",
            m.audit.c.entity_id == "fixture",
        )).scalars())) == 1
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    with patch.object(
            handoff_module, "_append_once",
            side_effect=AssertionError("replay wrote a second event")):
        replay = consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=replacement["attempt_count"],
        )
    assert replay["replayed"] is True
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_interrupted_result_before_marker_resumes_without_rescoring(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="interrupted-before-marker",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    old_attempt = claim(reopened, case["operation_id"])
    assert old_attempt is not None and old_attempt["state"] == "RUNNING"
    assert old_attempt["attempt_count"] == 2
    original_append = handoff_module._append_once

    def stop_before_completed_marker(
            connection, event_id, entity_id, action, payload, timestamp=None):
        if action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION:
            raise RuntimeError("synthetic process stop before completed marker")
        return original_append(
            connection, event_id, entity_id, action, payload, timestamp,
        )

    with patch.object(
            handoff_module, "_append_once",
            side_effect=stop_before_completed_marker), \
            pytest.raises(RuntimeError):
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=old_attempt["attempt_count"],
        )
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    assert _consumed_events(reopened, case["operation_id"]) == []
    rows = _match_rows(reopened)
    candidate_rows = [
        row for row in rows if row["job_id"] in set(expected_job_ids)
    ]
    assert len(candidate_rows) == len(expected_job_ids)
    for row in candidate_rows:
        assert row["profile_version"] == staged_version
        assert row["id"] == identity(
            row["job_id"], "fixture", staged_version,
        )
    with reopened.engine.connect() as connection:
        assert list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars()) == []
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == "MATCHES_RECALCULATED",
            m.audit.c.entity_id == "fixture",
        )).scalars())) == 1
    reopened.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    replacement = claim(reopened, case["operation_id"])
    assert replacement is not None and replacement["state"] == "RUNNING"
    assert replacement["attempt_count"] == 3

    def committed_result_must_not_rescore(*_args, **_kwargs):
        raise AssertionError(
            "committed matching result was rescored after interruption",
        )

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement["attempt_count"],
        recalculate_fn=committed_result_must_not_rescore,
    )
    assert result["state"] == "CONSUMED"
    assert result["replayed"] is False
    assert result["profile_version"] == staged_version
    assert result["matched_job_ids"] == expected_job_ids
    assert sorted([row["id"] for row in _match_rows(reopened)]) == sorted(
        [row["id"] for row in rows],
    )
    with reopened.engine.connect() as connection:
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars())) == 1
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == "MATCHES_RECALCULATED",
            m.audit.c.entity_id == "fixture",
        )).scalars())) == 1
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    with patch.object(
            handoff_module, "_append_once",
            side_effect=AssertionError("replay wrote a second event")):
        replay = consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=replacement["attempt_count"],
        )
    assert replay["replayed"] is True
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def _seed_unrelated_sentinel_matches(store, staged_version, job_ids):
    with store.engine.begin() as connection:
        for job_id in job_ids:
            upsert(connection, m.matches, {
                "id": identity(job_id, "fixture", staged_version),
                "job_id": job_id,
                "profile_id": "fixture",
                "profile_version": staged_version,
                "score": 1.0,
                "missing": ["sentinel-unrelated"],
                "components": {"origin": "unrelated-handoff"},
            })


def test_other_handoff_scoring_audit_does_not_reuse_stale_matching_data(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="other-handoff-provenance",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    assert claimed["attempt_count"] == 2
    _seed_unrelated_sentinel_matches(reopened, staged_version, expected_job_ids)
    with reopened.engine.begin() as connection:
        other = stage_match_handoff(
            connection,
            operation_id="unrelated-handoff-operation",
            profile_id="fixture",
            profile_version=staged_version,
            source_id="unrelated-source",
            search_profile_id="unrelated-search",
            scoring_criteria={"include_titles": ["Unrelated"], "remote": "ANY"},
            job_ids=[],
            collection_summary=deepcopy(handoff["collection_summary"]),
        )
    other_result = consume_match_handoff(reopened, other["handoff_id"])
    assert other_result["state"] == "CONSUMED"
    calls = []

    def tracking_recalculate(store_arg, profile_id, *args, **kwargs):
        calls.append(profile_id)
        return tasks_module.recalculate(store_arg, profile_id, *args, **kwargs)

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=claimed["attempt_count"],
        recalculate_fn=tracking_recalculate,
    )
    assert result["state"] == "CONSUMED"
    assert result["replayed"] is False
    assert calls == ["fixture"]
    assert result["matched_job_ids"] == expected_job_ids
    rows = [
        row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    ]
    assert len(rows) == len(expected_job_ids)
    for row in rows:
        assert row["profile_version"] == staged_version
        assert row["components"] != {"origin": "unrelated-handoff"}
        assert row["missing"] != ["sentinel-unrelated"]
        assert row["id"] == identity(
            row["job_id"], "fixture", staged_version,
        )
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_stale_scoring_audit_without_attempt_lineage_does_not_reuse_matches(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="stale-audit-provenance",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    _seed_unrelated_sentinel_matches(reopened, staged_version, expected_job_ids)
    with reopened.engine.begin() as connection:
        connection.execute(m.audit.insert().values(
            id=identity("stale-scoring-audit", case["operation_id"]),
            entity_id="fixture",
            action="MATCHES_RECALCULATED",
            payload={"profile_version": staged_version},
            timestamp="2000-01-01T00:00:00+00:00",
        ))
    calls = []

    def tracking_recalculate(store_arg, profile_id, *args, **kwargs):
        calls.append(profile_id)
        return tasks_module.recalculate(store_arg, profile_id, *args, **kwargs)

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=claimed["attempt_count"],
        recalculate_fn=tracking_recalculate,
    )
    assert result["state"] == "CONSUMED"
    assert calls == ["fixture"]
    rows = [
        row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    ]
    for row in rows:
        assert row["components"] != {"origin": "unrelated-handoff"}
        assert row["missing"] != ["sentinel-unrelated"]
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_non_handoff_scoring_in_interrupted_window_does_not_reuse_matches(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="non-handoff-window-provenance",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    assert claimed["attempt_count"] == 2

    def stop_before_scoring(*_args, **_kwargs):
        raise RuntimeError("synthetic stop before matching commit")

    with pytest.raises(RuntimeError):
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=claimed["attempt_count"],
            recalculate_fn=stop_before_scoring,
        )
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    with reopened.engine.connect() as connection:
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_STARTED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars())) == 1
        assert list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == "MATCHES_RECALCULATED",
            m.audit.c.entity_id == "fixture",
        )).scalars()) == []

    # An unrelated non-handoff recalculation runs in the window after the
    # interrupted attempt wrote STARTED, with the same profile/version and
    # candidates but different scoring criteria.
    tasks_module.recalculate(
        reopened, "fixture", profile_version=staged_version,
        candidate_job_ids=expected_job_ids,
        scoring_criteria={
            "include_titles": ["Sales"],
            "remote": "ANY",
            "role_scoring_profile": {
                "id": "unrelated-window-profile",
                "version": "synthetic-v1",
                "schema_version": 1,
                "role_family": "Systems",
                "weights": {"skills": 100},
                "thresholds": {},
            },
        },
        allow_source_less_discovery=False,
    )
    unrelated_rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    }
    assert set(unrelated_rows) == set(expected_job_ids)

    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    replacement = claim(reopened, case["operation_id"])
    assert replacement is not None and replacement["state"] == "RUNNING"
    assert replacement["attempt_count"] == 3
    calls = []

    def tracking_recalculate(store_arg, profile_id, *args, **kwargs):
        calls.append(list(kwargs.get("candidate_job_ids") or []))
        return tasks_module.recalculate(store_arg, profile_id, *args, **kwargs)

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement["attempt_count"],
        recalculate_fn=tracking_recalculate,
    )
    assert result["state"] == "CONSUMED"
    assert calls == [list(expected_job_ids)]
    rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    }
    assert set(rows) == set(expected_job_ids)
    assert any(
        (
            rows[job_id]["score"] != unrelated_rows[job_id]["score"]
            or rows[job_id]["components"]
            != unrelated_rows[job_id]["components"]
        )
        for job_id in expected_job_ids
    )
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_non_handoff_scoring_after_completed_commit_does_not_reuse_matches(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="non-handoff-after-commit",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    assert claimed["attempt_count"] == 2
    original_append = handoff_module._append_once

    def stop_before_marker(
            connection, event_id, entity_id, action, payload, timestamp=None):
        if action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION:
            raise RuntimeError("synthetic stop before completed marker")
        return original_append(
            connection, event_id, entity_id, action, payload, timestamp,
        )

    with patch.object(
            handoff_module, "_append_once",
            side_effect=stop_before_marker), pytest.raises(RuntimeError):
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=claimed["attempt_count"],
        )
    staged_rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    }
    assert set(staged_rows) == set(expected_job_ids)
    tasks_module.recalculate(
        reopened, "fixture", profile_version=staged_version,
        candidate_job_ids=expected_job_ids,
        scoring_criteria={
            "include_titles": ["Sales"],
            "remote": "ANY",
            "role_scoring_profile": {
                "id": "unrelated-after-commit-profile",
                "version": "synthetic-v1",
                "schema_version": 1,
                "role_family": "Systems",
                "weights": {"skills": 100},
                "thresholds": {},
            },
        },
        allow_source_less_discovery=False,
    )
    foreign_rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    }
    assert any(
        foreign_rows[job_id]["score"] != staged_rows[job_id]["score"]
        or foreign_rows[job_id]["components"]
        != staged_rows[job_id]["components"]
        for job_id in expected_job_ids
    )
    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    replacement = claim(reopened, case["operation_id"])
    assert replacement is not None and replacement["state"] == "RUNNING"
    assert replacement["attempt_count"] == 3
    calls = []

    def tracking_recalculate(store_arg, profile_id, *args, **kwargs):
        calls.append(list(kwargs.get("candidate_job_ids") or []))
        return tasks_module.recalculate(store_arg, profile_id, *args, **kwargs)

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement["attempt_count"],
        recalculate_fn=tracking_recalculate,
    )
    assert result["state"] == "CONSUMED"
    assert calls == [list(expected_job_ids)]
    rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    }
    for job_id in expected_job_ids:
        assert rows[job_id]["score"] == staged_rows[job_id]["score"]
        assert rows[job_id]["components"] == staged_rows[job_id]["components"]
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def _stage_later_unrelated_handoff(store, handoff, staged_version, job_id):
    with store.engine.begin() as connection:
        return stage_match_handoff(
            connection,
            operation_id="later-unrelated-operation",
            profile_id="fixture",
            profile_version=staged_version,
            source_id="unrelated-source",
            search_profile_id="unrelated-search",
            scoring_criteria={"include_titles": ["Sales"], "remote": "ANY"},
            job_ids=[job_id],
            collection_summary=deepcopy(handoff["collection_summary"]),
        )


def test_scoped_replay_reuses_own_result_despite_later_unrelated_handoff(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="later-unrelated-handoff",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    with store.engine.connect() as connection:
        sales_job_id = connection.execute(select(m.jobs.c.id).where(
            m.jobs.c.title == "Synthetic Sales Representative",
        )).scalar_one()
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    assert claimed["attempt_count"] == 2
    original_append = handoff_module._append_once

    def stop_before_marker(
            connection, event_id, entity_id, action, payload, timestamp=None):
        if action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION:
            raise RuntimeError("synthetic stop before completed marker")
        return original_append(
            connection, event_id, entity_id, action, payload, timestamp,
        )

    with patch.object(
            handoff_module, "_append_once",
            side_effect=stop_before_marker), pytest.raises(RuntimeError):
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=claimed["attempt_count"],
        )
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    other = _stage_later_unrelated_handoff(
        reopened, handoff, staged_version, sales_job_id,
    )
    other_result = consume_match_handoff(reopened, other["handoff_id"])
    assert other_result["state"] == "CONSUMED"
    later_rows = [
        row for row in _match_rows(reopened) if row["job_id"] == sales_job_id
    ]
    assert later_rows and all(
        row["profile_version"] == staged_version for row in later_rows
    )
    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    replacement = claim(reopened, case["operation_id"])
    assert replacement is not None and replacement["state"] == "RUNNING"
    assert replacement["attempt_count"] == 3

    def must_not_recompute(*_args, **_kwargs):
        raise AssertionError(
            "scoped handoff replay recomputed its completed result",
        )

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement["attempt_count"],
        recalculate_fn=must_not_recompute,
    )
    assert result["state"] == "CONSUMED"
    assert result["replayed"] is False
    assert result["profile_version"] == staged_version
    assert result["matched_job_ids"] == expected_job_ids
    rows = _match_rows(reopened)
    candidate_rows = [
        row for row in rows if row["job_id"] in set(expected_job_ids)
    ]
    assert len(candidate_rows) == len(expected_job_ids)
    for row in candidate_rows:
        assert row["profile_version"] == staged_version
        assert row["id"] == identity(
            row["job_id"], "fixture", staged_version,
        )
    assert any(row["job_id"] == sales_job_id for row in rows)
    with reopened.engine.connect() as connection:
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == "MATCHES_RECALCULATED",
            m.audit.c.entity_id == "fixture",
        )).scalars())) == 2
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars())) == 1
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_STARTED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars())) == 1
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_scoped_replay_recalculates_when_own_completed_result_is_absent(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="later-handoff-no-own-result",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    with store.engine.connect() as connection:
        sales_job_id = connection.execute(select(m.jobs.c.id).where(
            m.jobs.c.title == "Synthetic Sales Representative",
        )).scalar_one()
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    assert claimed["attempt_count"] == 2

    def stop_before_scoring(*_args, **_kwargs):
        raise RuntimeError("synthetic stop before matching commit")

    with pytest.raises(RuntimeError):
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=claimed["attempt_count"],
            recalculate_fn=stop_before_scoring,
        )
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    other = _stage_later_unrelated_handoff(
        reopened, handoff, staged_version, sales_job_id,
    )
    other_result = consume_match_handoff(reopened, other["handoff_id"])
    assert other_result["state"] == "CONSUMED"
    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    replacement = claim(reopened, case["operation_id"])
    assert replacement is not None and replacement["state"] == "RUNNING"
    assert replacement["attempt_count"] == 3
    calls = []

    def tracking_recalculate(store_arg, profile_id, *args, **kwargs):
        calls.append(profile_id)
        return tasks_module.recalculate(store_arg, profile_id, *args, **kwargs)

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement["attempt_count"],
        recalculate_fn=tracking_recalculate,
    )
    assert result["state"] == "CONSUMED"
    assert calls == ["fixture"]
    rows = _match_rows(reopened)
    candidate_rows = [
        row for row in rows if row["job_id"] in set(expected_job_ids)
    ]
    assert len(candidate_rows) == len(expected_job_ids)
    for row in candidate_rows:
        assert row["profile_version"] == staged_version
        assert row["id"] == identity(
            row["job_id"], "fixture", staged_version,
        )
    assert any(row["job_id"] == sales_job_id for row in rows)
    with reopened.engine.connect() as connection:
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == "MATCHES_RECALCULATED",
            m.audit.c.entity_id == "fixture",
        )).scalars())) == 2
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_scoped_replay_recalculates_only_overlapping_successor_subset(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="overlapping-successor",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    expected_job_ids = case["expected_job_ids"]
    overlap_job_id, unaffected_job_id = expected_job_ids
    with store.engine.connect() as connection:
        sales_job_id = connection.execute(select(m.jobs.c.id).where(
            m.jobs.c.title == "Synthetic Sales Representative",
        )).scalar_one()
    assert sales_job_id not in expected_job_ids
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    assert claimed["attempt_count"] == 2
    original_append = handoff_module._append_once

    def stop_before_marker(
            connection, event_id, entity_id, action, payload, timestamp=None):
        if action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION:
            raise RuntimeError("synthetic stop before completed marker")
        return original_append(
            connection, event_id, entity_id, action, payload, timestamp,
        )

    with patch.object(
            handoff_module, "_append_once",
            side_effect=stop_before_marker), pytest.raises(RuntimeError):
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=claimed["attempt_count"],
        )
    a_rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    }
    assert set(a_rows) == set(expected_job_ids)
    assert all(
        row["job_id"] != sales_job_id for row in _match_rows(reopened)
    )
    for row in a_rows.values():
        assert row["profile_version"] == staged_version
        assert row["id"] == identity(
            row["job_id"], "fixture", staged_version,
        )
    with reopened.engine.begin() as connection:
        other = stage_match_handoff(
            connection,
            operation_id="overlapping-successor-operation",
            profile_id="fixture",
            profile_version=staged_version,
            source_id="overlapping-source",
            search_profile_id="overlapping-search",
            scoring_criteria={
                "include_titles": ["Engineer"],
                "remote": "ANY",
                "role_scoring_profile": {
                    "id": "successor-overlap-profile",
                    "version": "synthetic-v1",
                    "schema_version": 1,
                    "role_family": "Systems",
                    "weights": {"skills": 100},
                    "thresholds": {},
                },
            },
            job_ids=[overlap_job_id],
            collection_summary=deepcopy(handoff["collection_summary"]),
        )
    other_result = consume_match_handoff(reopened, other["handoff_id"])
    assert other_result["state"] == "CONSUMED"
    successor_row = next(
        row for row in _match_rows(reopened)
        if row["job_id"] == overlap_job_id
    )
    assert (
        successor_row["score"] != a_rows[overlap_job_id]["score"]
        or successor_row["components"] != a_rows[overlap_job_id]["components"]
    )
    unaffected_row = next(
        row for row in _match_rows(reopened)
        if row["job_id"] == unaffected_job_id
    )
    assert unaffected_row["components"] == a_rows[unaffected_job_id]["components"]
    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    replacement = claim(reopened, case["operation_id"])
    assert replacement is not None and replacement["state"] == "RUNNING"
    assert replacement["attempt_count"] == 3
    calls = []

    def tracking_recalculate(store_arg, profile_id, *args, **kwargs):
        calls.append(list(kwargs.get("candidate_job_ids") or []))
        return tasks_module.recalculate(store_arg, profile_id, *args, **kwargs)

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement["attempt_count"],
        recalculate_fn=tracking_recalculate,
    )
    assert result["state"] == "CONSUMED"
    assert calls == [[overlap_job_id]]
    rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in set(expected_job_ids)
    }
    assert rows[overlap_job_id]["score"] == a_rows[overlap_job_id]["score"]
    assert (
        rows[overlap_job_id]["components"]
        == a_rows[overlap_job_id]["components"]
    )
    assert rows[unaffected_job_id]["score"] == a_rows[unaffected_job_id]["score"]
    assert (
        rows[unaffected_job_id]["components"]
        == a_rows[unaffected_job_id]["components"]
    )
    assert all(
        row["job_id"] != sales_job_id for row in _match_rows(reopened)
    )
    with reopened.engine.connect() as connection:
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == "MATCHES_RECALCULATED",
            m.audit.c.entity_id == "fixture",
        )).scalars())) == 3
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_MATCHED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars())) == 1
        assert len(list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == handoff_module.MATCH_HANDOFF_STARTED_ACTION,
            m.audit.c.entity_id == case["operation_id"],
        )).scalars())) == 1
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


def test_marker_present_replay_recalculates_overlapping_successor_subset(
        tmp_path, monkeypatch):
    case = _paused_handoff_workspace(
        tmp_path, monkeypatch, tag="overlapping-after-marker",
    )
    store = case["store"]
    handoff = case["handoff"]
    staged_version = handoff["profile_version"]
    overlap_job_id, unaffected_job_id = case["expected_job_ids"]
    store.engine.dispose()
    reopened = Store(case["url"])
    with reopened.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == "handoff-search",
        ).values(enabled=True))
    claimed = claim(reopened, case["operation_id"])
    assert claimed is not None and claimed["state"] == "RUNNING"
    assert claimed["attempt_count"] == 2
    original_append = handoff_module._append_once

    def stop_before_ack(
            connection, event_id, entity_id, action, payload, timestamp=None):
        if action == handoff_module.MATCH_HANDOFF_CONSUMED_ACTION:
            raise RuntimeError("synthetic stop before acknowledgement")
        return original_append(
            connection, event_id, entity_id, action, payload, timestamp,
        )

    with patch.object(
            handoff_module, "_append_once",
            side_effect=stop_before_ack), pytest.raises(RuntimeError):
        consume_match_handoff(
            reopened, handoff["handoff_id"],
            operation_attempt=claimed["attempt_count"],
        )
    assert read_match_handoff(reopened, handoff["handoff_id"])["state"] == (
        "PENDING"
    )
    a_rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in {overlap_job_id, unaffected_job_id}
    }
    assert set(a_rows) == {overlap_job_id, unaffected_job_id}
    with reopened.engine.begin() as connection:
        other = stage_match_handoff(
            connection,
            operation_id="overlapping-after-marker-operation",
            profile_id="fixture",
            profile_version=staged_version,
            source_id="overlapping-marker-source",
            search_profile_id="overlapping-marker-search",
            scoring_criteria={
                "include_titles": ["Engineer"],
                "remote": "ANY",
                "role_scoring_profile": {
                    "id": "successor-marker-profile",
                    "version": "synthetic-v1",
                    "schema_version": 1,
                    "role_family": "Systems",
                    "weights": {"skills": 100},
                    "thresholds": {},
                },
            },
            job_ids=[overlap_job_id],
            collection_summary=deepcopy(handoff["collection_summary"]),
        )
    other_result = consume_match_handoff(reopened, other["handoff_id"])
    assert other_result["state"] == "CONSUMED"
    successor_row = next(
        row for row in _match_rows(reopened)
        if row["job_id"] == overlap_job_id
    )
    assert (
        successor_row["score"] != a_rows[overlap_job_id]["score"]
        or successor_row["components"] != a_rows[overlap_job_id]["components"]
    )
    with reopened.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == case["operation_id"],
        ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
    assert recover_expired(reopened) == 1
    replacement = claim(reopened, case["operation_id"])
    assert replacement is not None and replacement["state"] == "RUNNING"
    assert replacement["attempt_count"] == 3
    calls = []

    def tracking_recalculate(store_arg, profile_id, *args, **kwargs):
        calls.append(list(kwargs.get("candidate_job_ids") or []))
        return tasks_module.recalculate(store_arg, profile_id, *args, **kwargs)

    result = consume_match_handoff(
        reopened, handoff["handoff_id"],
        operation_attempt=replacement["attempt_count"],
        recalculate_fn=tracking_recalculate,
    )
    assert result["state"] == "CONSUMED"
    assert calls == [[overlap_job_id]]
    rows = {
        row["job_id"]: row for row in _match_rows(reopened)
        if row["job_id"] in {overlap_job_id, unaffected_job_id}
    }
    assert rows[overlap_job_id]["score"] == a_rows[overlap_job_id]["score"]
    assert (
        rows[overlap_job_id]["components"]
        == a_rows[overlap_job_id]["components"]
    )
    assert rows[unaffected_job_id]["components"] == (
        a_rows[unaffected_job_id]["components"]
    )
    assert len(_consumed_events(reopened, case["operation_id"])) == 1
    reopened.engine.dispose()


ROOT = Path(__file__).resolve().parents[2]


def _process_worker(mode, operation_id):
    """Execute one handoff attempt inside a fresh Python process."""
    connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] == "127.0.0.1", "non-loopback connection forbidden"
        return connect(sock, address)

    guards = (
        patch("socket.socket.connect", loopback_only),
        patch("socket.getaddrinfo", side_effect=AssertionError("network forbidden")),
    )
    registry = SourceAdapterRegistry((("fixture_handoff", _SeededHandoffAdapter),))
    with ExitStack() as stack:
        for guard in guards:
            stack.enter_context(guard)
        if mode == "execute-pause":
            original_consume = tasks_module.consume_match_handoff
            paused_once = {"done": False}

            def pause_during_matching(store_arg, handoff_id, **kwargs):
                if not paused_once["done"]:
                    paused_once["done"] = True
                    with store_arg.engine.begin() as connection:
                        connection.execute(update(m.search_profiles).where(
                            m.search_profiles.c.id == "handoff-search",
                        ).values(enabled=False))
                return original_consume(store_arg, handoff_id, **kwargs)

            stack.enter_context(patch.object(
                tasks_module, "consume_match_handoff",
                side_effect=pause_during_matching,
            ))
        elif mode != "execute-resume":
            raise ValueError("unsupported process worker mode")
        result = tasks_module.execute_operation(
            operation_id, source_registry=registry,
        )
    print("RESULT=" + json.dumps({
        "result": result,
        "search_calls": _SeededHandoffAdapter.search_calls,
    }))


def test_paused_handoff_resumes_in_fresh_process_without_recollection(
        tmp_path, monkeypatch):
    _SeededHandoffAdapter.search_calls = 0
    url = f"sqlite:///{(tmp_path / 'handoff-process.sqlite').as_posix()}"
    root = tmp_path
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_MOCK_ORIGIN", "http://127.0.0.1:1")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(root / "outputs"))
    registry = SourceAdapterRegistry((
        ("fixture_handoff", _SeededHandoffAdapter),
    ))
    store, _source_id = _seed_workspace(url, registry)
    try:
        tick = scheduler_tick(store, Mock())
        operation_id = next(
            row["operation_id"] for row in tick["saved_searches"]["scheduled"]
            if row["search_profile_id"] == "handoff-search"
        )
        with store.engine.connect() as connection:
            queued = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
    finally:
        store.engine.dispose()

    env = {
        **os.environ,
        "MJOBS_DATABASE_URL": url,
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        "MJOBS_OUTPUT_DIR": str(root / "outputs"),
        "PYTHONUTF8": "1",
    }

    def run(mode):
        child = subprocess.run(
            [sys.executable, "-m",
             "tests.integration.test_pipeline_match_handoff_156",
             mode, operation_id],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert child.returncode == 0, child.stdout + child.stderr
        lines = [
            line.removeprefix("RESULT=") for line in child.stdout.splitlines()
            if line.startswith("RESULT=")
        ]
        assert len(lines) == 1, child.stdout
        return json.loads(lines[0])

    paused = run("execute-pause")
    assert paused["result"]["status"] == "PAUSED", paused
    assert paused["result"]["error_category"] == "SAVED_SEARCH_PAUSED", paused
    assert paused["search_calls"] == 1, paused

    store = Store(url)
    try:
        with store.engine.connect() as connection:
            paused_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
            jobs = {
                row["title"]: row["id"]
                for row in connection.execute(select(
                    m.jobs.c.id, m.jobs.c.title,
                )).mappings()
            }
            new_matches = list(connection.execute(select(m.matches.c.job_id).where(
                m.matches.c.job_id != "preexisting-job",
            )).scalars())
            preexisting = dict(connection.execute(select(m.matches).where(
                m.matches.c.job_id == "preexisting-job",
            )).mappings().one())
        assert paused_operation["state"] == "QUEUED"
        assert paused_operation["error"] == "SAVED_SEARCH_PAUSED"
        assert paused_operation["attempt_count"] == 1
        assert paused_operation["completed_at"] is None
        expected_job_ids = sorted((
            jobs["Synthetic Systems Engineer"],
            jobs["Synthetic Data Engineer"],
        ))
        sales_job_id = jobs["Synthetic Sales Representative"]
        handoff = find_operation_match_handoff(store, operation_id)
        assert handoff is not None
        assert handoff["state"] == "PENDING"
        assert handoff["job_ids"] == expected_job_ids
        staged_profile_version = handoff["profile_version"]
        assert new_matches == []
        assert preexisting["score"] == 73.0
        assert preexisting["components"] == {"origin": "prior-match"}
        assert preexisting["missing"] == ["preserve this history"]
    finally:
        store.engine.dispose()

    store = Store(url)
    try:
        changed_profile = deepcopy(PROFILE)
        changed_profile["name"] = "Edited After Pause"
        changed_profile.setdefault("preferences", {})["automation_switches"] = {
            "discovery_enabled": True,
            "company_discovery_enabled": True,
            "ai_processing_enabled": False,
            "document_generation_enabled": False,
            "application_prep_enabled": False,
            "auto_submit_enabled": False,
        }
        store.save_profile(changed_profile)
        assert store.profile("fixture")["version"] != staged_profile_version
        with store.engine.begin() as connection:
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "handoff-search",
            ).values(
                enabled=True,
                criteria={"include_titles": ["Sales"], "remote": "ANY"},
            ))
    finally:
        store.engine.dispose()

    resumed = run("execute-resume")
    assert resumed["result"]["status"] == "COMPLETED", resumed
    assert resumed["search_calls"] == 0, resumed

    store = Store(url)
    try:
        consumed = read_match_handoff(store, handoff["handoff_id"])
        assert consumed["state"] == "CONSUMED"
        assert consumed["job_ids"] == expected_job_ids
        assert consumed["scoring_criteria"]["include_titles"] == ["Engineer"]
        with store.engine.connect() as connection:
            completed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
            matches = {
                row["job_id"]: dict(row)
                for row in connection.execute(select(m.matches)).mappings()
            }
            consumed_events = list(connection.execute(
                select(m.audit.c.id).where(
                    m.audit.c.action == MATCH_HANDOFF_CONSUMED_ACTION,
                    m.audit.c.entity_id == operation_id,
                )
            ).scalars())
            history = [
                dict(row) for row in connection.execute(
                    select(m.audit.c.action, m.audit.c.payload).where(
                        m.audit.c.action == "SEARCH_RUN_COMPLETED",
                        m.audit.c.entity_id == "fixture",
                    )
                ).mappings()
            ]
        assert completed["state"] == "COMPLETED"
        assert completed["attempt_count"] == 2
        assert completed["error"] is None
        assert completed["params"] == queued["params"]
        assert set(expected_job_ids) <= set(matches)
        assert sales_job_id not in matches
        assert consumed["profile_version"] == staged_profile_version
        for job_id in expected_job_ids:
            assert matches[job_id]["profile_version"] == staged_profile_version
            assert matches[job_id]["id"] == identity(
                job_id, "fixture", staged_profile_version,
            )
        assert matches["preexisting-job"]["score"] == 73.0
        assert matches["preexisting-job"]["components"] == {
            "origin": "prior-match",
        }
        assert consumed_events == [
            identity(
                "pipeline-match-handoff-consumed-v1",
                handoff["handoff_id"],
            ),
        ]
        assert len(history) == 1
        payload = history[0]["payload"]
        assert payload["results"] == 4
        assert payload["duplicates"] == 1
        assert payload["new_jobs"] == 2
        assert payload["filters"] == handoff["scoring_criteria"]
        assert payload["status"] == "COMPLETED"
    finally:
        store.engine.dispose()


def _postgres_schema_scoped_url(base):
    schema = "mjobs_handoff156_" + uuid4().hex
    admin = create_engine(
        base, hide_parameters=True, connect_args={"connect_timeout": 5},
    )
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    except BaseException:
        admin.dispose()
        raise
    scoped = base.update_query_dict({
        "options": (
            f"-csearch_path={schema} -clock_timeout=8000 "
            "-cstatement_timeout=20000"
        ),
    }).render_as_string(hide_password=False)
    return admin, schema, scoped


@pytest.mark.skipif(
    not POSTGRES_URL,
    reason=(
        "Set MJOBS_TEST_POSTGRES_URL to an explicitly disposable loopback "
        "mjobs_test database"
    ),
)
def test_paused_postgresql_handoff_resumes_in_fresh_process(
        tmp_path, monkeypatch):
    _SeededHandoffAdapter.search_calls = 0
    base = disposable_url(POSTGRES_URL)
    admin, schema, url = _postgres_schema_scoped_url(base)
    try:
        root = tmp_path
        monkeypatch.setenv("MJOBS_DATABASE_URL", url)
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
        monkeypatch.setenv("MJOBS_MOCK_ORIGIN", "http://127.0.0.1:1")
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(root / "outputs"))
        registry = SourceAdapterRegistry((
            ("fixture_handoff", _SeededHandoffAdapter),
        ))
        store, _source_id = _seed_workspace(url, registry)
        try:
            tick = scheduler_tick(store, Mock())
            operation_id = next(
                row["operation_id"]
                for row in tick["saved_searches"]["scheduled"]
                if row["search_profile_id"] == "handoff-search"
            )
            with store.engine.connect() as connection:
                queued = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id,
                )).mappings().one())
        finally:
            store.engine.dispose()

        env = {
            **os.environ,
            "MJOBS_DATABASE_URL": url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(root / "outputs"),
            "PYTHONUTF8": "1",
        }

        def run(mode):
            child = subprocess.run(
                [sys.executable, "-m",
                 "tests.integration.test_pipeline_match_handoff_156",
                 mode, operation_id],
                cwd=ROOT, env=env, capture_output=True, text=True,
                timeout=90,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert child.returncode == 0, child.stdout + child.stderr
            lines = [
                line.removeprefix("RESULT=")
                for line in child.stdout.splitlines()
                if line.startswith("RESULT=")
            ]
            assert len(lines) == 1, child.stdout
            return json.loads(lines[0])

        paused = run("execute-pause")
        assert paused["result"]["status"] == "PAUSED", paused
        assert paused["result"]["error_category"] == "SAVED_SEARCH_PAUSED", paused
        assert paused["search_calls"] == 1, paused

        store = Store(url)
        try:
            with store.engine.connect() as connection:
                paused_operation = dict(connection.execute(select(
                    m.operations,
                ).where(m.operations.c.id == operation_id)).mappings().one())
                jobs = {
                    row["title"]: row["id"]
                    for row in connection.execute(select(
                        m.jobs.c.id, m.jobs.c.title,
                    )).mappings()
                }
                new_matches = list(connection.execute(select(
                    m.matches.c.job_id,
                ).where(m.matches.c.job_id != "preexisting-job")).scalars())
                preexisting = dict(connection.execute(select(m.matches).where(
                    m.matches.c.job_id == "preexisting-job",
                )).mappings().one())
            assert paused_operation["state"] == "QUEUED"
            assert paused_operation["error"] == "SAVED_SEARCH_PAUSED"
            assert paused_operation["attempt_count"] == 1
            assert paused_operation["completed_at"] is None
            expected_job_ids = sorted((
                jobs["Synthetic Systems Engineer"],
                jobs["Synthetic Data Engineer"],
            ))
            sales_job_id = jobs["Synthetic Sales Representative"]
            handoff = find_operation_match_handoff(store, operation_id)
            assert handoff is not None
            assert handoff["state"] == "PENDING"
            assert handoff["job_ids"] == expected_job_ids
            assert new_matches == []
            assert preexisting["score"] == 73.0
            assert preexisting["components"] == {"origin": "prior-match"}

            with store.engine.begin() as connection:
                restaged = stage_match_handoff(
                    connection,
                    operation_id=operation_id,
                    profile_id=handoff["profile_id"],
                    profile_version=handoff["profile_version"],
                    source_id=handoff["source_id"],
                    search_profile_id=handoff["search_profile_id"],
                    scoring_criteria=handoff["scoring_criteria"],
                    job_ids=handoff["job_ids"],
                    collection_summary=handoff["collection_summary"],
                )
            assert restaged["handoff_id"] == handoff["handoff_id"]
            assert restaged["state"] == "PENDING"

            with store.engine.begin() as connection:
                connection.execute(update(m.search_profiles).where(
                    m.search_profiles.c.id == "handoff-search",
                ).values(
                    enabled=True,
                    criteria={"include_titles": ["Sales"], "remote": "ANY"},
                ))
        finally:
            store.engine.dispose()

        resumed = run("execute-resume")
        assert resumed["result"]["status"] == "COMPLETED", resumed
        assert resumed["search_calls"] == 0, resumed

        store = Store(url)
        try:
            consumed = read_match_handoff(store, handoff["handoff_id"])
            assert consumed["state"] == "CONSUMED"
            assert consumed["job_ids"] == expected_job_ids
            assert consumed["scoring_criteria"]["include_titles"] == ["Engineer"]
            replayed = consume_match_handoff(store, handoff["handoff_id"])
            assert replayed["state"] == "CONSUMED"
            assert replayed["replayed"] is True
            assert replayed["matched_job_ids"] == expected_job_ids
            assert replayed["external_submission_enabled"] is False
            with store.engine.connect() as connection:
                completed = dict(connection.execute(select(
                    m.operations,
                ).where(m.operations.c.id == operation_id)).mappings().one())
                matches = {
                    row["job_id"]: dict(row)
                    for row in connection.execute(select(m.matches)).mappings()
                }
                consumed_events = list(connection.execute(select(
                    m.audit.c.id,
                ).where(
                    m.audit.c.action == MATCH_HANDOFF_CONSUMED_ACTION,
                    m.audit.c.entity_id == operation_id,
                )).scalars())
                history = [
                    dict(row) for row in connection.execute(select(
                        m.audit.c.action, m.audit.c.payload,
                    ).where(
                        m.audit.c.action == "SEARCH_RUN_COMPLETED",
                        m.audit.c.entity_id == "fixture",
                    )).mappings()
                ]
            assert completed["state"] == "COMPLETED"
            assert completed["attempt_count"] == 2
            assert completed["error"] is None
            assert completed["params"] == queued["params"]
            assert set(expected_job_ids) <= set(matches)
            assert sales_job_id not in matches
            assert matches["preexisting-job"]["score"] == 73.0
            assert matches["preexisting-job"]["missing"] == [
                "preserve this history",
            ]
            assert matches["preexisting-job"]["components"] == {
                "origin": "prior-match",
            }
            assert consumed_events == [
                identity(
                    "pipeline-match-handoff-consumed-v1",
                    handoff["handoff_id"],
                ),
            ]
            assert len(history) == 1
            payload = history[0]["payload"]
            assert payload["results"] == 4
            assert payload["duplicates"] == 1
            assert payload["new_jobs"] == 2
            assert payload["filters"] == handoff["scoring_criteria"]
            assert payload["status"] == "COMPLETED"
        finally:
            store.engine.dispose()
    finally:
        try:
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        finally:
            admin.dispose()


@pytest.mark.skipif(
    not POSTGRES_URL,
    reason=(
        "Set MJOBS_TEST_POSTGRES_URL to an explicitly disposable loopback "
        "mjobs_test database"
    ),
)
def test_postgresql_overlapping_successor_scoped_replay_and_cancel_before_ack(
        tmp_path, monkeypatch):
    _SeededHandoffAdapter.search_calls = 0
    base = disposable_url(POSTGRES_URL)
    admin, schema, url = _postgres_schema_scoped_url(base)
    stores = []
    threads = []
    events = []
    try:
        monkeypatch.setenv("MJOBS_DATABASE_URL", url)
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
        monkeypatch.setenv("MJOBS_MOCK_ORIGIN", "http://127.0.0.1:1")
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path / "outputs"))
        registry = SourceAdapterRegistry((
            ("fixture_handoff", _SeededHandoffAdapter),
        ))
        store, _source_id = _seed_workspace(url, registry)
        stores.append(store)
        tick = scheduler_tick(store, Mock())
        operation_id = next(
            row["operation_id"]
            for row in tick["saved_searches"]["scheduled"]
            if row["search_profile_id"] == "handoff-search"
        )
        original_consume = tasks_module.consume_match_handoff
        paused_state = {"done": False}

        def pause_during_matching(store_arg, handoff_id, **kwargs):
            if not paused_state["done"]:
                paused_state["done"] = True
                with store_arg.engine.begin() as connection:
                    connection.execute(update(m.search_profiles).where(
                        m.search_profiles.c.id == "handoff-search",
                    ).values(enabled=False))
            return original_consume(store_arg, handoff_id, **kwargs)

        with patch.object(
                tasks_module, "consume_match_handoff",
                side_effect=pause_during_matching):
            first = tasks_module.execute_operation(
                operation_id, source_registry=registry,
            )
        assert first["status"] == "PAUSED", first
        handoff = find_operation_match_handoff(store, operation_id)
        assert handoff is not None and handoff["state"] == "PENDING"
        with store.engine.connect() as connection:
            sales_job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.title == "Synthetic Sales Representative",
            )).scalar_one()
        staged_version = handoff["profile_version"]
        overlap_job_id, unaffected_job_id = handoff["job_ids"]
        assert sales_job_id not in handoff["job_ids"]
        store.engine.dispose()

        main_store = Store(url)
        stores.append(main_store)
        with main_store.engine.begin() as connection:
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "handoff-search",
            ).values(enabled=True))
        claimed = claim(main_store, operation_id)
        assert claimed is not None and claimed["state"] == "RUNNING"
        assert claimed["attempt_count"] == 2
        original_recalculate = tasks_module.recalculate
        old_entered = threading.Event()
        old_resume = threading.Event()
        events.extend((old_entered, old_resume))

        def old_fenced_recalculate(store_arg, profile_id, *args, **kwargs):
            original_recalculate(
                store_arg, profile_id, *args, **kwargs,
            )
            old_entered.set()
            if not old_resume.wait(15):
                raise TimeoutError("test did not release old PG attempt")
            raise RuntimeError(
                "synthetic old attempt interruption after matching commit",
            )

        old_store = Store(url)
        stores.append(old_store)
        old_result = {}

        def run_old_attempt():
            try:
                old_result["value"] = consume_match_handoff(
                    old_store, handoff["handoff_id"],
                    operation_attempt=claimed["attempt_count"],
                    recalculate_fn=old_fenced_recalculate,
                )
            except RuntimeError as failure:
                old_result["error"] = failure

        old_thread = threading.Thread(target=run_old_attempt, daemon=True)
        threads.append(old_thread)
        old_thread.start()
        assert old_entered.wait(15), "old PG attempt did not commit matching"
        a_rows = {
            row["job_id"]: row for row in _match_rows(main_store)
            if row["job_id"] in {overlap_job_id, unaffected_job_id}
        }
        assert set(a_rows) == {overlap_job_id, unaffected_job_id}
        assert all(
            row["job_id"] != sales_job_id for row in _match_rows(main_store)
        )
        with main_store.engine.begin() as connection:
            other = stage_match_handoff(
                connection,
                operation_id="pg-overlapping-successor-operation",
                profile_id="fixture",
                profile_version=staged_version,
                source_id="pg-overlapping-source",
                search_profile_id="pg-overlapping-search",
                scoring_criteria={
                    "include_titles": ["Engineer"],
                    "remote": "ANY",
                    "role_scoring_profile": {
                        "id": "pg-successor-overlap-profile",
                        "version": "synthetic-v1",
                        "schema_version": 1,
                        "role_family": "Systems",
                        "weights": {"skills": 100},
                        "thresholds": {},
                    },
                },
                job_ids=[overlap_job_id],
                collection_summary=deepcopy(handoff["collection_summary"]),
            )
        other_result = consume_match_handoff(main_store, other["handoff_id"])
        assert other_result["state"] == "CONSUMED"
        successor_row = next(
            row for row in _match_rows(main_store)
            if row["job_id"] == overlap_job_id
        )
        assert (
            successor_row["score"] != a_rows[overlap_job_id]["score"]
            or successor_row["components"]
            != a_rows[overlap_job_id]["components"]
        )
        old_resume.set()
        old_thread.join(15)
        assert not old_thread.is_alive(), "old PG attempt did not finish"
        assert isinstance(old_result.get("error"), RuntimeError), old_result
        assert read_match_handoff(main_store, handoff["handoff_id"])["state"] == (
            "PENDING"
        )
        with main_store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
        assert recover_expired(main_store) == 1
        replacement = claim(main_store, operation_id)
        assert replacement is not None and replacement["state"] == "RUNNING"
        assert replacement["attempt_count"] == 3
        scoped_entered = threading.Event()
        scoped_resume = threading.Event()
        events.extend((scoped_entered, scoped_resume))
        calls = []

        def replacement_fenced_recalculate(
                store_arg, profile_id, *args, **kwargs):
            calls.append(list(kwargs.get("candidate_job_ids") or []))
            result = original_recalculate(
                store_arg, profile_id, *args, **kwargs,
            )
            scoped_entered.set()
            if not scoped_resume.wait(15):
                raise TimeoutError("test did not release replacement PG attempt")
            return result

        replacement_store = Store(url)
        stores.append(replacement_store)
        replacement_result = {}

        def run_replacement_attempt():
            try:
                replacement_result["value"] = consume_match_handoff(
                    replacement_store, handoff["handoff_id"],
                    operation_attempt=replacement["attempt_count"],
                    recalculate_fn=replacement_fenced_recalculate,
                )
            except ValueError as failure:
                replacement_result["error"] = failure

        replacement_thread = threading.Thread(
            target=run_replacement_attempt, daemon=True,
        )
        threads.append(replacement_thread)
        replacement_thread.start()
        assert scoped_entered.wait(15), (
            "replacement PG scoped recalc did not finish"
        )
        cancelled = request_cancel(main_store, operation_id)
        assert cancelled["cancel_requested"] is True
        scoped_resume.set()
        replacement_thread.join(15)
        assert not replacement_thread.is_alive(), (
            "replacement PG attempt did not finish"
        )
        assert isinstance(replacement_result.get("error"), ValueError), (
            replacement_result,
        )
        assert str(replacement_result["error"]) == "MATCH_HANDOFF_CUTOFF"
        assert calls == [[overlap_job_id]]
        assert read_match_handoff(main_store, handoff["handoff_id"])["state"] == (
            "PENDING"
        )
        assert _consumed_events(main_store, operation_id) == []
        rows = {
            row["job_id"]: row for row in _match_rows(main_store)
            if row["job_id"] in {overlap_job_id, unaffected_job_id}
        }
        assert rows[overlap_job_id]["score"] == a_rows[overlap_job_id]["score"]
        assert (
            rows[overlap_job_id]["components"]
            == a_rows[overlap_job_id]["components"]
        )
        assert rows[unaffected_job_id]["components"] == (
            a_rows[unaffected_job_id]["components"]
        )
        assert all(
            row["job_id"] != sales_job_id for row in _match_rows(main_store)
        )
        with main_store.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        assert operation["state"] == "RUNNING"
        assert operation["cancel_requested"] is True
        assert operation["attempt_count"] == 3
        with pytest.raises(ValueError) as stale_ownership:
            consume_match_handoff(
                main_store, handoff["handoff_id"],
                operation_attempt=claimed["attempt_count"],
            )
        assert str(stale_ownership.value) == "MATCH_HANDOFF_CUTOFF"
        assert _SeededHandoffAdapter.search_calls == 1
    finally:
        for event in events:
            event.set()
        for thread in threads:
            if thread.is_alive():
                thread.join(15)
        for owned in stores:
            owned.engine.dispose()
        try:
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        finally:
            admin.dispose()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: test_pipeline_match_handoff_156 MODE OPERATION_ID")
    _process_worker(sys.argv[1], sys.argv[2])
