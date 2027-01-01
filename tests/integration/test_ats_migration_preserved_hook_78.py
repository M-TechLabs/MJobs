"""Issue #78 / MJ-REQ-077: preserved-source enrollment hook negative controls."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.ats_detection.detector import detect_ats
from services.company_discovery.ats_migration import (
    approve_ats_migration,
    evaluate_preserved_ats_enrollment,
    list_pending_ats_migration_proposals,
    propose_ats_migration_from_detection,
)
from services.discovery.sources.lever import Lever
from workers.operations import claim, recover_expired
import tests.integration.test_ats_migration_persisted_78 as persisted


LEVER_JOBS = persisted.LEVER_JOBS
LEVER_CAREERS_HTML = persisted.LEVER_CAREERS_HTML
AMBIGUOUS_LEVER_HTML = persisted.AMBIGUOUS_LEVER_HTML
WORKDAY_CAREERS_HTML = persisted.WORKDAY_CAREERS_HTML


class PreservedAtsEnrollmentHook78Tests(unittest.TestCase):
    _BASE = persisted.PersistedAtsMigration78Tests
    setUp = _BASE.setUp
    tearDown = _BASE.tearDown
    _enroll_bound_source = _BASE._enroll_bound_source
    _page = _BASE._page
    _board = _BASE._board
    _fail = _BASE._fail
    _operations = _BASE._operations
    _operation_row = _BASE._operation_row
    _claim_rediscovery = _BASE._claim_rediscovery
    _history_rows = staticmethod(_BASE._history_rows)
    _pending_reviews = _BASE._pending_reviews
    _block_operation = staticmethod(_BASE._block_operation)

    def _assert_untouched(self, source_id, history):
        with self.store.engine.connect() as connection:
            sources = list(
                connection.execute(select(m.company_sources)).mappings()
            )
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["id"], source_id)
        self.assertTrue(sources[0]["enabled"])
        self.assertEqual(self._history_rows(self.store), history)
        self.assertEqual(self._pending_reviews(self.store, source_id), [])

    def _evaluate_lever(self, *, operation_id, html=LEVER_CAREERS_HTML,
                        tenant="global:example",
                        endpoint="https://api.lever.co/v0/postings/example",
                        jobs=None):
        with patch.object(
            Lever,
            "_get",
            lambda adapter, suffix, params=None: list(
                LEVER_JOBS if jobs is None else jobs
            ),
        ):
            return evaluate_preserved_ats_enrollment(
                self.store,
                previous_source_id=self.bound["id"],
                provider="lever",
                tenant=tenant,
                endpoint=endpoint,
                career_url=self.bound["career_url"],
                html=html,
                operation_id=operation_id,
                detected_evidence=["ATS_PAGE_EVIDENCE"],
            )

    def test_changed_identity_with_missing_operation_identity_refuses_without_mutation(self):
        history = self._history_rows(self.store)
        with patch(
            "services.company_discovery.ats_migration.source_adapter",
            side_effect=AssertionError("refused hook must not read a provider"),
        ):
            with self.assertRaisesRegex(
                ValueError, "ATS_MIGRATION_OPERATION_REQUIRED"
            ):
                self._evaluate_lever(operation_id=None)
        self._assert_untouched(self.bound["id"], history)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self._history_rows(self.store), history)

    def test_changed_identity_validation_refusal_blocks_enrollment_without_mutation(self):
        history = self._history_rows(self.store)
        with self.assertRaisesRegex(
            ValueError, "ATS_MIGRATION_TENANT_AMBIGUOUS"
        ):
            self._evaluate_lever(
                operation_id="projected-operation",
                html=AMBIGUOUS_LEVER_HTML,
            )
        with self.assertRaisesRegex(
            ValueError, "ATS_MIGRATION_AMBIGUOUS"
        ):
            self._evaluate_lever(
                operation_id="projected-operation",
                html=(
                    '<div data-ats-provider="greenhouse"></div>'
                    + LEVER_CAREERS_HTML
                ),
            )
        with patch.object(
            Lever,
            "_get",
            lambda adapter, suffix, params=None: [{"invalid": "payload"}],
        ):
            with self.assertRaisesRegex(
                ValueError, "ATS_MIGRATION_VALIDATION_FAILED"
            ):
                evaluate_preserved_ats_enrollment(
                    self.store,
                    previous_source_id=self.bound["id"],
                    provider="lever",
                    tenant="global:example",
                    endpoint="https://api.lever.co/v0/postings/example",
                    career_url=self.bound["career_url"],
                    html=LEVER_CAREERS_HTML,
                    operation_id="projected-operation",
                )
        with patch(
            "services.company_discovery.ats_migration.source_adapter",
            side_effect=AssertionError("unsupported provider must not read"),
        ):
            with self.assertRaisesRegex(
                ValueError, "ATS_MIGRATION_PROVIDER_UNSUPPORTED"
            ):
                evaluate_preserved_ats_enrollment(
                    self.store,
                    previous_source_id=self.bound["id"],
                    provider="workday",
                    tenant="acme",
                    endpoint="https://acme.wd5.myworkdayjobs.com/en-US/careers",
                    career_url=self.bound["career_url"],
                    html=WORKDAY_CAREERS_HTML,
                    operation_id="projected-operation",
                )
        with self.assertRaisesRegex(
            ValueError, "ATS_MIGRATION_CONFIGURATION_INVALID"
        ):
            self._evaluate_lever(
                operation_id="projected-operation",
                endpoint="https://api.lever.co/v0/postings/other",
            )
        self._assert_untouched(self.bound["id"], history)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self._history_rows(self.store), history)

    def test_duplicate_replayed_changed_identity_reuses_review_and_conflict_refuses(self):
        operation_id, _attempt = self._claim_rediscovery()
        history = self._history_rows(self.store)
        first = self._evaluate_lever(operation_id=operation_id)
        self.assertEqual(first["outcome"], "REVIEW_REQUIRED")
        self.assertFalse(first["replay"])
        proposal_id = first["proposal_id"]
        self.assertEqual(
            len(self._pending_reviews(self.store, self.bound["id"])), 1
        )
        replay = self._evaluate_lever(operation_id=operation_id)
        self.assertEqual(replay["outcome"], "REVIEW_REQUIRED")
        self.assertTrue(replay["replay"])
        self.assertEqual(replay["proposal_id"], proposal_id)
        self.assertEqual(
            len(self._pending_reviews(self.store, self.bound["id"])), 1
        )
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        replay_after_reopen = self._evaluate_lever(operation_id=operation_id)
        self.assertEqual(replay_after_reopen["proposal_id"], proposal_id)
        self.assertTrue(replay_after_reopen["replay"])
        other_jobs = [
            {
                **LEVER_JOBS[0],
                "hostedUrl": "https://jobs.lever.co/other/00000000-0000-0000-0000-000000000201",
                "applyUrl": "https://jobs.lever.co/other/00000000-0000-0000-0000-000000000201/apply",
            }
        ]
        with self.assertRaisesRegex(
            ValueError, "ATS_MIGRATION_REVIEW_CONFLICT"
        ):
            self._evaluate_lever(
                operation_id=operation_id,
                html='<a href="https://jobs.lever.co/other">Other</a>',
                tenant="global:other",
                endpoint="https://api.lever.co/v0/postings/other",
                jobs=other_jobs,
            )
        with self.store.engine.connect() as connection:
            self.assertEqual(
                len(
                    list(
                        connection.execute(select(m.company_sources)).mappings()
                    )
                ),
                1,
            )
            source = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == self.bound["id"]
                    )
                ).mappings().one()
            )
        self.assertTrue(source["enabled"])
        self.assertEqual(self._history_rows(self.store), history)
        self.assertEqual(
            len(self._pending_reviews(self.store, self.bound["id"])), 1
        )

    def test_normal_same_target_enrollment_returns_same_target_without_validation_or_mutation(self):
        history = self._history_rows(self.store)
        with patch(
            "services.company_discovery.ats_migration.source_adapter",
            side_effect=AssertionError("same-target path must not validate"),
        ) as adapter:
            outcome = evaluate_preserved_ats_enrollment(
                self.store,
                previous_source_id=self.bound["id"],
                provider=self.bound["provider"],
                tenant=self.bound["tenant"],
                endpoint=self.bound["endpoint"],
                career_url=self.bound["career_url"],
                html="<html>unchanged</html>",
                operation_id=None,
            )
        self.assertEqual(outcome["outcome"], "SAME_TARGET")
        self.assertIsNone(outcome["proposal_id"])
        adapter.assert_not_called()
        self._assert_untouched(self.bound["id"], history)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self._history_rows(self.store), history)

    def test_hook_review_keeps_old_source_until_explicit_approval_after_reopen(self):
        operation_id, attempt = self._claim_rediscovery()
        history = self._history_rows(self.store)
        outcome = self._evaluate_lever(operation_id=operation_id)
        self.assertEqual(outcome["outcome"], "REVIEW_REQUIRED")
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        with self.store.engine.connect() as connection:
            sources = list(
                connection.execute(select(m.company_sources)).mappings()
            )
        self.assertEqual(len(sources), 1)
        self.assertTrue(sources[0]["enabled"])
        self.assertEqual(self._history_rows(self.store), history)
        pending = self._pending_reviews(self.store, self.bound["id"])
        self.assertEqual(len(pending), 1)
        payload = pending[0]["payload"]
        self._block_operation(self.store, operation_id)
        approved = approve_ats_migration(
            self.store,
            outcome["proposal_id"],
            outcome["proposal_digest"],
            expected_source_id=self.bound["id"],
            expected_source_version=payload["source_version"],
            operation_id=operation_id,
            operation_attempt=attempt,
            approved=True,
        )
        self.assertTrue(approved["approved"])
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        with self.store.engine.connect() as connection:
            sources = {
                row["id"]: dict(row)
                for row in connection.execute(
                    select(m.company_sources)
                ).mappings()
            }
        self.assertFalse(sources[self.bound["id"]]["enabled"])
        self.assertTrue(sources[approved["replacement_source_id"]]["enabled"])
        self.assertEqual(self._history_rows(self.store), history)

    def test_lease_recovery_allows_fresh_attempt_review_while_old_proposal_stays_inert(self):
        operation_id, first_attempt = self._claim_rediscovery()
        history = self._history_rows(self.store)
        first = self._evaluate_lever(operation_id=operation_id)
        self.assertEqual(first["outcome"], "REVIEW_REQUIRED")
        self.assertFalse(first["replay"])
        first_proposal_id = first["proposal_id"]
        self.assertEqual(
            len(self._pending_reviews(self.store, self.bound["id"])), 1
        )
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.operations)
                .where(m.operations.c.id == operation_id)
                .values(
                    lease_expires_at=(
                        datetime.now(timezone.utc) - timedelta(seconds=1)
                    ).isoformat()
                )
            )
        self.assertEqual(recover_expired(self.store), 1)
        recovered = self._operation_row(operation_id)
        self.assertEqual(recovered["state"], "QUEUED")
        self.assertEqual(recovered["error"], "LEASE_EXPIRED")
        self.assertEqual(recovered["attempt_count"], first_attempt)
        reclaimed = claim(self.store, operation_id)
        self.assertIsNotNone(reclaimed)
        second_attempt = reclaimed["attempt_count"]
        self.assertEqual(second_attempt, first_attempt + 1)

        second = self._evaluate_lever(operation_id=operation_id)
        self.assertEqual(second["outcome"], "REVIEW_REQUIRED")
        self.assertFalse(second["replay"])
        second_proposal_id = second["proposal_id"]
        self.assertNotEqual(second_proposal_id, first_proposal_id)
        self.assertEqual(
            len(self._pending_reviews(self.store, self.bound["id"])), 2
        )
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self._block_operation(self.store, operation_id)
        eligible = [
            row
            for row in self._pending_reviews(self.store, self.bound["id"])
            if row["payload"]["monitoring_operation_attempt"] == second_attempt
        ]
        self.assertEqual(len(eligible), 1)
        self.assertEqual(eligible[0]["id"], second_proposal_id)
        listed = list_pending_ats_migration_proposals(self.store, 10)
        self.assertEqual([row["proposal_id"] for row in listed], [second_proposal_id])
        with self.assertRaisesRegex(
            ValueError, "ATS_MIGRATION_OPERATION_STALE"
        ):
            approve_ats_migration(
                self.store,
                first_proposal_id,
                first["proposal_digest"],
                expected_source_id=self.bound["id"],
                expected_source_version=first["source_version"],
                operation_id=operation_id,
                operation_attempt=first_attempt,
                approved=True,
            )
        with self.store.engine.connect() as connection:
            source = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == self.bound["id"]
                    )
                ).mappings().one()
            )
        self.assertTrue(source["enabled"])
        self.assertEqual(self._history_rows(self.store), history)
        approved = approve_ats_migration(
            self.store,
            second_proposal_id,
            second["proposal_digest"],
            expected_source_id=self.bound["id"],
            expected_source_version=second["source_version"],
            operation_id=operation_id,
            operation_attempt=second_attempt,
            approved=True,
        )
        self.assertTrue(approved["approved"])
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        with self.store.engine.connect() as connection:
            sources = {
                row["id"]: dict(row)
                for row in connection.execute(
                    select(m.company_sources)
                ).mappings()
            }
        self.assertFalse(sources[self.bound["id"]]["enabled"])
        self.assertTrue(sources[approved["replacement_source_id"]]["enabled"])
        self.assertEqual(self._history_rows(self.store), history)

    def test_missing_foreign_or_cancelled_operation_refuses_review_and_reopen(self):
        history = self._history_rows(self.store)
        with self.assertRaisesRegex(
            ValueError, "ATS_MIGRATION_OPERATION_INVALID"
        ):
            self._evaluate_lever(operation_id="missing-operation")
        self._assert_untouched(self.bound["id"], history)
        operation_id, _attempt = self._claim_rediscovery()
        history = self._history_rows(self.store)
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.operations)
                .where(m.operations.c.id == operation_id)
                .values(cancel_requested=True)
            )
        with self.assertRaisesRegex(
            ValueError, "ATS_MIGRATION_OPERATION_INVALID"
        ):
            self._evaluate_lever(operation_id=operation_id)
        self._assert_untouched(self.bound["id"], history)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self._history_rows(self.store), history)
        self.assertEqual(
            self._pending_reviews(self.store, self.bound["id"]), []
        )

    def test_cancelled_blocked_operation_refuses_approval_and_preserves_source_after_reopen(self):
        operation_id, attempt = self._claim_rediscovery()
        history = self._history_rows(self.store)
        outcome = self._evaluate_lever(operation_id=operation_id)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self._block_operation(self.store, operation_id)
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.operations)
                .where(m.operations.c.id == operation_id)
                .values(cancel_requested=True)
            )
        with self.assertRaisesRegex(
            ValueError, "ATS_MIGRATION_OPERATION_STALE"
        ):
            approve_ats_migration(
                self.store,
                outcome["proposal_id"],
                outcome["proposal_digest"],
                expected_source_id=self.bound["id"],
                expected_source_version=outcome["source_version"],
                operation_id=operation_id,
                operation_attempt=attempt,
                approved=True,
            )
        self.assertEqual(
            list_pending_ats_migration_proposals(self.store, 10), []
        )
        with self.store.engine.connect() as connection:
            source = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == self.bound["id"]
                    )
                ).mappings().one()
            )
        self.assertTrue(source["enabled"])
        self.assertEqual(self._history_rows(self.store), history)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self._history_rows(self.store), history)

    def test_detection_boundary_refuses_ambiguous_workday_and_replays_review_after_reopen(self):
        history = self._history_rows(self.store)
        mixed_html = (
            '<div data-ats-provider="greenhouse"></div>' + LEVER_CAREERS_HTML
        )
        ambiguous = detect_ats(self.bound["career_url"], mixed_html)
        self.assertEqual(ambiguous.status, "AMBIGUOUS")
        with self.assertRaisesRegex(ValueError, "ATS_MIGRATION_AMBIGUOUS"):
            propose_ats_migration_from_detection(
                self.store,
                previous_source_id=self.bound["id"],
                detected=ambiguous,
                career_url=self.bound["career_url"],
                html=mixed_html,
                operation_id="projected-operation",
            )
        workday = detect_ats(self.bound["career_url"], WORKDAY_CAREERS_HTML)
        self.assertEqual(workday.status, "MATCH")
        self.assertEqual(workday.provider, "workday")
        with patch(
            "services.company_discovery.ats_migration.source_adapter",
            side_effect=AssertionError("Workday must not read a provider"),
        ):
            with self.assertRaisesRegex(
                ValueError, "ATS_MIGRATION_PROVIDER_UNSUPPORTED"
            ):
                propose_ats_migration_from_detection(
                    self.store,
                    previous_source_id=self.bound["id"],
                    detected=workday,
                    career_url=self.bound["career_url"],
                    html=WORKDAY_CAREERS_HTML,
                    operation_id="projected-operation",
                )
        self._assert_untouched(self.bound["id"], history)

        operation_id, _attempt = self._claim_rediscovery()
        history = self._history_rows(self.store)
        lever = detect_ats(self.bound["career_url"], LEVER_CAREERS_HTML)
        self.assertEqual(lever.status, "MATCH")
        self.assertEqual(lever.provider, "lever")
        with patch.object(
            Lever,
            "_get",
            lambda adapter, suffix, params=None: list(LEVER_JOBS),
        ):
            first = propose_ats_migration_from_detection(
                self.store,
                previous_source_id=self.bound["id"],
                detected=lever,
                career_url=self.bound["career_url"],
                html=LEVER_CAREERS_HTML,
                operation_id=operation_id,
                detected_evidence=["ATS_PAGE_EVIDENCE"],
            )
            self.assertEqual(first["outcome"], "REVIEW_REQUIRED")
            self.assertFalse(first["replay"])
            self.store.engine.dispose()
            self.store = Store(self.store.url)
            replay = propose_ats_migration_from_detection(
                self.store,
                previous_source_id=self.bound["id"],
                detected=lever,
                career_url=self.bound["career_url"],
                html=LEVER_CAREERS_HTML,
                operation_id=operation_id,
                detected_evidence=["ATS_PAGE_EVIDENCE"],
            )
        self.assertEqual(replay["outcome"], "REVIEW_REQUIRED")
        self.assertTrue(replay["replay"])
        self.assertEqual(replay["proposal_id"], first["proposal_id"])
        self.assertEqual(
            len(self._pending_reviews(self.store, self.bound["id"])), 1
        )
        self.assertEqual(self._history_rows(self.store), history)
        with self.store.engine.connect() as connection:
            source = dict(
                connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.id == self.bound["id"]
                    )
                ).mappings().one()
            )
        self.assertTrue(source["enabled"])

    def test_detection_boundary_same_target_returns_same_target_without_provider_call(self):
        history = self._history_rows(self.store)
        detected = detect_ats(self.bound["career_url"], self.markup)
        self.assertEqual((detected.status, detected.provider), ("MATCH", "greenhouse"))
        with patch(
            "services.company_discovery.ats_migration.source_adapter",
            side_effect=AssertionError("same-target boundary must not validate"),
        ) as adapter:
            outcome = propose_ats_migration_from_detection(
                self.store,
                previous_source_id=self.bound["id"],
                detected=detected,
                career_url=self.bound["career_url"],
                html=self.markup,
                operation_id=None,
            )
        self.assertEqual(outcome["outcome"], "SAME_TARGET")
        adapter.assert_not_called()
        self._assert_untouched(self.bound["id"], history)


if __name__ == "__main__":
    unittest.main()
