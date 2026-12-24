"""Dedicated MJ-REQ-137 state-machine contract: unit matrix and SQLite edges.

The issue's vocabulary list is illustrative. These tests pin the explicit
contract used by the durable application rows, prove every illegal edge fails
without durable change, and prove retry/reopen recovery never reopens a
terminal effect or admits a real submission.
"""
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import state_machine as sm
from services.applications.attempt_history import (
    AttemptConflict,
    finish_attempt,
    read_attempt_history,
    start_attempt,
)
from tests.integration.test_spine import PROFILE
from workers.operations import recover_expired


ISSUE_STATES = (
    "DISCOVERED", "SHORTLISTED", "DOCUMENTS_PENDING", "DOCUMENTS_READY",
    "READY_TO_APPLY", "QUEUED", "STARTING", "NAVIGATING", "FILLING",
    "WAITING_FOR_REVIEW", "USER_INTERVENTION_REQUIRED", "VALIDATING",
    "SUBMITTING", "SUBMISSION_UNCONFIRMED", "SUBMITTED", "CONFIRMED",
    "FAILED", "RETRY_PENDING", "REJECTED", "INTERVIEW", "OFFER",
    "WITHDRAWN", "ARCHIVED",
)

# Regression snapshot of the explicit graph reviewed in PR #1554 and merged
# at c7b724f5728a760ca84a682cde412f817f69057c. Its source commit was
# 7696cf36639bf232d9b76122237d3ebead0bcfbe; that revision's state_machine.py
# blob is dda09d07493093b9cb2746d49001b95367c81c83.
# The issue's state list is illustrative; this snapshot preserves the reviewed
# implementation contract without treating it as a separate product policy.
REVIEWED_APPLICATION_STATES = frozenset({
    "DRAFT", "QUEUED", "STARTED", "PREPARED", "FILLING", "AUTH_REQUIRED",
    "USER_INTERVENTION_REQUIRED", "READY_TO_SUBMIT", "DRY_RUN_COMPLETE",
    "REVIEW_REQUIRED", "SUBMITTING", "SUBMISSION_UNCONFIRMED", "CONFIRMED",
    "EXTERNALLY_APPLIED", "FAILED", "CANCELLED", "REJECTED", "BLOCKED",
    "DEAD_LETTERED", "DISCARDED", "UNKNOWN",
})

REVIEWED_ALLOWED_GRAPH = {
    "DRAFT": frozenset({
        "DRAFT", "PREPARED", "CANCELLED", "DISCARDED", "REJECTED", "UNKNOWN",
    }),
    "QUEUED": frozenset({
        "QUEUED", "STARTED", "FILLING", "PREPARED", "CANCELLED", "FAILED",
        "BLOCKED", "DEAD_LETTERED", "REVIEW_REQUIRED",
    }),
    "STARTED": frozenset({
        "STARTED", "FILLING", "PREPARED", "CANCELLED", "FAILED", "BLOCKED",
        "REVIEW_REQUIRED",
    }),
    "PREPARED": frozenset({
        "PREPARED", "FILLING", "QUEUED", "REVIEW_REQUIRED", "AUTH_REQUIRED",
        "USER_INTERVENTION_REQUIRED", "CANCELLED", "DISCARDED", "FAILED",
        "REJECTED", "BLOCKED",
    }),
    "FILLING": frozenset({
        "FILLING", "PREPARED", "READY_TO_SUBMIT", "REVIEW_REQUIRED",
        "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED", "CANCELLED", "FAILED",
        "BLOCKED",
    }),
    "AUTH_REQUIRED": frozenset({
        "AUTH_REQUIRED", "FILLING", "PREPARED", "REVIEW_REQUIRED",
        "USER_INTERVENTION_REQUIRED", "CANCELLED", "FAILED", "DISCARDED",
    }),
    "USER_INTERVENTION_REQUIRED": frozenset({
        "USER_INTERVENTION_REQUIRED", "FILLING", "PREPARED", "REVIEW_REQUIRED",
        "AUTH_REQUIRED", "CANCELLED", "FAILED", "DISCARDED",
    }),
    "READY_TO_SUBMIT": frozenset({
        "READY_TO_SUBMIT", "DRY_RUN_COMPLETE", "SUBMITTING", "REVIEW_REQUIRED",
        "PREPARED", "CANCELLED", "FAILED", "BLOCKED",
    }),
    "DRY_RUN_COMPLETE": frozenset({
        "DRY_RUN_COMPLETE", "FILLING", "PREPARED", "REVIEW_REQUIRED",
        "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED", "CANCELLED", "FAILED",
        "DISCARDED",
    }),
    "REVIEW_REQUIRED": frozenset({
        "REVIEW_REQUIRED", "FILLING", "PREPARED", "AUTH_REQUIRED",
        "USER_INTERVENTION_REQUIRED", "CANCELLED", "FAILED", "REJECTED",
        "DISCARDED",
    }),
    "SUBMITTING": frozenset({
        "SUBMITTING", "CONFIRMED", "SUBMISSION_UNCONFIRMED",
    }),
    "SUBMISSION_UNCONFIRMED": frozenset({"CONFIRMED"}),
    "CONFIRMED": frozenset(),
    "EXTERNALLY_APPLIED": frozenset(),
    "FAILED": frozenset(),
    "CANCELLED": frozenset(),
    "REJECTED": frozenset(),
    "BLOCKED": frozenset({
        "BLOCKED", "REVIEW_REQUIRED", "FAILED", "CANCELLED", "DEAD_LETTERED",
    }),
    "DEAD_LETTERED": frozenset({"DEAD_LETTERED", "REVIEW_REQUIRED"}),
    "DISCARDED": frozenset(),
    "UNKNOWN": frozenset({
        "UNKNOWN", "REVIEW_REQUIRED", "PREPARED", "CANCELLED", "DISCARDED",
    }),
}

