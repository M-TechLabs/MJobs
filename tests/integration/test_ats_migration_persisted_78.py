"""Issue #78 / MJ-REQ-077: persisted ATS migration detection and restart behavior."""
import unittest
from unittest.mock import patch

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.ats_detection.detector import detect_ats
from services.company_discovery.ats_migration import (
    approve_ats_migration,
    classify_ats_migration_detection,
    list_pending_ats_migration_proposals,
    propose_ats_migration_from_detection,
    read_ats_migration_proposal,
    record_ats_migration_review,
    source_version,
    validate_ats_migration_configuration,
)
from services.company_discovery.monitoring import configure_monitoring
from services.company_discovery.sources import (
    set_company_source_pin,
    set_company_source_watch,
)
from services.discovery.sources.collect import collect_source
from services.discovery.sources.lever import Lever
from workers.dispatch import enqueue_operation
from workers.operations import claim
import tests.integration.test_source_rediscovery_reenrollment_authority_57 as source_failure


LEVER_CAREERS_HTML = (
    '<a href="https://jobs.lever.co/example">Open jobs</a>'
)
AMBIGUOUS_LEVER_HTML = (
    '<a href="https://jobs.lever.co/one">One</a>'
    '<a href="https://jobs.lever.co/two">Two</a>'
)
WORKDAY_CAREERS_HTML = (
    '<iframe src="https://acme.wd5.myworkdayjobs.com/en-US/careers"></iframe>'
)
LEVER_JOBS = [
    {
        "id": "00000000-0000-0000-0000-000000000201",
        "text": "Senior Infrastructure Engineer",
        "description": "<p>Distributed Go infrastructure role. Full-time.</p>",
        "categories": {
            "location": "Remote, United States",
            "commitment": "Full-time",
        },
        "workplaceType": "remote",
        "hostedUrl": "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000201",
        "applyUrl": "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000201/apply",
    }
]
class PersistedAtsMigration78Tests(unittest.TestCase):
    _BASE = source_failure.SourceRediscoveryReenrollmentAuthority57Tests
    setUp = _BASE.setUp
    _enroll_bound_source = _BASE._enroll_bound_source
    _page = _BASE._page
    _board = _BASE._board
    _fail = _BASE._fail
    _operations = _BASE._operations
    _operation_row = _BASE._operation_row

    def tearDown(self):
        self.store.engine.dispose()

    def _claim_rediscovery(self):
        self._fail("SOURCE_HTTP_404")
        operations = self._operations()
        self.assertEqual(len(operations), 1, operations)
        operation = operations[0]
        claimed = claim(self.store, operation["id"])
        self.assertIsNotNone(claimed)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        return operation["id"], 1

    def _validate_lever(self, jobs=None, html=LEVER_CAREERS_HTML):
        with patch.object(
            Lever,
            "_get",
            lambda adapter, suffix, params=None: list(
                LEVER_JOBS if jobs is None else jobs
            ),
        ):
            return validate_ats_migration_configuration(
                career_url=self.bound["career_url"],
                html=html,
                provider="lever",
                previous_source=self.bound,
            )

    @staticmethod
    def _history_rows(store):
        with store.engine.connect() as connection:
            return {
                name: {
                    row["id"]: dict(row)
                    for row in connection.execute(
                        select(table).order_by(table.c.id)
                    ).mappings()
                }
                for name, table in (
                    ("jobs", m.jobs),
                    ("postings", m.postings),
                    ("snapshots", m.posting_snapshots),
                    ("routes", m.routes),
                    ("observations", m.source_quality_observations),
                )
            }

    @staticmethod
    def _block_operation(store, operation_id):
        with store.engine.begin() as connection:
            connection.execute(
                update(m.operations)
                .where(m.operations.c.id == operation_id)
                .values(
                    state="BLOCKED",
                    error="COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED",
                    completed_at=now(),
                    lease_expires_at=None,
                )
            )

    def _pending_reviews(self, store, source_id):
        with store.engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(m.audit)
                    .where(
                        m.audit.c.entity_id == source_id,
                        m.audit.c.action == "COMPANY_SOURCE_MIGRATION_REVIEW",
                    )
                    .order_by(m.audit.c.timestamp, m.audit.c.id)
                ).mappings()
                if row["payload"].get("migration_kind") == "ATS_BOARD"
            ]

    def test_ordinary_persisted_ats_migration_is_approved_and_usable_after_restart(self):
        operation_id, attempt = self._claim_rediscovery()
        with self.store.engine.connect() as connection:
            old_source = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == self.bound["id"]
                    )
                ).mappings().one()
            )
        history = self._history_rows(self.store)

        validation = self._validate_lever()
        self.assertEqual(validation["provider"], "lever")
        self.assertEqual(validation["tenant"], "global:example")
        self.assertEqual(
            validation["endpoint"],
            "https://api.lever.co/v0/postings/example",
        )
        self.assertEqual(validation["jobs_enumerated"], 1)
        self.assertTrue(validation["complete_inventory"])
        self.assertEqual(
            validation["validation_evidence"],
            ["ATS_BOARD_INVENTORY_VALIDATED", "REGISTERED_PROVIDER_CONTRACT"],
        )

        recorded = record_ats_migration_review(
            self.store,
            previous_source_id=self.bound["id"],
            validation=validation,
            operation_id=operation_id,
            operation_attempt=attempt,
            detected_evidence=["LINK_URL"],
        )
        self.assertFalse(recorded["replay"])
        proposal_id = recorded["proposal_id"]
        digest = recorded["proposal_digest"]
        payload = recorded["payload"]
        self.assertEqual(payload["migration_kind"], "ATS_BOARD")
        self.assertEqual(payload["proposal_state"], "PENDING")
        self.assertIs(payload["consent_ready"], True)
        self.assertEqual(payload["previous_provider"], "greenhouse")
        self.assertEqual(payload["provider"], "lever")
        self.assertEqual(payload["tenant"], "global:example")
        self.assertEqual(payload["endpoint"], validation["endpoint"])
        self.assertEqual(payload["validated_board"]["inventory_sha256"],
                         validation["inventory_sha256"])

        self.assertEqual(self._history_rows(self.store), history)
        with self.store.engine.connect() as connection:
            sources = list(
                connection.execute(select(m.company_sources)).mappings()
            )
        self.assertEqual(len(sources), 1)
        self.assertTrue(sources[0]["enabled"])

        # Replaying the same detection before or after reopen is idempotent.
        replay = record_ats_migration_review(
            self.store,
            previous_source_id=self.bound["id"],
            validation=validation,
            operation_id=operation_id,
            operation_attempt=attempt,
            detected_evidence=["LINK_URL"],
        )
        self.assertTrue(replay["replay"])
        self.assertEqual(replay["proposal_id"], proposal_id)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        replay_after_reopen = record_ats_migration_review(
            self.store,
            previous_source_id=self.bound["id"],
            validation=validation,
            operation_id=operation_id,
            operation_attempt=attempt,
            detected_evidence=["LINK_URL"],
        )
        self.assertEqual(replay_after_reopen["proposal_id"], proposal_id)
        self.assertEqual(len(self._pending_reviews(self.store, self.bound["id"])), 1)
        inspected = read_ats_migration_proposal(
            self.store, proposal_id, self.bound["id"]
        )
        self.assertEqual(inspected["proposal_digest"], digest)
        self.assertEqual(inspected["source"]["id"], old_source["id"])

        # A running operation cannot be approved until the worker records the
        # review-required terminal state.
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_OPERATION_STALE"):
            approve_ats_migration(
                self.store,
                proposal_id,
                digest,
                expected_source_id=old_source["id"],
                expected_source_version=recorded["payload"]["source_version"],
                operation_id=operation_id,
                operation_attempt=attempt,
                approved=True,
            )
        self._block_operation(self.store, operation_id)
        pending = list_pending_ats_migration_proposals(self.store, 10)
        self.assertEqual(len(pending), 1, pending)
        self.assertEqual(pending[0]["proposal_id"], proposal_id)
        self.assertEqual(pending[0]["proposed_provider"], "lever")
        self.assertEqual(pending[0]["monitoring_revision"], None)
        approval = approve_ats_migration(
            self.store,
            proposal_id,
            digest,
            expected_source_id=old_source["id"],
            expected_source_version=recorded["payload"]["source_version"],
            operation_id=operation_id,
            operation_attempt=attempt,
            approved=True,
        )
        self.assertEqual(approval["approved"], True)
        replacement_id = approval["replacement_source_id"]
        self.assertNotEqual(replacement_id, old_source["id"])

        # Reopen and verify durable configuration and unchanged prior history.
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        history_tables = {
            "jobs": m.jobs,
            "postings": m.postings,
            "snapshots": m.posting_snapshots,
            "routes": m.routes,
            "observations": m.source_quality_observations,
        }
        for table_name, rows in history.items():
            with self.store.engine.connect() as connection:
                table = history_tables[table_name]
                after = {
                    row["id"]: dict(row)
                    for row in connection.execute(
                        select(table).order_by(table.c.id)
                    ).mappings()
                }
            for row_id, row in rows.items():
                self.assertEqual(after.get(row_id), row)
        with self.store.engine.connect() as connection:
            sources = {
                row["id"]: dict(row)
                for row in connection.execute(select(m.company_sources)).mappings()
            }
            tenants = [
                dict(row)
                for row in connection.execute(
                    select(m.company_ats_tenants).where(
                        m.company_ats_tenants.c.company_id == "canonical-employer"
                    )
                ).mappings()
            ]
            collectors = {
                row["id"]: dict(row)
                for row in connection.execute(select(m.job_sources)).mappings()
            }
        self.assertFalse(sources[old_source["id"]]["enabled"])
        replacement = sources[replacement_id]
        self.assertTrue(replacement["enabled"])
        self.assertEqual(replacement["provider"], "lever")
        self.assertEqual(replacement["tenant"], "global:example")
        self.assertEqual(replacement["endpoint"], validation["endpoint"])
        self.assertEqual(replacement["collection_strategy"], "API")
        self.assertEqual(replacement["career_url"], old_source["career_url"])
        self.assertTrue(replacement["discovered_automatically"])
        self.assertEqual(replacement["confidence"], 0.99)
        collector_id = identity("lever", "global:example")
        self.assertEqual(replacement["collector_source_id"], collector_id)
        self.assertEqual(
            {row["provider"] for row in tenants}, {"greenhouse", "lever"}
        )
        lever_tenant = next(row for row in tenants if row["provider"] == "lever")
        self.assertEqual(lever_tenant["tenant_identifier"], "global:example")
        self.assertEqual(lever_tenant["organization_identifier"], "global")
        self.assertEqual(lever_tenant["board_identifier"], "example")
        self.assertFalse(collectors[old_source["collector_source_id"]]["enabled"])
        self.assertTrue(collectors[collector_id]["enabled"])
        self.assertEqual(collectors[collector_id]["strategy"], "API")

        # Replaying approval after restart returns the same persisted result and
        # never creates a second source.
        replayed = approve_ats_migration(
            self.store,
            proposal_id,
            digest,
            expected_source_id=old_source["id"],
            expected_source_version=recorded["payload"]["source_version"],
            operation_id=operation_id,
            operation_attempt=attempt,
            approved=True,
        )
        self.assertEqual(replayed, approval)
        with self.store.engine.connect() as connection:
            rows = list(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == replacement_id
                    )
                ).mappings()
            )
        self.assertEqual(len(rows), 1)

        # The persisted replacement collector imports through the normal bounded
        # collector path after restart while old source history remains intact.
        with patch.object(
            Lever,
            "_get",
            lambda adapter, suffix, params=None: list(LEVER_JOBS),
        ):
            collect_source(self.store, collector_id, "fixture")
        with self.store.engine.connect() as connection:
            jobs = {
                row["id"]: dict(row)
                for row in connection.execute(select(m.jobs)).mappings()
            }
            for row_id, row in history["jobs"].items():
                self.assertEqual(jobs.get(row_id), row)
            self.assertTrue(
                any(
                    row["requisition"]
                    == "00000000-0000-0000-0000-000000000201"
                    for row in jobs.values()
                )
            )

    def test_ambiguous_or_invalid_ats_migration_validation_creates_no_proposal_after_restart(self):
        history = self._history_rows(self.store)
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_TENANT_AMBIGUOUS"):
            self._validate_lever(html=AMBIGUOUS_LEVER_HTML)
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_VALIDATION_FAILED"):
            self._validate_lever(jobs=[{"invalid": "provider payload"}])
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_PROVIDER_UNSUPPORTED"):
            validate_ats_migration_configuration(
                career_url=self.bound["career_url"],
                html=WORKDAY_CAREERS_HTML,
                provider="workday",
                previous_source=self.bound,
            )
        ambiguous = detect_ats(
            self.bound["career_url"],
            '<div data-ats-provider="greenhouse"></div>'
            '<div data-ats-provider="lever"></div>',
        )
        self.assertEqual(
            classify_ats_migration_detection(ambiguous, self.bound)["outcome"],
            "AMBIGUOUS",
        )
        unsupported = detect_ats(
            self.bound["career_url"],
            WORKDAY_CAREERS_HTML,
        )
        self.assertEqual(
            classify_ats_migration_detection(unsupported, self.bound)["outcome"],
            "UNSUPPORTED_REVIEW_ONLY",
        )
        self.assertEqual(self._pending_reviews(self.store, self.bound["id"]), [])
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self._history_rows(self.store), history)
        self.assertEqual(self._pending_reviews(self.store, self.bound["id"]), [])
        with self.store.engine.connect() as connection:
            self.assertEqual(
                len(list(connection.execute(select(m.company_sources)).mappings())),
                1,
            )

    def test_conflicting_pending_migration_and_stale_approval_fail_closed_after_restart(self):
        operation_id, attempt = self._claim_rediscovery()
        validation = self._validate_lever()
        recorded = record_ats_migration_review(
            self.store,
            previous_source_id=self.bound["id"],
            validation=validation,
            operation_id=operation_id,
            operation_attempt=attempt,
        )
        proposal_id = recorded["proposal_id"]
        digest = recorded["proposal_digest"]
        self.store.engine.dispose()
        self.store = Store(self.store.url)

        other_jobs = [
            {
                **LEVER_JOBS[0],
                "hostedUrl": "https://jobs.lever.co/other/00000000-0000-0000-0000-000000000201",
                "applyUrl": "https://jobs.lever.co/other/00000000-0000-0000-0000-000000000201/apply",
            }
        ]
        with patch.object(
            Lever,
            "_get",
            lambda adapter, suffix, params=None: list(other_jobs),
        ):
            other = validate_ats_migration_configuration(
                career_url=self.bound["career_url"],
                html='<a href="https://jobs.lever.co/other">Other</a>',
                provider="lever",
                previous_source=self.bound,
            )
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_REVIEW_CONFLICT"):
            record_ats_migration_review(
                self.store,
                previous_source_id=self.bound["id"],
                validation=other,
                operation_id=operation_id,
                operation_attempt=attempt,
            )
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_OPERATION_STALE"):
            approve_ats_migration(
                self.store,
                proposal_id,
                digest,
                expected_source_id=self.bound["id"],
                expected_source_version=recorded["payload"]["source_version"],
                operation_id=operation_id,
                operation_attempt=attempt,
                approved=True,
            )
        self._block_operation(self.store, operation_id)
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_SOURCE_STALE"):
            approve_ats_migration(
                self.store,
                proposal_id,
                digest,
                expected_source_id=self.bound["id"],
                expected_source_version="0" * 64,
                operation_id=operation_id,
                operation_attempt=attempt,
                approved=True,
            )
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_RECEIPT_INVALID"):
            approve_ats_migration(
                self.store,
                proposal_id,
                "0" * 64,
                expected_source_id=self.bound["id"],
                expected_source_version=recorded["payload"]["source_version"],
                operation_id=operation_id,
                operation_attempt=attempt,
                approved=True,
            )
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_APPROVAL_REQUIRED"):
            approve_ats_migration(
                self.store,
                proposal_id,
                digest,
                expected_source_id=self.bound["id"],
                expected_source_version=recorded["payload"]["source_version"],
                operation_id=operation_id,
                operation_attempt=attempt,
                approved=False,
            )
        with self.store.engine.connect() as connection:
            self.assertEqual(
                len(
                    list(
                        connection.execute(
                            select(m.company_sources)
                        ).mappings()
                    )
                ),
                1,
            )
            self.assertEqual(
                [
                    row["action"]
                    for row in connection.execute(
                        select(m.audit).where(
                            m.audit.c.action == "COMPANY_SOURCE_MIGRATION_APPROVED"
                        )
                    ).mappings()
                ],
                [],
            )

    def test_monitored_policy_transfers_with_persisted_migration_after_restart(self):
        configure_monitoring(
            self.store,
            self.bound["id"],
            source_version(self.bound),
            0,
            3600,
            rate_limit=45,
            request_timeout=7,
            concurrency=2,
        )
        profile = self.store.profile("fixture")
        operation_id = enqueue_operation(
            self.store,
            "COMPANY_DISCOVER",
            "canonical-employer",
            {
                "candidate": {
                    "company_name": "Example Systems",
                    "company_website": self.bound["career_url"],
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "KNOWN_SOURCE_BROKEN",
                "profile_id": "fixture",
                "profile_version": profile["version"],
                "monitoring_source_id": self.bound["id"],
                "monitoring_revision": 1,
                "request_id": "monitored-ats-migration-78",
            },
        )
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_source_monitoring)
                .where(
                    m.company_source_monitoring.c.source_id == self.bound["id"]
                )
                .values(rediscovery_operation_id=operation_id)
            )
        claimed = claim(self.store, operation_id)
        self.assertIsNotNone(claimed)
        attempt = claimed["attempt_count"]
        validation = self._validate_lever()
        history = self._history_rows(self.store)
        recorded = record_ats_migration_review(
            self.store,
            previous_source_id=self.bound["id"],
            validation=validation,
            operation_id=operation_id,
        )
        self.assertEqual(recorded["payload"]["monitoring_revision"], 1)
        self.assertEqual(
            recorded["payload"]["monitoring_operation_attempt"], attempt
        )
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self._block_operation(self.store, operation_id)
        approval = approve_ats_migration(
            self.store,
            recorded["proposal_id"],
            recorded["proposal_digest"],
            expected_source_id=self.bound["id"],
            expected_source_version=recorded["payload"]["source_version"],
            operation_id=operation_id,
            operation_attempt=attempt,
            monitoring_revision=1,
            approved=True,
        )
        self.assertEqual(approval["monitoring_revision"], 1)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        with self.store.engine.connect() as connection:
            monitors = {
                row["source_id"]: dict(row)
                for row in connection.execute(
                    select(m.company_source_monitoring)
                ).mappings()
            }
            replacement = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == approval["replacement_source_id"]
                    )
                ).mappings().one()
            )
            self.assertEqual(self._history_rows(self.store), history)
        self.assertFalse(monitors[self.bound["id"]]["enabled"])
        self.assertEqual(
            monitors[self.bound["id"]]["last_error"], "MONITOR_SOURCE_REPLACED"
        )
        self.assertTrue(monitors[approval["replacement_source_id"]]["enabled"])
        replacement_monitor = monitors[approval["replacement_source_id"]]
        self.assertEqual(replacement_monitor["rate_limit"], 45)
        self.assertEqual(replacement_monitor["request_timeout"], 7)
        self.assertEqual(replacement_monitor["concurrency"], 2)
        self.assertEqual(replacement_monitor["poll_interval"], 3600)
        self.assertEqual(
            replacement_monitor["source_snapshot"],
            {
                key: replacement[key]
                for key in (
                    "company_id",
                    "provider",
                    "tenant",
                    "endpoint",
                    "career_url",
                    "collection_strategy",
                    "collector_source_id",
                )
            },
        )

    def test_detected_replacement_requires_explicit_revalidation_before_switching_identity(self):
        operation_id, attempt = self._claim_rediscovery()
        with self.store.engine.connect() as connection:
            previous = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == self.bound["id"]
                    )
                ).mappings().one()
            )
        history = self._history_rows(self.store)

        detected = detect_ats(self.bound["career_url"], LEVER_CAREERS_HTML)
        self.assertEqual((detected.status, detected.provider), ("MATCH", "lever"))
        with patch.object(
            Lever,
            "_get",
            lambda adapter, suffix, params=None: list(LEVER_JOBS),
        ):
            pending = propose_ats_migration_from_detection(
                self.store,
                previous_source_id=previous["id"],
                detected=detected,
                career_url=self.bound["career_url"],
                html=LEVER_CAREERS_HTML,
                operation_id=operation_id,
                detected_evidence=["ATS_PAGE_EVIDENCE"],
            )
        self.assertEqual(pending["outcome"], "REVIEW_REQUIRED")
        self.assertTrue(previous["enabled"])
        self.assertEqual(len(self._pending_reviews(self.store, previous["id"])), 1)
        self.assertEqual(self._history_rows(self.store), history)

        self._block_operation(self.store, operation_id)
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_domains)
                .where(
                    m.company_domains.c.company_id == previous["company_id"],
                    m.company_domains.c.domain == "employer.example",
                )
                .values(verified=False)
            )
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_DOMAIN_UNVERIFIED"):
            approve_ats_migration(
                self.store,
                pending["proposal_id"],
                pending["proposal_digest"],
                expected_source_id=previous["id"],
                expected_source_version=pending["source_version"],
                operation_id=operation_id,
                operation_attempt=attempt,
                approved=True,
            )
        with self.store.engine.connect() as connection:
            sources = {
                row["id"]: dict(row)
                for row in connection.execute(select(m.company_sources)).mappings()
            }
            approvals = list(
                connection.execute(
                    select(m.audit).where(
                        m.audit.c.action == "COMPANY_SOURCE_MIGRATION_APPROVED"
                    )
                ).mappings()
            )
        self.assertEqual(list(sources), [previous["id"]])
        self.assertTrue(sources[previous["id"]]["enabled"])
        self.assertEqual(approvals, [])
        self.assertEqual(self._history_rows(self.store), history)

        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_domains)
                .where(
                    m.company_domains.c.company_id == previous["company_id"],
                    m.company_domains.c.domain == "employer.example",
                )
                .values(verified=True)
            )
        approved = approve_ats_migration(
            self.store,
            pending["proposal_id"],
            pending["proposal_digest"],
            expected_source_id=previous["id"],
            expected_source_version=pending["source_version"],
            operation_id=operation_id,
            operation_attempt=attempt,
            approved=True,
        )
        self.assertTrue(approved["approved"])
        replacement_id = approved["replacement_source_id"]
        self.assertNotEqual(replacement_id, previous["id"])
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        with self.store.engine.connect() as connection:
            sources = {
                row["id"]: dict(row)
                for row in connection.execute(select(m.company_sources)).mappings()
            }
        self.assertFalse(sources[previous["id"]]["enabled"])
        self.assertTrue(sources[replacement_id]["enabled"])
        self.assertEqual(sources[replacement_id]["provider"], "lever")
        self.assertEqual(self._history_rows(self.store), history)

    def test_approved_migration_preserves_user_watch_origin_and_pinned_priority(self):
        operation_id, attempt = self._claim_rediscovery()
        source_id = self.bound["id"]
        set_company_source_watch(self.store, source_id, watched=True)
        set_company_source_pin(self.store, source_id, pinned=True)
        with self.store.engine.connect() as connection:
            previous = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == source_id
                    )
                ).mappings().one()
            )
        self.assertEqual(previous["origin"], "USER_WATCHED")
        self.assertEqual(previous["priority"], "USER_PINNED")
        history = self._history_rows(self.store)
        validation = self._validate_lever()
        recorded = record_ats_migration_review(
            self.store,
            previous_source_id=source_id,
            validation=validation,
            operation_id=operation_id,
            operation_attempt=attempt,
        )
        self._block_operation(self.store, operation_id)
        approval = approve_ats_migration(
            self.store,
            recorded["proposal_id"],
            recorded["proposal_digest"],
            expected_source_id=source_id,
            expected_source_version=recorded["payload"]["source_version"],
            operation_id=operation_id,
            operation_attempt=attempt,
            approved=True,
        )
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        with self.store.engine.connect() as connection:
            sources = {
                row["id"]: dict(row)
                for row in connection.execute(select(m.company_sources)).mappings()
            }
        replacement = sources[approval["replacement_source_id"]]
        self.assertFalse(sources[source_id]["enabled"])
        self.assertTrue(replacement["enabled"])
        self.assertEqual(replacement["provider"], "lever")
        self.assertEqual(replacement["origin"], "USER_WATCHED")
        self.assertEqual(replacement["priority"], "USER_PINNED")
        self.assertEqual(
            replacement["discovered_automatically"],
            previous["discovered_automatically"],
        )
        self.assertEqual(self._history_rows(self.store), history)


if __name__ == "__main__":
    unittest.main()
