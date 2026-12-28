"""MJ-REQ-153 company-wide pause/resume across sources, discovery, and queues (Refs #154)."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.automation.queue_pause import filter_paused_queue_rows, queue_pause_reason
from services.company_discovery.fixture_monitoring import (
    MARKER,
    SWITCH_REFUSAL_CODES,
    _authorize as fixture_authorize,
    schedule_fixture_sources,
)
from services.company_discovery.monitoring import (
    _authorize as monitoring_authorize,
    configure_monitoring,
    queue_rediscovery,
    queue_refresh,
    queue_verify,
    schedule_company_sources,
    source_version,
)
from services.discovery.pause import (
    COMPANY_AUTOMATION_PAUSE_ACTION,
    COMPANY_PAUSED_CODE,
    DISCOVERY_PAUSE_CODES,
    company_pause_state,
    discovery_pause_reason,
    is_company_paused,
    pause_company,
    paused_company_ids,
    resume_company,
    set_company_paused,
)
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation


def _seed_profile(store: Store, profile_id: str = "profile-1") -> None:
    profile = {
        **PROFILE,
        "id": profile_id,
        "preferences": {
            **(PROFILE.get("preferences") or {}),
            "automation_switches": {
                "discovery_enabled": True,
                "company_discovery_enabled": True,
                "ai_processing_enabled": True,
                "document_generation_enabled": True,
                "application_prep_enabled": True,
                "auto_submit_enabled": False,
            },
        },
    }
    store.save_profile(profile)
    stamp = now()
    with store.engine.begin() as connection:
        connection.execute(
            m.search_profiles.insert().values(
                id=f"search-{profile_id}",
                profile_id=profile_id,
                name="All roles",
                enabled=True,
                criteria={},
                source_ids=[],
                created_at=stamp,
                updated_at=stamp,
            )
        )


def _seed_company(store: Store, company_id: str, name: str, domain: str) -> None:
    with store.engine.begin() as connection:
        connection.execute(
            m.companies.insert().values(id=company_id, name=name, domain=domain)
        )
        connection.execute(
            m.company_domains.insert().values(
                id=f"dom-{company_id}",
                company_id=company_id,
                domain=domain,
                confidence=1.0,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at=now(),
                last_verified_at=now(),
                evidence={"record": "v=mjobs-verify"},
            )
        )


def _seed_company_source(
    store: Store,
    source_id: str,
    company_id: str,
    domain: str,
    *,
    provider: str = "json_feed",
    strategy: str = "PUBLIC_JSON",
    tenant: str | None = None,
    endpoint: str | None = None,
    career_url: str | None = None,
    collector_source_id: str | None = None,
) -> dict:
    career = career_url or f"https://{domain}/careers"
    feed = endpoint or f"https://{domain}/jobs.json"
    with store.engine.begin() as connection:
        connection.execute(
            m.company_sources.insert().values(
                id=source_id,
                company_id=company_id,
                provider=provider,
                tenant=tenant or company_id,
                endpoint=feed,
                discovered_automatically=True,
                origin="AUTO_DISCOVERED",
                ats_tenant_id=None,
                career_url=career,
                search_url=None,
                feed_url=None,
                public_api_url=feed,
                collection_strategy=strategy,
                confidence=0.9,
                enabled=True,
                priority="NORMAL",
                last_validation=None,
                last_success=None,
                collector_source_id=collector_source_id,
            )
        )
        return dict(
            connection.execute(
                select(m.company_sources).where(m.company_sources.c.id == source_id)
            ).mappings().one()
        )


def _seed_job_and_app(store: Store, company_id: str, job_id: str, app_id: str, profile_id: str = "profile-1") -> None:
    with store.engine.begin() as connection:
        connection.execute(
            m.jobs.insert().values(
                id=job_id,
                company_id=company_id,
                requisition=f"req-{job_id}",
                title="Staff Engineer",
                description="Build systems",
                skills=[],
                location="Remote",
                remote_type="REMOTE",
                attributes={},
            )
        )
        route_id = f"route-{job_id}"
        connection.execute(
            m.routes.insert().values(
                id=route_id,
                job_id=job_id,
                company_id=company_id,
                provider="mock-ats",
                tenant=company_id,
                requisition=f"req-{job_id}",
                url=f"https://example.test/{job_id}",
            )
        )
        profile = store.profile(profile_id, connection=connection)
        connection.execute(
            m.applications.insert().values(
                id=app_id,
                job_id=job_id,
                route_id=route_id,
                profile_id=profile_id,
                profile_version=profile["version"],
                state="QUEUED",
                target="MOCK",
                fact_ids=[],
                trace=[],
                document_version=1,
                confirmation=None,
                created_at=now(),
                submitted_at=None,
            )
        )


class CompanyPauseResumeTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        db_path = Path(self.tempdir.name) / "company-pause.db"
        self.store = Store(f"sqlite:///{db_path}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        _seed_profile(self.store, "profile-1")
        _seed_company(self.store, "co-a", "Acme Systems", "acme.example")
        _seed_company(self.store, "co-b", "Beta Corp", "beta.example")

    def test_pause_resume_persistence_revisions_and_fail_closed_malformed_row(self):
        self.assertIn(COMPANY_PAUSED_CODE, DISCOVERY_PAUSE_CODES)
        self.assertIn(COMPANY_PAUSED_CODE, SWITCH_REFUSAL_CODES)
        with self.store.engine.connect() as conn:
            self.assertFalse(is_company_paused(conn, "co-a"))
            self.assertEqual(company_pause_state(conn, "co-a")["revision"], 0)
            self.assertEqual(paused_company_ids(conn, ["co-a", "co-b"]), set())

        paused = pause_company(self.store, "co-a", reason="Waiting on referral", expected_revision=0)
        self.assertTrue(paused["paused"])
        self.assertEqual(paused["revision"], 1)
        self.assertEqual(paused["reason"], "Waiting on referral")

        with self.assertRaisesRegex(ValueError, "COMPANY_PAUSE_REVISION_CONFLICT"):
            resume_company(self.store, "co-a", expected_revision=0)
        with self.assertRaisesRegex(ValueError, "COMPANY_NOT_FOUND"):
            pause_company(self.store, "missing-co")
        with self.assertRaisesRegex(ValueError, "COMPANY_ID_INVALID"):
            pause_company(self.store, "   ")
        with self.assertRaisesRegex(ValueError, "COMPANY_PAUSE_VALUE_INVALID"):
            set_company_paused(self.store, "co-a", "yes")  # type: ignore[arg-type]

        with self.store.engine.connect() as conn:
            self.assertTrue(is_company_paused(conn, "co-a"))
            self.assertFalse(is_company_paused(conn, "co-b"))
            self.assertEqual(paused_company_ids(conn, ["co-a", "co-b"]), {"co-a"})

        resumed = resume_company(self.store, "co-a", reason="Referral closed", expected_revision=1)
        self.assertFalse(resumed["paused"])
        self.assertEqual(resumed["revision"], 2)
        self.assertTrue(resumed["previous_paused"])

        with self.store.engine.connect() as conn:
            self.assertFalse(is_company_paused(conn, "co-a"))
            self.assertEqual(paused_company_ids(conn, ["co-a", "co-b"]), set())

        # Malformed latest audit row fails closed as paused.
        with self.store.engine.begin() as conn:
            conn.execute(
                m.audit.insert().values(
                    id="zzz-corrupt",
                    entity_id="co-a",
                    action=COMPANY_AUTOMATION_PAUSE_ACTION,
                    payload={"paused": "not-a-bool"},
                    timestamp=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                )
            )
        with self.store.engine.connect() as conn:
            self.assertTrue(is_company_paused(conn, "co-a"))
            self.assertEqual(company_pause_state(conn, "co-a")["reason"], "COMPANY_PAUSE_STATE_INVALID")
            self.assertEqual(paused_company_ids(conn, ["co-a", "co-b"]), {"co-a"})

    def test_monitoring_skips_all_sources_for_paused_company_and_preserves_state(self):
        src_a1 = _seed_company_source(
            self.store, "src-a1", "co-a", "acme.example", career_url="https://acme.example/careers",
            endpoint="https://acme.example/jobs.json",
        )
        src_a2 = _seed_company_source(
            self.store, "src-a2", "co-a", "acme.example", provider="rss", strategy="RSS",
            career_url="https://acme.example/team", endpoint="https://acme.example/feed.xml",
        )
        src_b1 = _seed_company_source(
            self.store, "src-b1", "co-b", "beta.example", career_url="https://beta.example/careers",
            endpoint="https://beta.example/jobs.json",
        )
        with self.store.engine.begin() as conn:
            self.store._audit(conn, "profile-1", "COMPANY_SOURCE_ENROLLED", {"company_id": "co-a"})
        for src in (src_a1, src_a2, src_b1):
            configure_monitoring(self.store, src["id"], source_version(src), 0, 3600)

        with self.store.engine.connect() as conn:
            before_a1 = dict(conn.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == "src-a1")).mappings().one())

        pause_company(self.store, "co-a", reason="Pause Acme")
        result = schedule_company_sources(self.store, at=datetime.now(timezone.utc) + timedelta(hours=2))
        scheduled_ids = {item["source_id"] for item in result["scheduled"]}
        skipped_by_source = {item["source_id"]: item["reason"] for item in result["skipped"]}

        self.assertEqual(scheduled_ids, {"src-b1"})
        self.assertEqual(skipped_by_source["src-a1"], COMPANY_PAUSED_CODE)
        self.assertEqual(skipped_by_source["src-a2"], COMPANY_PAUSED_CODE)

        # Monitor state is untouched while paused.
        with self.store.engine.connect() as conn:
            after_a1 = dict(conn.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == "src-a1")).mappings().one())
        self.assertEqual(after_a1["status"], before_a1["status"])
        self.assertEqual(after_a1["next_due"], before_a1["next_due"])
        self.assertEqual(after_a1["failure_count"], before_a1["failure_count"])
        self.assertEqual(after_a1["enabled"], before_a1["enabled"])

        # Manual queue entrypoints also fail closed with COMPANY_PAUSED.
        with self.assertRaisesRegex(ValueError, COMPANY_PAUSED_CODE):
            queue_refresh(self.store, "src-a1", "profile-1")
        with self.assertRaisesRegex(ValueError, COMPANY_PAUSED_CODE):
            queue_verify(self.store, "src-a1", "profile-1", source_version(src_a1), 1, "req-verify-paused")
        with self.assertRaisesRegex(ValueError, COMPANY_PAUSED_CODE):
            queue_rediscovery(self.store, "src-a1", "profile-1", source_version(src_a1), 1, "req-redisc-paused")

        # Resume restores scheduling cleanly for both sources of co-a.
        resume_company(self.store, "co-a")
        resumed_result = schedule_company_sources(self.store, at=datetime.now(timezone.utc) + timedelta(hours=2))
        self.assertEqual({item["source_id"] for item in resumed_result["scheduled"]}, {"src-a1", "src-a2"})

    def test_in_flight_monitoring_authorize_rejects_paused_company(self):
        src_a = _seed_company_source(self.store, "src-auth-a", "co-a", "acme.example")
        configure_monitoring(self.store, src_a["id"], source_version(src_a), 0, 3600)
        enqueued = queue_refresh(self.store, src_a["id"], "profile-1")
        op_id = enqueued["operation_id"]
        lease = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        with self.store.engine.begin() as conn:
            conn.execute(update(m.operations).where(m.operations.c.id == op_id).values(
                state="RUNNING", attempt_count=1, lease_expires_at=lease))
            op = dict(conn.execute(select(m.operations).where(m.operations.c.id == op_id)).mappings().one())
        pause_company(self.store, "co-a")
        with self.store.engine.connect() as conn:
            with self.assertRaisesRegex(ValueError, COMPANY_PAUSED_CODE):
                monitoring_authorize(conn, op)

    def test_discovery_and_queue_pause_gates_respect_company_pause(self):
        _seed_job_and_app(self.store, "co-a", "job-a", "app-a")
        _seed_job_and_app(self.store, "co-b", "job-b", "app-b")
        with self.store.engine.begin() as conn:
            conn.execute(
                m.job_sources.insert().values(
                    id="js-a",
                    provider="greenhouse",
                    tenant="acme",
                    name="Acme Greenhouse",
                    enabled=True,
                    strategy="API",
                    capabilities={},
                    poll_interval=3600,
                    concurrency=1,
                    request_timeout=10,
                    rate_limit=30,
                    jitter_seconds=0,
                    health_status="HEALTHY",
                )
            )
            conn.execute(
                m.company_sources.insert().values(
                    id="cs-board-a",
                    company_id="co-a",
                    provider="greenhouse",
                    tenant="acme",
                    endpoint="https://boards-api.greenhouse.io/v1/boards/acme/jobs",
                    discovered_automatically=True,
                    origin="AUTO_DISCOVERED",
                    ats_tenant_id=None,
                    career_url="https://acme.example/careers",
                    search_url=None,
                    feed_url=None,
                    public_api_url=None,
                    collection_strategy="API",
                    confidence=0.95,
                    enabled=True,
                    priority="NORMAL",
                    last_validation=None,
                    last_success=None,
                    collector_source_id="js-a",
                )
            )

        pause_company(self.store, "co-a")

        with self.store.engine.connect() as conn:
            self.assertEqual(
                discovery_pause_reason(self.store, conn, "DISCOVER", "profile-1", {"company_id": "co-a"}),
                COMPANY_PAUSED_CODE,
            )
            self.assertEqual(
                discovery_pause_reason(self.store, conn, "DISCOVER", "profile-1", {"source_id": "js-a"}),
                COMPANY_PAUSED_CODE,
            )
            self.assertIsNone(
                discovery_pause_reason(self.store, conn, "DISCOVER", "profile-1", {"company_id": "co-b"}),
            )
            self.assertEqual(
                queue_pause_reason(self.store, conn, "AI_EVALUATE_QUEUED", "profile-1", {"job_id": "job-a"}),
                COMPANY_PAUSED_CODE,
            )
            self.assertEqual(
                queue_pause_reason(self.store, conn, "PREPARE", "profile-1", {"application_id": "app-a"}),
                COMPANY_PAUSED_CODE,
            )
            self.assertIsNone(
                queue_pause_reason(self.store, conn, "AI_EVALUATE_QUEUED", "profile-1", {"job_id": "job-b"}),
            )
            rows = [
                {"id": "op-a-job", "kind": "AI_EVALUATE_QUEUED", "entity_id": "profile-1", "params": {"job_id": "job-a"}},
                {"id": "op-a-app", "kind": "PREPARE", "entity_id": "profile-1", "params": {"application_id": "app-a"}},
                {"id": "op-b-job", "kind": "AI_EVALUATE_QUEUED", "entity_id": "profile-1", "params": {"job_id": "job-b"}},
            ]
            self.assertEqual([r["id"] for r in filter_paused_queue_rows(conn, rows)], ["op-b-job"])

        resume_company(self.store, "co-a")
        with self.store.engine.connect() as conn:
            self.assertIsNone(
                discovery_pause_reason(self.store, conn, "DISCOVER", "profile-1", {"source_id": "js-a"}),
            )
            self.assertEqual([r["id"] for r in filter_paused_queue_rows(conn, rows)], ["op-a-job", "op-a-app", "op-b-job"])

    def test_fixture_monitoring_skips_paused_company_and_releases_paused_pointer(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(f"sqlite:///{Path(tmp) / 'fixture.db'}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                _seed_profile(store, "profile-1")
                _seed_company(store, "co-fix", "Fixture Co", "localhost")
                origin = "http://127.0.0.1:18080"
                src = _seed_company_source(
                    store, "src-fix", "co-fix", "127.0.0.1:18080",
                    provider="mock-ats", strategy="FIXTURE", tenant="fixture-co",
                    career_url=f"{origin}/ats/fixture-co",
                    endpoint=f"{origin}/ats/fixture-co/jobs",
                )
                due = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                with store.engine.begin() as conn:
                    store._audit(conn, "profile-1", "COMPANY_SOURCE_ENROLLED", {"company_id": "co-fix"})
                from services.company_discovery.fixture_monitoring import configure_fixture_monitoring
                configure_fixture_monitoring(store, origin, "profile-1", src["id"], source_version(src), 0, 300)
                with store.engine.begin() as conn:
                    conn.execute(update(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == src["id"]).values(next_due=due))

                pause_company(store, "co-fix")
                skipped = schedule_fixture_sources(store, origin, at=datetime.now(timezone.utc))
                self.assertEqual(skipped["scheduled"], [])
                self.assertEqual(skipped["skipped"], [
                    {"source_id": "src-fix", "company_id": "co-fix", "reason": COMPANY_PAUSED_CODE},
                ])

                # Simulate a previously scheduled op that ended BLOCKED with COMPANY_PAUSED.
                with store.engine.begin() as conn:
                    op_id = enqueue_operation(
                        store, "COMPANY_DISCOVER", src["id"],
                        {"fixture_monitoring": MARKER, "fixture_source_id": src["id"], "fetch_mode": "FIXTURE", "fixture_origin": origin},
                        connection=conn,
                    )
                    conn.execute(update(m.operations).where(m.operations.c.id == op_id).values(
                        state="BLOCKED", error=COMPANY_PAUSED_CODE))
                    conn.execute(update(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == src["id"]).values(
                            status="SCHEDULED", operation_id=op_id, failure_count=0))
                    op = dict(conn.execute(select(m.operations).where(m.operations.c.id == op_id)).mappings().one())

                with store.engine.connect() as conn:
                    with self.assertRaisesRegex(ValueError, COMPANY_PAUSED_CODE):
                        fixture_authorize(conn, origin, op)

                resume_company(store, "co-fix")
                resumed = schedule_fixture_sources(store, origin, at=datetime.now(timezone.utc))
                self.assertEqual(len(resumed["scheduled"]), 1)
                self.assertNotEqual(resumed["scheduled"][0]["operation_id"], op_id)
                with store.engine.connect() as conn:
                    monitor = dict(conn.execute(select(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == src["id"])).mappings().one())
                self.assertEqual(monitor["failure_count"], 0)
                self.assertEqual(monitor["status"], "SCHEDULED")
            finally:
                store.engine.dispose()

    def test_real_ai_evaluate_queued_batch_is_gated_by_company_pause(self):
        _seed_job_and_app(self.store, "co-a", "job-ai-a", "app-ai-a")
        _seed_job_and_app(self.store, "co-b", "job-ai-b", "app-ai-b")
        with self.store.engine.begin() as conn:
            # Real AI_EVALUATE_QUEUED params contain no company/job/application id.
            op_a = enqueue_operation(
                self.store,
                "AI_EVALUATE_QUEUED",
                "profile-1",
                {"profile_id": "profile-1", "request_id": "req-ai-batch-a-0001", "snapshot_digest": "a" * 64},
                connection=conn,
            )
            conn.execute(
                m.ai_evaluation_batches.insert().values(
                    id=op_a,
                    profile_id="profile-1",
                    snapshot={"job_ids": ["job-ai-a"]},
                    candidate_states={"job-ai-a": {"state": "PENDING"}},
                    created_at=now(),
                )
            )
            op_b = enqueue_operation(
                self.store,
                "AI_EVALUATE_QUEUED",
                "profile-1",
                {"profile_id": "profile-1", "request_id": "req-ai-batch-b-0001", "snapshot_digest": "b" * 64},
                connection=conn,
            )
            conn.execute(
                m.ai_evaluation_batches.insert().values(
                    id=op_b,
                    profile_id="profile-1",
                    snapshot={"job_ids": ["job-ai-b"]},
                    candidate_states={"job-ai-b": {"state": "PENDING"}},
                    created_at=now(),
                )
            )

        pause_company(self.store, "co-a")

        from workers.operations import claim
        with self.store.engine.connect() as conn:
            self.assertEqual(
                queue_pause_reason(
                    self.store, conn, "AI_EVALUATE_QUEUED", "profile-1",
                    {"profile_id": "profile-1", "request_id": "req-ai-batch-a-0001", "snapshot_digest": "a" * 64},
                    operation_id=op_a,
                ),
                COMPANY_PAUSED_CODE,
            )
            rows = [
                {"id": op_a, "kind": "AI_EVALUATE_QUEUED", "entity_id": "profile-1",
                 "params": {"profile_id": "profile-1", "request_id": "req-ai-batch-a-0001", "snapshot_digest": "a" * 64}},
                {"id": op_b, "kind": "AI_EVALUATE_QUEUED", "entity_id": "profile-1",
                 "params": {"profile_id": "profile-1", "request_id": "req-ai-batch-b-0001", "snapshot_digest": "b" * 64}},
            ]
            self.assertEqual([r["id"] for r in filter_paused_queue_rows(conn, rows)], [op_b])

        self.assertIsNone(claim(self.store, op_a))
        with self.store.engine.connect() as conn:
            row_a = dict(conn.execute(select(m.operations).where(m.operations.c.id == op_a)).mappings().one())
        self.assertEqual(row_a["state"], "QUEUED")

        resume_company(self.store, "co-a")
        claimed_a = claim(self.store, op_a)
        self.assertIsNotNone(claimed_a)
        self.assertEqual(claimed_a["state"], "RUNNING")

    def test_generic_company_discover_is_gated_on_enqueue_claim_and_execute(self):
        import os
        from unittest.mock import patch
        from services.company_discovery.triggers import queue_company_discovery
        from workers.operations import claim
        from workers.tasks import execute_operation

        candidate = {"company_name": "Acme Systems", "company_website": "https://acme.example"}
        queued = queue_company_discovery(self.store, candidate, "USER_ADDED_COMPANY", profile_id="profile-1", public=True)
        self.assertEqual(queued["status"], "QUEUED")
        op_id = queued["operation_id"]

        pause_company(self.store, queued["company_id"])

        with self.assertRaisesRegex(ValueError, COMPANY_PAUSED_CODE):
            queue_company_discovery(self.store, candidate, "USER_ADDED_COMPANY", profile_id="profile-1", public=True)

        self.assertIsNone(claim(self.store, op_id))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL"}):
            outcome = execute_operation(op_id)
        self.assertEqual(outcome["status"], "PAUSED")
        self.assertEqual(outcome["error"], COMPANY_PAUSED_CODE)

        resume_company(self.store, queued["company_id"])
        claimed = claim(self.store, op_id)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["state"], "RUNNING")

    def test_fixture_monitoring_mid_run_pause_requeues_without_dead_lettering(self):
        import os
        from unittest.mock import patch
        from services.company_discovery.fixture_monitoring import configure_fixture_monitoring
        from workers.tasks import execute_operation

        with tempfile.TemporaryDirectory() as tmp:
            db_url = f"sqlite:///{Path(tmp) / 'fixture-mid.db'}"
            store = Store(db_url)
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                _seed_profile(store, "profile-1")
                _seed_company(store, "co-fix", "Fixture Co", "localhost")
                origin = "http://127.0.0.1:18080"
                src = _seed_company_source(
                    store, "src-fix", "co-fix", "127.0.0.1:18080",
                    provider="mock-ats", strategy="FIXTURE", tenant="fixture-co",
                    career_url=f"{origin}/ats/fixture-co",
                    endpoint=f"{origin}/ats/fixture-co/jobs",
                )
                due = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                with store.engine.begin() as conn:
                    store._audit(conn, "profile-1", "COMPANY_SOURCE_ENROLLED", {"company_id": "co-fix"})
                configure_fixture_monitoring(store, origin, "profile-1", src["id"], source_version(src), 0, 300)
                with store.engine.begin() as conn:
                    conn.execute(update(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == src["id"]).values(next_due=due))

                scheduled = schedule_fixture_sources(store, origin, at=datetime.now(timezone.utc))
                op_id = scheduled["scheduled"][0]["operation_id"]

                # Simulate pause happening mid-run inside refresh_fixture_source.
                def _pause_and_raise(st, orig, op, check=lambda: None):
                    pause_company(st, "co-fix")
                    raise ValueError(COMPANY_PAUSED_CODE)

                with patch.dict(os.environ, {
                    "MJOBS_DATABASE_URL": db_url,
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                    "MJOBS_MOCK_BASE_URL": origin,
                }):
                    with patch(
                        "services.company_discovery.fixture_monitoring.refresh_fixture_source",
                        side_effect=_pause_and_raise,
                    ):
                        outcome = execute_operation(op_id)

                with store.engine.connect() as conn:
                    op_row = dict(conn.execute(select(m.operations).where(m.operations.c.id == op_id)).mappings().one())
                self.assertEqual(op_row["state"], "QUEUED", outcome)
                self.assertEqual(op_row["error"], COMPANY_PAUSED_CODE)

                # While paused, pre-claim holds the op QUEUED.
                with patch.dict(os.environ, {
                    "MJOBS_DATABASE_URL": db_url,
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                    "MJOBS_MOCK_BASE_URL": origin,
                }):
                    paused_outcome = execute_operation(op_id)
                self.assertEqual(paused_outcome["status"], "PAUSED")
                self.assertEqual(paused_outcome["error"], COMPANY_PAUSED_CODE)

                # After resume, monitor is not BLOCKED and failure_count remains 0.
                resume_company(store, "co-fix")
                with store.engine.connect() as conn:
                    monitor = dict(conn.execute(select(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == src["id"])).mappings().one())
                self.assertNotEqual(monitor["status"], "BLOCKED")
                self.assertEqual(monitor["failure_count"], 0)
            finally:
                store.engine.dispose()

    def test_application_operations_are_company_gated(self):
        import os
        from unittest.mock import patch
        from workers.operations import claim
        from workers.tasks import _paused_application_operation, execute_operation

        _seed_job_and_app(self.store, "co-a", "job-app-a", "app-gate-a")
        op_ids = {}
        with self.store.engine.begin() as conn:
            for kind in ("APPLY_MOCK", "APPLICATION_DRY_RUN", "APPLICATION_FORM_REVIEW"):
                op_ids[kind] = enqueue_operation(
                    self.store,
                    kind,
                    "app-gate-a",
                    {"profile_id": "profile-1", "application_id": "app-gate-a", "request_id": f"req-{kind.lower()}"},
                    connection=conn,
                )

        pause_company(self.store, "co-a")
        for kind, op_id in op_ids.items():
            with self.subTest(kind=kind):
                self.assertEqual(_paused_application_operation(self.store, op_id), COMPANY_PAUSED_CODE)
                self.assertIsNone(claim(self.store, op_id))
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL"}):
                    outcome = execute_operation(op_id)
                self.assertEqual(outcome["status"], "PAUSED")
                self.assertEqual(outcome["error"], COMPANY_PAUSED_CODE)

        resume_company(self.store, "co-a")
        for kind, op_id in op_ids.items():
            with self.subTest(resumed_kind=kind):
                self.assertIsNone(_paused_application_operation(self.store, op_id))
                claimed = claim(self.store, op_id)
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed["state"], "RUNNING")
                # Release the concurrency-1 application slot before claiming the next kind.
                with self.store.engine.begin() as conn:
                    conn.execute(update(m.operations).where(m.operations.c.id == op_id).values(
                        state="COMPLETED", lease_expires_at=None, completed_at=now()))

    def test_ai_evaluate_mid_run_pause_stops_before_provider_call(self):
        from unittest.mock import patch
        from services.ai.durable_evaluation import EVALUATOR_VERSION, _digest, evaluate_for_operation
        from services.automation.queue_pause import QueuePaused

        _seed_job_and_app(self.store, "co-a", "job-ai-mid-a", "app-ai-mid-a")
        snapshot = {
            "evaluator_version": EVALUATOR_VERSION,
            "configuration": {},
            "job_ids": ["job-ai-mid-a"],
            "candidates": [{
                "job_id": "job-ai-mid-a",
                "title": "Backend Engineer",
                "company": "Alpha",
                "location": "Remote",
                "description": "Python services",
            }],
        }
        params = {
            "profile_id": "profile-1",
            "request_id": "req-ai-mid-pause-0001",
            "snapshot_digest": _digest(snapshot),
        }
        with self.store.engine.begin() as conn:
            op_id = enqueue_operation(
                self.store, "AI_EVALUATE_QUEUED", "profile-1", params, connection=conn,
            )
            conn.execute(
                m.ai_evaluation_batches.insert().values(
                    id=op_id,
                    profile_id="profile-1",
                    snapshot=snapshot,
                    candidate_states={"job-ai-mid-a": {"state": "PENDING"}},
                    created_at=now(),
                )
            )
            operation = dict(conn.execute(
                select(m.operations).where(m.operations.c.id == op_id)
            ).mappings().one())

        pause_company(self.store, "co-a")

        class _Check:
            def remaining_seconds(self):
                return 60.0

        def _forbid_provider(*_args, **_kwargs):
            raise AssertionError("AI provider must not be called for a paused company batch")

        with (
            patch("services.ai.provider_credentials.bound_provider_factory", return_value=_forbid_provider),
            patch("services.ai.durable_evaluation.AITaskConfiguration.from_mapping", return_value=object()),
            patch("services.ai.durable_evaluation.AITaskRouter") as router_cls,
        ):
            with self.assertRaises(QueuePaused) as ctx:
                evaluate_for_operation(self.store, operation, _Check())
            self.assertEqual(ctx.exception.code, COMPANY_PAUSED_CODE)
            router_cls.return_value.evaluate.assert_not_called()
            router_cls.return_value.execute.assert_not_called()

    def test_company_source_refresh_gated_on_pause_and_requeued_on_resume(self):
        import os
        from unittest.mock import patch
        from services.company_discovery.public_client import PublicFetchError
        from workers.operations import claim
        from workers.tasks import _paused_discovery_operation, execute_operation

        _seed_company_source(self.store, "src-refresh-gate", "co-a", "https://alpha.example/careers")
        params = {"source_id": "src-refresh-gate", "monitoring_revision": 1, "profile_ids": ["profile-1"]}
        with self.store.engine.begin() as conn:
            op_id = enqueue_operation(
                self.store, "COMPANY_SOURCE_REFRESH", "src-refresh-gate", params, connection=conn,
            )

        pause_company(self.store, "co-a")
        with self.store.engine.connect() as conn:
            self.assertEqual(
                discovery_pause_reason(
                    self.store, conn, "COMPANY_SOURCE_REFRESH", "src-refresh-gate", params,
                ),
                COMPANY_PAUSED_CODE,
            )
        self.assertEqual(_paused_discovery_operation(self.store, op_id), COMPANY_PAUSED_CODE)
        self.assertIsNone(claim(self.store, op_id))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL"}):
            paused_outcome = execute_operation(op_id)
        self.assertEqual(paused_outcome["status"], "PAUSED")
        self.assertEqual(paused_outcome["error"], COMPANY_PAUSED_CODE)
        with self.store.engine.connect() as conn:
            op_row = dict(conn.execute(select(m.operations).where(m.operations.c.id == op_id)).mappings().one())
        self.assertEqual(op_row["state"], "QUEUED")
        self.assertEqual(op_row["attempt_count"], 0)

        resume_company(self.store, "co-a")
        self.assertIsNone(_paused_discovery_operation(self.store, op_id))

        def _pause_and_raise(*_args, **_kwargs):
            pause_company(self.store, "co-a")
            raise PublicFetchError(COMPANY_PAUSED_CODE)

        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL"}):
            with patch(
                "services.company_discovery.monitoring.refresh_company_source",
                side_effect=_pause_and_raise,
            ):
                mid_run_outcome = execute_operation(op_id)
        self.assertEqual(mid_run_outcome["status"], "PAUSED")
        self.assertEqual(mid_run_outcome["error_category"], COMPANY_PAUSED_CODE)

        with self.store.engine.connect() as conn:
            op_row = dict(conn.execute(select(m.operations).where(m.operations.c.id == op_id)).mappings().one())
            audit_actions = list(conn.execute(
                select(m.audit.c.action).where(m.audit.c.entity_id == op_id)
            ).scalars())
        self.assertEqual(op_row["state"], "QUEUED")
        self.assertEqual(op_row["error"], COMPANY_PAUSED_CODE)
        self.assertIn("COMPANY_SOURCE_REFRESH_PAUSED", audit_actions)

        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL"}):
            still_paused = execute_operation(op_id)
        self.assertEqual(still_paused["status"], "PAUSED")
        self.assertEqual(still_paused["error"], COMPANY_PAUSED_CODE)

        resume_company(self.store, "co-a")
        self.assertIsNone(_paused_discovery_operation(self.store, op_id))
        claimed = claim(self.store, op_id)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["state"], "RUNNING")

    def test_discover_rescore_is_company_gated_before_claim_and_mid_run(self):
        import os
        from unittest.mock import patch
        from workers.operations import claim
        from workers.tasks import (
            _paused_discovery_operation, execute_operation,
        )

        profile_version = self.store.profile("profile-1")["version"]
        params = {
            "profile_version": profile_version, "rescore_only": True,
            "request_id": "company-auto-rescore-154", "company_id": "co-a",
        }
        op_id = enqueue_operation(self.store, "DISCOVER", "profile-1", params)
        pause_company(self.store, "co-a")
        self.assertEqual(_paused_discovery_operation(self.store, op_id), COMPANY_PAUSED_CODE)
        self.assertIsNone(claim(self.store, op_id))
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL",
        }):
            outcome = execute_operation(op_id)
        self.assertEqual((outcome["status"], outcome["error"]), ("PAUSED", COMPANY_PAUSED_CODE))
        with self.store.engine.connect() as conn:
            row = conn.execute(select(m.operations).where(
                m.operations.c.id == op_id,
            )).mappings().one()
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 0))

        resume_company(self.store, "co-a")

        def pause_then_check(store, profile_id, *args, **kwargs):
            pause_company(store, "co-a")
            check = kwargs.get("check")
            if check is not None:
                check()
            raise AssertionError("DISCOVER continued after a mid-run company pause")

        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL",
        }):
            with patch("workers.tasks.recalculate", side_effect=pause_then_check):
                paused = execute_operation(op_id)
        self.assertEqual((paused["status"], paused["error_category"]),
                         ("PAUSED", COMPANY_PAUSED_CODE))
        with self.store.engine.connect() as conn:
            row = conn.execute(select(m.operations).where(
                m.operations.c.id == op_id,
            )).mappings().one()
            audits = list(conn.execute(
                select(m.audit.c.action).where(m.audit.c.entity_id == op_id)
            ).scalars())
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", COMPANY_PAUSED_CODE, 1))
        self.assertIn("DISCOVER_PAUSED_AFTER_FAILURE", audits)

        resume_company(self.store, "co-a")
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "PERSONAL",
        }):
            with patch("workers.tasks.recalculate", return_value=None):
                completed = execute_operation(op_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)


if __name__ == "__main__":
    unittest.main()