FORBIDDEN_NONSELF_EDGES = tuple(
    (source, target)
    for source in sorted(REVIEWED_APPLICATION_STATES)
    for target in sorted(REVIEWED_APPLICATION_STATES - {source})
    if target not in REVIEWED_ALLOWED_GRAPH[source]
)

LEGAL_EDGES = (
    ("DRAFT", "PREPARED"),
    ("PREPARED", "FILLING"),
    ("PREPARED", "AUTH_REQUIRED"),
    ("PREPARED", "USER_INTERVENTION_REQUIRED"),
    ("FILLING", "FILLING"),
    ("FILLING", "READY_TO_SUBMIT"),
    ("FILLING", "AUTH_REQUIRED"),
    ("FILLING", "USER_INTERVENTION_REQUIRED"),
    ("FILLING", "PREPARED"),
    ("AUTH_REQUIRED", "FILLING"),
    ("USER_INTERVENTION_REQUIRED", "FILLING"),
    ("USER_INTERVENTION_REQUIRED", "USER_INTERVENTION_REQUIRED"),
    ("READY_TO_SUBMIT", "DRY_RUN_COMPLETE"),
    ("READY_TO_SUBMIT", "SUBMITTING"),
    ("READY_TO_SUBMIT", "REVIEW_REQUIRED"),
    ("DRY_RUN_COMPLETE", "FILLING"),
    ("REVIEW_REQUIRED", "REVIEW_REQUIRED"),
    ("REVIEW_REQUIRED", "FILLING"),
    ("REVIEW_REQUIRED", "PREPARED"),
    ("SUBMITTING", "SUBMISSION_UNCONFIRMED"),
    ("SUBMITTING", "CONFIRMED"),
    ("SUBMISSION_UNCONFIRMED", "CONFIRMED"),
    ("BLOCKED", "REVIEW_REQUIRED"),
    ("UNKNOWN", "REVIEW_REQUIRED"),
)

ILLEGAL_EDGES = (
    ("DRAFT", "FILLING"),
    ("DRAFT", "READY_TO_SUBMIT"),
    ("DRAFT", "SUBMITTING"),
    ("DRAFT", "CONFIRMED"),
    ("QUEUED", "READY_TO_SUBMIT"),
    ("QUEUED", "SUBMITTING"),
    ("QUEUED", "CONFIRMED"),
    ("STARTED", "SUBMITTING"),
    ("PREPARED", "READY_TO_SUBMIT"),
    ("PREPARED", "DRY_RUN_COMPLETE"),
    ("PREPARED", "SUBMITTING"),
    ("PREPARED", "SUBMISSION_UNCONFIRMED"),
    ("PREPARED", "CONFIRMED"),
    ("FILLING", "SUBMITTING"),
    ("FILLING", "DRY_RUN_COMPLETE"),
    ("READY_TO_SUBMIT", "FILLING"),
    ("AUTH_REQUIRED", "SUBMITTING"),
    ("AUTH_REQUIRED", "CONFIRMED"),
    ("USER_INTERVENTION_REQUIRED", "SUBMITTING"),
    ("USER_INTERVENTION_REQUIRED", "CONFIRMED"),
    ("DRY_RUN_COMPLETE", "SUBMITTING"),
    ("DRY_RUN_COMPLETE", "READY_TO_SUBMIT"),
    ("REVIEW_REQUIRED", "SUBMITTING"),
    ("REVIEW_REQUIRED", "READY_TO_SUBMIT"),
    ("REVIEW_REQUIRED", "DRY_RUN_COMPLETE"),
    ("REVIEW_REQUIRED", "CONFIRMED"),
    ("SUBMITTING", "PREPARED"),
    ("SUBMITTING", "READY_TO_SUBMIT"),
    ("SUBMITTING", "REVIEW_REQUIRED"),
    ("SUBMITTING", "FAILED"),
    ("SUBMITTING", "BLOCKED"),
    ("SUBMISSION_UNCONFIRMED", "SUBMITTING"),
    ("SUBMISSION_UNCONFIRMED", "PREPARED"),
    ("CONFIRMED", "PREPARED"),
    ("EXTERNALLY_APPLIED", "PREPARED"),
    ("FAILED", "PREPARED"),
    ("CANCELLED", "FILLING"),
    ("REJECTED", "FILLING"),
    ("DISCARDED", "FILLING"),
)

class ApplicationStateTableTests(unittest.TestCase):
    """Pure contract: the table is explicit, total and closed."""

    def test_production_graph_matches_reviewed_snapshot(self):
        self.assertEqual(set(m.APPLICATION_STATES), REVIEWED_APPLICATION_STATES)
        self.assertEqual(sm.APPLICATION_TRANSITIONS, REVIEWED_ALLOWED_GRAPH)

    def test_table_covers_every_persisted_state(self):
        self.assertEqual(set(sm.APPLICATION_TRANSITIONS), set(m.APPLICATION_STATES))

    def test_every_transition_target_is_a_persisted_state(self):
        for source, targets in sm.APPLICATION_TRANSITIONS.items():
            for target in targets:
                with self.subTest(source=source, target=target):
                    self.assertIn(target, m.APPLICATION_STATES)

    def test_terminal_states_have_no_outgoing_edges(self):
        for terminal in sm.TERMINAL_STATES:
            with self.subTest(terminal=terminal):
                self.assertEqual(sm.APPLICATION_TRANSITIONS[terminal], frozenset())

    def test_issue_vocabulary_is_fully_documented(self):
        self.assertEqual(set(sm.ISSUE_STATE_EQUIVALENCE), set(ISSUE_STATES))
        for issue_name, mapping in sm.ISSUE_STATE_EQUIVALENCE.items():
            with self.subTest(issue_state=issue_name):
                self.assertIn(mapping["kind"], {"EQUIVALENT", "SUBSTEP", "OUTSIDE"})
                self.assertTrue(mapping["note"])
                if mapping["kind"] == "EQUIVALENT":
                    self.assertIn(mapping["canonical"], m.APPLICATION_STATES)
                else:
                    self.assertIsNone(mapping["canonical"])

    def test_legal_edges_are_allowed(self):
        for source, target in LEGAL_EDGES:
            with self.subTest(source=source, target=target):
                self.assertTrue(sm.is_transition_allowed(source, target))

    def test_illegal_edges_are_rejected(self):
        for source, target in ILLEGAL_EDGES:
            with self.subTest(source=source, target=target):
                self.assertFalse(sm.is_transition_allowed(source, target))
                with self.assertRaisesRegex(ValueError, "Unsafe application transition"):
                    sm.assert_transition_allowed(source, target)

    def test_unknown_states_fail_closed(self):
        self.assertFalse(sm.is_transition_allowed("NOT_A_STATE", "PREPARED"))
        self.assertFalse(sm.is_transition_allowed("PREPARED", "NOT_A_STATE"))

    def test_only_ready_to_submit_can_enter_submitting(self):
        """The admission claim is the only non-replay entry into SUBMITTING."""
        allowed = {
            state for state in m.APPLICATION_STATES
            if state != "SUBMITTING"
            and sm.is_transition_allowed(state, "SUBMITTING")
        }
        self.assertEqual(allowed, {"READY_TO_SUBMIT"})

    def test_only_submitting_sources_can_enter_confirmed(self):
        """A receipt can only promote a row that already entered submission."""
        allowed = {
            state for state in m.APPLICATION_STATES
            if state != "CONFIRMED"
            and sm.is_transition_allowed(state, "CONFIRMED")
        }
        self.assertEqual(allowed, set(sm.CONFIRMABLE_SOURCES))


class ApplicationStateSqliteTests(unittest.TestCase):
    """Durable edges through Store.transition on a synthetic SQLite row."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-state-machine-")
        self.database = Path(self.directory.name) / "state.db"
        self.url = f"sqlite:///{self.database.as_posix()}"
        self.store = self.open_store()
        self.application_id = "application-state-machine-fixture"
        self.profile_version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="sm-company", name="State Machine Fixture",
                domain="state-machine.example.test",
            ))
            connection.execute(m.jobs.insert().values(
                id="sm-job", company_id="sm-company", requisition="SM-1",
                title="State Machine Role", description="Synthetic state fixture",
                skills=[], location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id="sm-route", job_id="sm-job", company_id="sm-company",
                provider="mock-ats", tenant="state-machine-fixture",
                requisition="SM-1", url="http://127.0.0.1:1/mock/state-machine",
            ))
            connection.execute(m.applications.insert().values(
                id=self.application_id, job_id="sm-job", route_id="sm-route",
                profile_id="fixture", profile_version=self.profile_version,
                state="PREPARED", target="MOCK", fact_ids=[], trace=[],
                document_version=1, confirmation=None,
                created_at="2026-12-14T00:00:00Z", submitted_at=None,
            ))

    def open_store(self):
        store = Store(self.url)
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))
        return store

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def application(self):
        return self.store.application(self.application_id)

    def audit_count(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.application_id,
            )).fetchall().__len__()

    def durable_audits(self):
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application_id,
            )).mappings().all()
        return [dict(row) for row in rows]

    def durable_operations(self):
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.operations)).mappings().all()
        return [dict(row) for row in rows]

    def set_state(self, state):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(state=state, trace=[], confirmation=None, submitted_at=None))
            connection.execute(m.audit.delete().where(
                m.audit.c.entity_id == self.application_id,
            ))
            connection.execute(m.operations.delete())

    def assert_rejected_without_durable_change(
            self, action, pattern="Unsafe application transition|receipt-bearing confirmation"):
        before_state = self.application()
        before_audits = self.durable_audits()
        before_operations = self.durable_operations()
        with self.assertRaisesRegex(ValueError, pattern):
            action()
        self.assertEqual(self.application(), before_state)
        self.assertEqual(self.durable_audits(), before_audits)
        self.assertEqual(self.durable_operations(), before_operations)

    def test_legal_lifecycle_persists_state_trace_and_audit(self):
        for previous, state, step in (
            ("PREPARED", "FILLING", "NAVIGATE"),
            ("FILLING", "FILLING", "DETECT_FORM"),
            ("FILLING", "FILLING", "FILL_CONTACT"),
            ("FILLING", "READY_TO_SUBMIT", "VALIDATE"),
            ("READY_TO_SUBMIT", "DRY_RUN_COMPLETE", "STOP_BEFORE_SUBMIT"),
        ):
            with self.subTest(state=state, step=step):
                before = self.audit_count()
                self.store.transition(
                    self.application_id, [previous], state, step=step,
                )
                row = self.application()
                self.assertEqual(row["state"], state)
                self.assertEqual(row["trace"][-1], step)
                self.assertEqual(self.audit_count(), before + 1)
        self.assertIsNone(self.application()["confirmation"])
        self.assertIsNone(self.application()["submitted_at"])
        self.assertEqual(self.store.count("worker_operations"), 0)

    def test_every_illegal_edge_is_rejected_without_durable_change(self):
        self.assertEqual(len(FORBIDDEN_NONSELF_EDGES), 334)
        for source, target in FORBIDDEN_NONSELF_EDGES:
            with self.subTest(source=source, target=target):
                self.set_state(source)
                self.assert_rejected_without_durable_change(
                    lambda source=source, target=target: self.store.transition(
                        self.application_id, [source], target, step="FORBIDDEN",
                        confirmation=(
                            {"receipt": "SYNTHETIC-VALID-RECEIPT"}
                            if target == "CONFIRMED" else None
                        ),
                    ),
                )

    def test_confirmation_requires_submitting_source_and_receipt(self):
        for source in ("DRAFT", "PREPARED", "REVIEW_REQUIRED", "READY_TO_SUBMIT"):
            with self.subTest(source=source):
                self.set_state(source)
                self.assert_rejected_without_durable_change(
                    lambda source=source: self.store.transition(
                        self.application_id, [source], "CONFIRMED",
                        step="VERIFY_CONFIRMATION",
                        confirmation={"receipt": "synthetic-impossible-receipt"},
                    ),
                )

        for source in ("SUBMITTING", "SUBMISSION_UNCONFIRMED"):
            with self.subTest(source=source):
                self.set_state(source)
                self.assert_rejected_without_durable_change(
                    lambda source=source: self.store.transition(
                        self.application_id, [source], "CONFIRMED",
                        step="VERIFY_CONFIRMATION", confirmation={},
                    ),
                    pattern="receipt-bearing confirmation",
                )

    def test_confirmation_payload_is_only_valid_for_confirmed_transitions(self):
        legal_non_confirmed = (
            ("PREPARED", "FILLING", "NAVIGATE"),
            ("FILLING", "FILLING", "DETECT_FORM"),
            ("READY_TO_SUBMIT", "DRY_RUN_COMPLETE", "STOP_BEFORE_SUBMIT"),
            ("SUBMITTING", "SUBMISSION_UNCONFIRMED", "RECONCILE_CONFIRMATION"),
        )
        for source, target, step in legal_non_confirmed:
            with self.subTest(source=source, target=target):
                self.set_state(source)
                self.assert_rejected_without_durable_change(
                    lambda source=source, target=target, step=step: self.store.transition(
                        self.application_id, [source], target, step=step,
                        confirmation={"receipt": "SYNTHETIC-PREMATURE-RECEIPT"},
                    ),
                    pattern="confirmation is only valid for CONFIRMED",
                )

    def test_same_state_replay_respects_self_edges_and_terminal_closure(self):
        for state in sorted(m.APPLICATION_STATES):
            with self.subTest(state=state):
                self.set_state(state)
                before = self.application()
                if state == "CONFIRMED":
                    self.store.transition(
                        self.application_id, ["CONFIRMED"], "CONFIRMED")
                    self.assertEqual(self.application(), before)
                elif state in sm.TERMINAL_STATES or state == "SUBMISSION_UNCONFIRMED":
                    self.assert_rejected_without_durable_change(
                        lambda state=state: self.store.transition(
                            self.application_id, [state], state),
                        pattern="Unsafe application transition",
                    )
                else:
                    self.store.transition(
                        self.application_id, [state], state)
                    self.assertEqual(self.application(), before)

    def test_terminal_and_uncertain_states_reject_same_state_trace_writes(self):
        for state in sorted(set(sm.TERMINAL_STATES) | {"SUBMISSION_UNCONFIRMED"}):
            with self.subTest(state=state):
                self.set_state(state)
                self.assert_rejected_without_durable_change(
                    lambda state=state: self.store.transition(
                        self.application_id, [state], state,
                        step="ILLEGAL_REOPEN",
                    ),
                    pattern="Unsafe application transition",
                )

    def test_unknown_target_state_is_rejected_without_durable_change(self):
        self.set_state("PREPARED")
        self.assert_rejected_without_durable_change(
            lambda: self.store.transition(
                self.application_id, ["PREPARED"], "NOT_A_STATE",
                step="UNKNOWN_STATE",
            ),
            pattern="Unsafe application transition",
        )

    def test_receipt_backed_confirmation_is_durable_and_exact_replay_is_idempotent(self):
        self.store.transition(self.application_id, ["PREPARED"], "FILLING", step="NAVIGATE")
        self.store.transition(
            self.application_id, ["FILLING"], "READY_TO_SUBMIT", step="VALIDATE")
        self.store.transition(
            self.application_id, ["READY_TO_SUBMIT"], "SUBMITTING", step="SUBMIT")
        receipt = {
            "receipt": "MOCK-STATE-MACHINE-RECEIPT",
            "reference_number": "MOCK-STATE-MACHINE-RECEIPT",
            "timestamp": "2026-12-14T00:01:00Z",
        }
        self.store.transition(
            self.application_id, ["SUBMITTING"], "CONFIRMED",
            step="VERIFY_CONFIRMATION", confirmation=receipt,
        )
        confirmed = self.application()
        audits = self.audit_count()
        self.store.transition(
            self.application_id, ["CONFIRMED"], "CONFIRMED",
            step="VERIFY_CONFIRMATION", confirmation=dict(receipt),
        )
        self.assertEqual(self.application(), confirmed)
        self.assertEqual(self.audit_count(), audits)
        self.assert_rejected_without_durable_change(
            lambda: self.store.transition(
                self.application_id, ["CONFIRMED"], "CONFIRMED",
                confirmation={"receipt": "MOCK-DIFFERENT-RECEIPT"},
            ),
        )

    def test_retry_after_failed_attempt_keeps_application_state(self):
        first = start_attempt(
            self.store, self.application(), self.route(), [],
            request_id="state-machine-attempt-1", submit=False,
        )
        finish_attempt(self.store, first["id"], self.application(),
                       error=RuntimeError("synthetic failure"))
        self.assertEqual(self.application()["state"], "PREPARED")
        history = read_attempt_history(
            self.store, "fixture", self.application_id)["attempts"]
        self.assertEqual(history[0]["state"], "FAILED")

        with self.assertRaisesRegex(AttemptConflict, "APPLICATION_ATTEMPT_REVIEW_REQUIRED"):
            start_attempt(
                self.store, self.application(), self.route(), [],
                request_id="state-machine-attempt-1", submit=False,
            )

        retried = start_attempt(
            self.store, self.application(), self.route(), [],
            request_id="state-machine-attempt-2", submit=False,
        )
        self.assertFalse(retried["replayed"])
        self.assertNotEqual(retried["id"], first["id"])
        self.assertEqual(self.store.count("application_attempts"), 2)

    def route(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.routes).where(
                m.routes.c.id == "sm-route")).mappings().one())

    def test_reopen_preserves_evidence_and_still_blocks_terminal_reopen(self):
        self.store.transition(self.application_id, ["PREPARED"], "FILLING", step="NAVIGATE")
        self.store.transition(
            self.application_id, ["FILLING"], "READY_TO_SUBMIT", step="VALIDATE")
        self.store.transition(
            self.application_id, ["READY_TO_SUBMIT"], "SUBMITTING", step="SUBMIT")
        receipt = {"receipt": "MOCK-REOPEN-RECEIPT"}
        self.store.transition(
            self.application_id, ["SUBMITTING"], "CONFIRMED",
            step="VERIFY_CONFIRMATION", confirmation=receipt,
        )
        recorded = self.application()
        audits = self.audit_count()
        self.store.engine.dispose()

        self.store = Store(self.url)
        self.assertEqual(self.application(), recorded)
        self.assertEqual(self.audit_count(), audits)
        self.assert_rejected_without_durable_change(
            lambda: self.store.transition(
                self.application_id, ["CONFIRMED"], "PREPARED", step="REOPEN",
            ),
        )

    def expire_apply_operation(self, identifier):
        """Create one expired RUNNING APPLY_MOCK row for the expiry sweep."""
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=identifier, kind="APPLY_MOCK", entity_id=self.application_id,
                params={"submit": False, "run_contract_version": 1},
                state="RUNNING", error=None,
                updated_at="2000-01-01T00:00:00+00:00",
                attempt_count=1, current_step="PREPARING", progress=1,
                started_at="2000-01-01T00:00:00+00:00", completed_at=None,
                retry_count=0, recovery_metadata={}, cancel_requested=False,
                lease_expires_at="2000-01-01T00:00:00+00:00",
            ))

    def operation(self, identifier):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == identifier)).mappings().one())

    def operation_audit(self, identifier):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(
                m.audit.c.action, m.audit.c.payload,
            ).where(m.audit.c.entity_id == identifier).order_by(
                m.audit.c.timestamp)).mappings()]

    def test_expiry_recovery_never_overwrites_terminal_application_state(self):
        """The expiry sweep must not rewrite a terminal effect it cannot reopen."""
        for terminal in sorted(sm.TERMINAL_STATES):
            with self.subTest(terminal=terminal):
                self.set_state(terminal)
                identifier = f"expired-{terminal.lower()}"
                self.expire_apply_operation(identifier)
                before = self.application()
                application_audits = self.audit_count()

                recover_expired(self.store)

                self.assertEqual(self.application(), before)
                # A refused application write must not invent an application
                # audit, retry row, or new reservation; only the expired
                # operation is terminalized for manual review.
                self.assertEqual(self.audit_count(), application_audits)
                self.assertEqual(self.store.count("application_attempts"), 0)
                operation = self.operation(identifier)
                operation_audits = self.operation_audit(identifier)
                self.assertEqual(len(operation_audits), 1)
                self.assertEqual(operation_audits[0]["action"], "LEASE_RECOVERY")
                self.assertIsNotNone(operation["completed_at"])
                self.assertIsNone(operation["lease_expires_at"])
                self.assertEqual(operation["retry_count"], 0)
                if terminal == "CONFIRMED":
                    self.assertEqual((operation["state"], operation["error"]),
                                     ("COMPLETED", None))
                    expected_payload = {
                        "state": "COMPLETED", "error": None, "attempt_count": 1,
                    }
                else:
                    self.assertEqual((operation["state"], operation["error"]),
                                     ("BLOCKED", "PRE_SUBMIT_REVIEW_REQUIRED"))
                    expected_payload = {
                        "state": "BLOCKED",
                        "error": "PRE_SUBMIT_REVIEW_REQUIRED",
                        "attempt_count": 1,
                    }
                self.assertEqual(operation_audits[0]["payload"], expected_payload)

    def test_expiry_recovery_moves_nonterminal_fill_to_review(self):
        """A crashed nonterminal execution may recover to the review stop."""
        for state in ("FILLING", "AUTH_REQUIRED", "READY_TO_SUBMIT"):
            with self.subTest(state=state):
                self.set_state(state)
                identifier = f"expired-{state.lower()}"
                self.expire_apply_operation(identifier)

                recover_expired(self.store)

                self.assertEqual(self.application()["state"], "REVIEW_REQUIRED")
                operation = self.operation(identifier)
                self.assertEqual((operation["state"], operation["error"]),
                                 ("BLOCKED", "PRE_SUBMIT_REVIEW_REQUIRED"))

    def test_expiry_recovery_transitions_only_where_the_graph_permits(self):
        """Every persisted state is checked against the explicit edge set."""
        for state in sorted(m.APPLICATION_STATES):
            with self.subTest(state=state):
                self.set_state(state)
                identifier = f"expired-graph-{state.lower()}"
                self.expire_apply_operation(identifier)
                before = self.application()
                application_audits = self.durable_audits()

                recover_expired(self.store)

                after = self.application()
                if after["state"] != state:
                    self.assertEqual(after["state"], "REVIEW_REQUIRED")
                    self.assertTrue(
                        sm.is_transition_allowed(state, "REVIEW_REQUIRED"))
                    self.assertEqual(after["trace"], before["trace"])
                if not sm.is_transition_allowed(state, "REVIEW_REQUIRED"):
                    self.assertEqual(after, before)
                self.assertEqual(self.durable_audits(), application_audits)
                self.assertEqual(self.store.count("application_attempts"), 0)
                operation = self.operation(identifier)
                self.assertIsNone(operation["lease_expires_at"])
                operation_audits = self.operation_audit(identifier)
                self.assertEqual(len(operation_audits), 1)
                self.assertEqual(operation_audits[0]["action"], "LEASE_RECOVERY")


if __name__ == "__main__":
    unittest.main()
