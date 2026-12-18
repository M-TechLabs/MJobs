"""Issue #80 (MJ-REQ-079) capsule-binding regression.

Two layers, both checked in:

1. Portable fixture verification (DependencyAdmissionCapsuleFixtureTests). It reads only
   the checked-in fixture and needs no Git objects, retained branch, network, Docker or
   PostgreSQL.
2. Lifecycle scenario (IssueEightyLifecycleTests). It drives run_live_selector_pass over the
   real controller, dependency evaluator, SQLite store and OrcaTransport. Only the external
   Orca executable is replaced, by a recording local launcher that answers the JSON shapes the
   transport parses. Evidence for the prerequisite is an offline replay of the fixture capsule.

Layer 3 (IssueEightyOrdinaryLocalTests) runs the production CLI over the first-party runtime
(tools.verification.dependency_admission_runtime), real SQLite ledger and current OrcaTransport.
Only the external Orca process and Project #1 selector input are replaced by isolated recording
test inputs. The tests cover exact worker/verifier evidence, coordinator-mailbox readback,
durable retry/backoff across restart and approved remediation creation. Ordinary-local admission
is separate from the V42 native/operator holds, which remain held; no live Orca Task is created.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from dataclasses import replace
import unittest
from pathlib import Path

from tools.verification.dependency_admission import (
    DependencyContract,
    DependencyKind,
    DependencyPin,
    EvaluationContext,
    FactState,
    ProducerFact,
    ScopeIdentity,
    VerifierResult,
)
from tools.verification.dependency_admission_controller import (
    DeliveryContext,
    Gates,
    RemediationRule,
    Registration,
    SettledFailureReceipt,
    run_live_selector_pass,
)
from tools.verification.orca_blocker_report import Expected
from tools.verification.dependency_admission_orca import LaunchSettings, OrcaTransport, Placement
from tools.verification.dependency_admission_store import DependencyAdmissionStore
from tools.verification import dependency_admission_orca as orca_adapter
from tools.verification import project_ready_queue as queue_module
from tools.verification import dependency_admission_runtime as rt_mod
from tools.verification import dependency_admission_runtime as rt_mod
import subprocess
import sys

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dependency_admission" / "issue_80_capsule_binding.json"
RUN = "run_abcdef12"
SCOPE = ScopeIdentity("project-1", RUN, "campaign-1")
HANDLE = "mjobs-coordinator"
VERIFIER = "independent-capsule-verifier"
CAMPAIGN_FP = "c" * 64
WORKSPACE = "workspace-approved"
PR_HEAD = "4163f5d0550d21a31d6a88a607e405e5b9106787"
V42 = "a34f6c7fed0561daf0c6ad695eddecf5db3c9610"
MAIN = "6017eeaf0227749a87db4889e3eb94f67db6f702"
DEPENDENT, FREE, V42_TASK = "task_dep801", "task_free81", "task_v42g82"
PRODUCER, PRODUCER_ACTOR = "task_helper80", "helper-agent"
PIN_ID = "capsule-binding-proof"

def _canonical_digest(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("ascii")).hexdigest()


def replay_capsule(capsule: dict) -> str:
    """Offline verifier replay: recompute the capsule body digest from its own fields."""
    return _canonical_digest({key: capsule[key] for key in ("schema", "commit", "tree", "files")})


class FakeOrcaBoundary:
    """A recording local launcher standing in for the external Orca executable only.

    It serves the same faithful state and JSON shapes as the first-party stub (FIRST_PARTY_STUB).
    """

    def __init__(self, root: Path, tasks: list[dict]):
        self.root = root
        self.state_path = root / "orca-state.json"
        self.log_path = root / "orca-argv.jsonl"
        script = root / "fake_orca.py"
        script.write_text(FIRST_PARTY_STUB, encoding="utf-8")
        if os.name == "nt":
            launcher = root / "orca.cmd"
            launcher.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            launcher = root / "orca"
            launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
            launcher.chmod(0o700)
        self.launcher = str(launcher)
        self.state_path.write_text(json.dumps({
            "run": RUN, "workspace": f"id:{WORKSPACE}", "tasks": tasks, "dispatches": [], "inbox": [],
            "assignees": {task["id"]: "worker-agent" for task in tasks}}), encoding="utf-8")
        os.environ["FAKE_ORCA_STATE"] = str(self.state_path)
        os.environ["FAKE_ORCA_LOG"] = str(self.log_path)

    def start_calls(self, task_id: str) -> list[list[str]]:
        if not self.log_path.exists():
            return []
        rows = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
        return [row for row in rows if row[1] == "worker-start" and row[row.index("--task") + 1] == task_id]

    def state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _write(self, update) -> None:
        data = self.state()
        update(data)
        self.state_path.write_text(json.dumps(data), encoding="utf-8")

    def post(self, row: dict) -> None:
        self._write(lambda data: data["inbox"].append(row))

    def age_out_inbox(self) -> None:
        self._write(lambda data: data.__setitem__("inbox", []))

    def settle_dispatch(self, dispatch_id: str, status: str, state: str, residual=()) -> None:
        def update(data):
            for dispatch in data["dispatches"]:
                if dispatch["id"] == dispatch_id:
                    dispatch["status"], dispatch["worker_state"], dispatch["residual"] = status, state, list(residual)
        self._write(update)

    def fail_dispatch(self, dispatch_id: str, message_id: str, report_name: str) -> None:
        """Orca retains the worker's own failure report as lastFailure on the failed dispatch."""
        last_failure = {"provenance": "worker_report", "outcome": "failed", "messageId": message_id,
                        "reportedBy": "worker-agent", "subject": "Blocked",
                        "body": "Missing capsule binding proof.", "completedBy": "worker-agent",
                        "filesModified": [], "reportPath": report_name,
                        "completedAt": "2026-12-16T06:30:00.000Z"}
        def update(data):
            for dispatch in data["dispatches"]:
                if dispatch["id"] == dispatch_id:
                    dispatch["status"], dispatch["worker_state"], dispatch["residual"] = "failed", "failed", []
                    dispatch["last_failure"] = json.dumps(last_failure, sort_keys=True)
                    for task in data["tasks"]:
                        if task["id"] == dispatch["task_id"]:
                            task["status"] = "failed"
        self._write(update)

    def set_status(self, task_id: str, status: str) -> None:
        def update(data):
            for task in data["tasks"]:
                if task["id"] == task_id:
                    task["status"] = status
        self._write(update)


def live_inbox_row(message_id: str, sequence: int, sender: str, payload: dict) -> dict:
    """Inbox row with the live coordinator field names; the destination is the run terminal."""
    return {"id": message_id, "run_id": RUN, "delivery_contract": "current_delivery", "from_handle": sender,
            "to_handle": f"run:{RUN}", "subject": "worker report", "body": "report body", "type": "worker_done",
            "priority": "normal", "thread_id": None, "payload": json.dumps(payload), "read": 0,
            "sequence": sequence, "created_at": "2026-12-16T06:00:00Z", "delivered_at": "2026-12-16T06:00:01Z",
            "sender_pane_key": "pane-test", "whole_offer_operation_id": "op-test", "pointer_enter_pending": 0,
            "pointer_pty_id": None, "pointer_process_incarnation": None}


class FixtureCampaignRuntime:
    """Test glue implementing the production CampaignRuntime protocol over real components."""

    def __init__(self, *, db: Path, orca: FakeOrcaBoundary, fixture: dict, proof: str,
                 operator_held: frozenset[str] = frozenset(), report_root: Path | None = None,
                 rules: tuple[RemediationRule, ...] | None = None, native_held: frozenset[str] = frozenset(),
                 clock=time.time, retry_limit: int = 0):
        self.store = DependencyAdmissionStore(db, clock=clock)
        self.transport = OrcaTransport(coordinator_handle=HANDLE, executable=orca.launcher)
        self.run_id = RUN
        self.scope = SCOPE
        self.coordinator_handle = f"run:{RUN}"
        self.trusted_verifier_ids = frozenset({VERIFIER, PRODUCER_ACTOR})
        self.fixture = fixture
        self.retry_limit = retry_limit
        self.proof = proof
        self.operator_held = operator_held
        self.native_held = native_held
        self.report_root = report_root or db.parent
        self.rules = rules if rules is not None else (
            RemediationRule("permanent_missing_evidence", PIN_ID, 83, PRODUCER, 0),)
        self.contract = DependencyContract((DependencyPin(
            id=PIN_ID, kind=DependencyKind.ARTIFACT, producer_task_id=PRODUCER,
            content_sha256=fixture["capsule"]["manifest_sha256"], schema_id="mjobs.source_capsule.v1",
            source_ref=PR_HEAD, producer_actor_id=PRODUCER_ACTOR),), SCOPE)
        self.registrations_list = (
            Registration(80, DEPENDENT, "registered-agent", "worker-agent", self.contract, CAMPAIGN_FP,
                         LaunchSettings("codex-gpt-6-luna-medium"), Placement.existing(f"id:{WORKSPACE}")),
            Registration(81, FREE, "registered-agent", "worker-agent", DependencyContract(), CAMPAIGN_FP,
                         LaunchSettings("codex-gpt-6-luna-medium"), Placement.existing(f"id:{WORKSPACE}")),
            Registration(82, V42_TASK, "registered-agent", "worker-agent",
                         self.contract, CAMPAIGN_FP, LaunchSettings("codex-gpt-6-luna-medium"),
                         Placement.existing(f"id:{WORKSPACE}")),
            Registration(83, PRODUCER, "registered-agent", "worker-agent", DependencyContract(), CAMPAIGN_FP,
                         LaunchSettings("codex-gpt-6-luna-medium"), Placement.existing(f"id:{WORKSPACE}")),
        )

    # --- CampaignRuntime protocol -------------------------------------------------
    def registrations(self, run_id):
        if self.retry_limit:
            return tuple(replace(reg, retry_limit=self.retry_limit) if reg.task_id == DEPENDENT else reg
                         for reg in self.registrations_list)
        return self.registrations_list

    def gates(self, run_id, task_id):
        return Gates(operator_hold=task_id in self.operator_held, native_hold=task_id in self.native_held, host_hold=False,
                     policy_hold=False, task_dispatch_clear=True, source_ref="fixture-native-ledger")

    def evidence(self, reg):
        if self.proof == "missing":
            return EvaluationContext({}, {}, frozenset({VERIFIER, PRODUCER_ACTOR}), SCOPE)
        capsule = json.loads(json.dumps(self.fixture["capsule"]))
        if self.proof == "tampered_capsule":
            capsule["files"][0]["sha256"] = "0" * 64
        claimed = capsule["manifest_sha256"] if self.proof != "tampered_capsule" else _canonical_digest(
            {key: capsule[key] for key in ("schema", "commit", "tree", "files")})
        replayed = replay_capsule(capsule)
        verified_digest = replayed if replayed == self.fixture["capsule"]["manifest_sha256"] else None
        pin = reg.contract.pins[0] if reg.contract.pins else None
        if pin is None:
            return EvaluationContext({}, {}, frozenset({VERIFIER, PRODUCER_ACTOR}), SCOPE)
        source = {"wrong_source_v42": V42, "old_base": MAIN}.get(self.proof, PR_HEAD)
        fact = ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.SUCCEEDED,
                            evidence_id=f"evidence-{pin.id}", content_sha256=claimed,
                            schema_id=pin.schema_id, source_ref=source,
                            producer_actor_id=pin.producer_actor_id, scope=SCOPE)
        facts = {pin.id: fact}
        receipts = {}
        if verified_digest is not None:
            receipts[pin.id] = VerifierResult(
                pin.id, PRODUCER_ACTOR if self.proof == "self_attested" else VERIFIER,
                "e" * 64 if self.proof == "stale_contract" else reg.contract.fingerprint,
                pin.producer_task_id, fact.evidence_id, verified_digest, pin.schema_id, source,
                verified=self.proof != "unverified",
                scope=ScopeIdentity("project-1", "run_otherxx", "campaign-1")
                if self.proof == "cross_scope" else SCOPE)
        return EvaluationContext(facts, receipts, self.trusted_verifier_ids, SCOPE)

    def launch(self, reg, attempt_id, *, retry_of=None):
        return self.transport.start_task_worker(
            self.run_id, reg.task_id, reg.launch_settings, reg.placement, retry_of=retry_of,
            store_claim_id=attempt_id if retry_of is not None else None)

    def settled_failure_receipt(self, run_id, task_id, dispatch_id):
        # Authenticated only by Orca's retained worker-show record; any malformed or unsettled record holds.
        try:
            failure = self.transport.read_retained_worker_failure(run_id, task_id, dispatch_id)
        except orca_adapter.AdapterError:
            return None
        if failure is None:
            return None
        return SettledFailureReceipt(run_id, task_id, dispatch_id, "FAILED",
                                     f"orca-retained-failure:{failure.message_id}")

    def bind_launch(self, intent_id, attempt_id, outcome):
        intent = self.store.get_intent(intent_id)
        return self.store.bind_dispatch(intent_id, expected_version=intent.version, attempt_id=attempt_id,
                                        actual_dispatch_id=outcome.dispatch_id,
                                        authenticated_receipt_ref=f"orca-worker-start:{outcome.dispatch_id}")

    def reconcile_launch(self, intent_id, reg, attempt_id):
        # Fixture glue does not auto-bind a lost receipt; the controller holds on any exception.
        raise RuntimeError("fixture runtime holds unbound launch for independent reconciliation")

    def report_messages(self, run_id):
        # Real coordinator mailbox read (inbox --terminal run:<id>) plus retained failures for bound dispatches.
        rows = list(self.transport.read_coordinator_inbox(run_id, 100).rows)
        retained = []
        for reg in self.registrations_list:
            with sqlite3.connect(self.store.path) as con:
                intent_ids = [row[0] for row in con.execute("SELECT intent_id FROM intents WHERE task_id=?",
                                                             (reg.task_id,))]
            for intent_id in intent_ids:
                for event in self.store.events(intent_id):
                    if event.get("event_type") != "DISPATCH_BOUND":
                        continue
                    try:
                        failure = self.transport.read_retained_worker_failure(
                            run_id, reg.task_id, event["payload"]["dispatch_id"])
                    except orca_adapter.AdapterError:
                        continue
                    if failure is not None:
                        retained.append(failure)
        return tuple(rows) + tuple(retained)

    def delivery_context(self, run_id, registrations, message):
        # Routing uses the worker-supplied task and dispatch only to pick a candidate; the parser
        # then requires the Orca envelope and payload to equal the expected identity exactly.
        if isinstance(message, orca_adapter.RetainedWorkerFailure):
            task_id, dispatch_id = message.task_id, message.dispatch_id
        else:
            try:
                payload = json.loads(message["payload"])
            except (KeyError, TypeError, ValueError):
                return None
            task_id, dispatch_id = payload.get("taskId"), payload.get("dispatchId")
        reg = next((item for item in registrations if item.task_id == task_id), None)
        if reg is None:
            return None
        with sqlite3.connect(self.store.path) as con:
            row = con.execute(
                "SELECT intent_id, attempt_id FROM intents WHERE task_id=? AND dispatch_id=? "
                "AND state IN ('CLAIMED','DISPATCHED','UNKNOWN','FAILED') ORDER BY version DESC LIMIT 1",
                (reg.task_id, dispatch_id)).fetchone()
        if row is None:
            return None
        expected = Expected(run_id, reg.task_id, dispatch_id, reg.sender_handle, f"run:{run_id}",
                            frozenset(pin.id for pin in reg.contract.pins))
        return DeliveryContext(reg, expected, self.report_root, row[0], row[1])

    def remediation_rules(self):
        return self.rules


SELECTOR = {"state": "READY", "candidates": [{"issue": 80}, {"issue": 81}, {"issue": 82}]}
TASKS = [
    {"id": DEPENDENT, "status": "ready", "spec": "Issue 80 dependent work"},
    {"id": FREE, "status": "ready", "spec": "Unrelated ready work"},
    {"id": V42_TASK, "status": "ready", "spec": "V42 native owner gate"},
    {"id": PRODUCER, "status": "blocked", "spec": "Producer remediation target"},
]


class IssueEightyLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.orca = FakeOrcaBoundary(self.root, [dict(task) for task in TASKS])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def runtime(self, proof: str, operator_held=frozenset({V42_TASK})) -> FixtureCampaignRuntime:
        return FixtureCampaignRuntime(db=self.root / "admission.sqlite", orca=self.orca, fixture=self.fixture,
                                      proof=proof, operator_held=operator_held)

    def states(self, result) -> dict[int, str]:
        return {candidate.issue_number: candidate.state for candidate in result.candidates}

    def test_missing_prerequisite_allocates_nothing_and_unrelated_ready_task_still_runs(self) -> None:
        runtime = self.runtime("missing")
        result = run_live_selector_pass(selector_report=SELECTOR, runtime=runtime)
        self.assertEqual(self.states(result)[80], "permanent_orphaned")
        self.assertEqual(self.orca.start_calls(DEPENDENT), [])
        self.assertEqual(self.intent_count(runtime, DEPENDENT), 0)
        self.assertEqual(self.states(result)[81], "DISPATCHED")
        self.assertEqual(len(self.orca.start_calls(FREE)), 1)
        self.assertEqual(self.states(result)[82], "HELD")

    @staticmethod
    def intent_count(runtime, task_id):
        import sqlite3
        with sqlite3.connect(runtime.store.path) as con:
            return con.execute("SELECT COUNT(*) FROM intents WHERE task_id=?", (task_id,)).fetchone()[0]

    def test_valid_independent_proof_dispatches_original_task_once_and_replay_is_safe(self) -> None:
        first = run_live_selector_pass(selector_report=SELECTOR, runtime=self.runtime("valid"))
        self.assertEqual(self.states(first)[80], "DISPATCHED")
        calls = self.orca.start_calls(DEPENDENT)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--retry-of", calls[0])
        dispatches = [d for d in self.orca.state()["dispatches"] if d["task_id"] == DEPENDENT]
        self.assertEqual(len(dispatches), 1)
        argv = calls[0]
        self.assertEqual(argv[argv.index("--task") + 1], DEPENDENT)
        self.assertEqual(argv[argv.index("--run") + 1], RUN)
        self.assertEqual(argv[argv.index("--worktree") + 1], f"id:{WORKSPACE}")
        self.assertEqual(argv[argv.index("--from") + 1], HANDLE)
        self.assertEqual(argv[argv.index("--environment") + 1], "local")
        import sqlite3
        with sqlite3.connect(self.root / "admission.sqlite") as con:
            bound = con.execute("SELECT state, dispatch_id FROM intents WHERE task_id=?", (DEPENDENT,)).fetchall()
        # The store binds the Orca dispatch ID to the exact attempt and keeps CLAIMED; DISPATCHED is a later result state.
        self.assertEqual(bound, [("CLAIMED", dispatches[0]["id"])])
        # Restart: a fresh store and runtime over the same durable file must not relaunch.
        replay = run_live_selector_pass(selector_report=SELECTOR, runtime=self.runtime("valid"))
        self.assertNotEqual(self.states(replay)[80], "DISPATCHED")
        self.assertEqual(self.states(first)[82], "HELD")
        self.assertEqual(len(self.orca.start_calls(DEPENDENT)), 1)
        self.assertEqual(len([d for d in self.orca.state()["dispatches"] if d["task_id"] == DEPENDENT]), 1)

    def test_invalid_proofs_never_allocate_or_dispatch(self) -> None:
        for proof in ("tampered_capsule", "stale_contract", "cross_scope", "self_attested",
                      "wrong_source_v42", "old_base", "unverified"):
            with self.subTest(proof=proof):
                root = self.root / proof
                root.mkdir()
                self.orca = FakeOrcaBoundary(root, [dict(task) for task in TASKS])
                result = run_live_selector_pass(selector_report=SELECTOR, runtime=self.runtime(proof))
                self.assertNotEqual(self.states(result)[80], "DISPATCHED")
                self.assertEqual(self.orca.start_calls(DEPENDENT), [])

    def test_v42_operator_hold_keeps_the_native_gate_pending(self) -> None:
        result = run_live_selector_pass(selector_report=SELECTOR, runtime=self.runtime("valid"))
        self.assertEqual(self.states(result)[82], "HELD")
        self.assertEqual(self.orca.start_calls(V42_TASK), [])


if __name__ == "__main__":
    unittest.main()


PR_HEAD_TREE = "4359d724e48cc5878f00747850dedf0fbcb369af"

HELPER = "14d140557d8b1097fa87866f8b3485c2d13d4abf"

FIVE_PATHS = [
    "services/company_discovery/ats_enrollment.py",
    "services/company_discovery/flywheel.py",
    "tests/integration/test_aggregator_bootstrap_worker.py",
    "tests/integration/test_verified_domain_feed_lineage_079.py",
    "tests/integration/test_verified_domain_feed_lineage_079_postgres.py",
]


def _load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _manifest_digest(body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


class DependencyAdmissionCapsuleFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = _load()
        cls.text = FIXTURE.read_text(encoding="utf-8")

    def test_schema_and_requirement_identity(self) -> None:
        self.assertEqual(self.fixture["schema_version"], 1)
        self.assertEqual(self.fixture["fixture_id"], "issue_80_capsule_binding")
        self.assertEqual(self.fixture["requirement"], {"id": "MJ-REQ-079", "issue": 80,
                                                       "area": "company_ats_discovery", "priority": "P2"})

    def test_exact_historical_revisions_are_pinned(self) -> None:
        self.assertEqual(self.fixture["main"]["commit"], MAIN)
        self.assertEqual(self.fixture["pr_1618"]["head"]["commit"], PR_HEAD)
        self.assertEqual(self.fixture["pr_1618"]["head"]["tree"], PR_HEAD_TREE)
        self.assertEqual(self.fixture["pr_1618"]["base_ref"], "main")
        self.assertEqual(self.fixture["retained_helper"]["commit"]["commit"], HELPER)
        self.assertEqual(self.fixture["v42_source"]["commit"]["commit"], V42)

    def test_capsule_is_bound_to_pr_head_and_covers_exactly_five_paths(self) -> None:
        cap = self.fixture["capsule"]
        self.assertEqual(cap["schema"], "mjobs.source_capsule.v1")
        self.assertEqual(cap["commit"], PR_HEAD)
        self.assertEqual(cap["tree"], PR_HEAD_TREE)
        self.assertEqual([entry["path"] for entry in cap["files"]], sorted(FIVE_PATHS))
        for entry in cap["files"]:
            self.assertEqual(entry["mode"], "100644")
            self.assertRegex(entry["blob"], r"^[0-9a-f]{40}$")
            self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
            self.assertIsInstance(entry["bytes"], int)

    def test_manifest_digest_recomputes_from_fixture_alone(self) -> None:
        cap = self.fixture["capsule"]
        body = {key: cap[key] for key in ("schema", "commit", "tree", "files")}
        self.assertEqual(_manifest_digest(body), cap["manifest_sha256"])

    def test_offline_capsule_result_is_calculated_and_scoped(self) -> None:
        offline = self.fixture["capsule"]["offline_verification"]
        self.assertEqual(offline["status"], "CALCULATED_PASS")
        self.assertIn("exactly the five source/test blobs", offline["scope"])

    def test_v42_shares_five_blobs_but_not_tree_with_pr_head(self) -> None:
        v42 = self.fixture["v42_source"]
        self.assertFalse(v42["five_path_blobs_equal_pr_head"])
        self.assertTrue(v42["five_path_blobs_equal_pre_refresh_head"])
        self.assertFalse(v42["tree_equal_pr_head"])

    def test_helper_is_absent_from_main_and_pr_head(self) -> None:
        helper = self.fixture["retained_helper"]
        self.assertFalse(helper["present_on_main"])
        self.assertFalse(helper["present_on_pr_head"])
        self.assertEqual(set(helper["files"]), {"tools/verification/source_capsule.py",
                                                "tests/unit/test_source_capsule.py"})

    def test_controls_record_one_pass_and_only_rejections(self) -> None:
        controls = {c["id"]: c for c in self.fixture["controls"]}
        self.assertEqual(set(controls), {"positive_pr_head", "wrong_ref_main_commit",
                                         "wrong_ref_v42_commit_same_blobs", "tampered_sha256_no_redigest",
                                         "tampered_sha256_redigested", "tampered_blob_redigested"})
        self.assertEqual(controls["positive_pr_head"]["observed_verdict"], "pass")
        self.assertEqual(controls["positive_pr_head"]["observed_errors"], [])
        for cid, control in controls.items():
            if cid == "positive_pr_head":
                continue
            self.assertEqual(control["observed_verdict"], "reject", cid)
            self.assertTrue(control["observed_errors"], cid)

    def test_gates_are_pending_and_independent(self) -> None:
        gates = self.fixture["gates"]
        self.assertEqual(gates["helper_capsule_proof"]["status"], "BLOCKED_MISSING")
        self.assertEqual(gates["v42_owner_native_admission"]["status"], "NOT_GRANTED")
        self.assertEqual(gates["v42_owner_native_admission"]["independent_of"], "helper_capsule_proof")

    def test_unrun_evidence_is_not_claimed_as_passing(self) -> None:
        not_run = self.fixture["not_run"]
        self.assertEqual(not_run["postgresql_witness"]["status"], "NOT_RUN")
        self.assertEqual(not_run["full_runtime_archive"]["status"], "UNKNOWN_NOT_RECOVERED")
        self.assertEqual(not_run["receipt"]["status"], "UNKNOWN_NOT_RECOVERED")

    def test_fixture_contains_no_private_or_worktree_specific_data(self) -> None:
        for pattern in (r"[A-Za-z]:\\", r"/Users/", r"@", r"orca_session", r"ctx_", r"chat-scratch", r"Dylan"):
            self.assertIsNone(re.search(pattern, self.text), pattern)


if __name__ == "__main__":
    unittest.main()


SELECTOR_WITHOUT_TARGET = {"state": "READY", "candidates": [{"issue": 80}, {"issue": 81}, {"issue": 82}]}
SELECTOR_WITH_TARGET = {"state": "READY", "candidates": [{"issue": 80}, {"issue": 81}, {"issue": 82},
                                                         {"issue": 83}]}


class IssueEightyRemediationTests(unittest.TestCase):
    """Worker reportPath delivery, remediation while proof is genuinely missing, and same-task resume.

    The runtime proof is a per-pass fact: a pass that reports or remediates runs with proof missing,
    and the resume pass supplies exact independent evidence for the same task.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.orca = FakeOrcaBoundary(self.root, [dict(task) for task in TASKS])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def runtime(self, proof: str = "valid", native_held: frozenset[str] = frozenset()) -> FixtureCampaignRuntime:
        return FixtureCampaignRuntime(db=self.root / "admission.sqlite", orca=self.orca, fixture=self.fixture,
                                      proof=proof, operator_held=frozenset({V42_TASK}),
                                      report_root=self.reports, native_held=native_held)

    def dispatch_ids(self, task_id: str) -> list[str]:
        return [d["id"] for d in self.orca.state()["dispatches"] if d["task_id"] == task_id]

    def post_report(self, message_id: str, sequence: int, dispatch_id: str, name: str,
                    envelope_dispatch: str | None = None, dependency: str = PIN_ID) -> None:
        envelope = {"schema": "mjobs.orca_blocker_report", "version": 1, "run_id": RUN,
                    "task_id": DEPENDENT, "dispatch_id": envelope_dispatch or dispatch_id,
                    "class": "permanent_missing_evidence", "missing_dependencies": [dependency],
                    "evidence_refs": [{"type": "repo_path",
                                       "value": "docs/evidence/2026-12-14-mj-req-079-verified-domain-lineage.json"}],
                    "recommended_action": "wait",
                    "summary": "The capsule binding proof is not yet present for the dispatched worker."}
        (self.reports / name).write_text(json.dumps(envelope), encoding="utf-8")
        payload = {"taskId": DEPENDENT, "dispatchId": dispatch_id, "outcome": "failed", "reportPath": name}
        # Current runtime: a blocker is admissible only for a FAILED attempt, so the worker's report and its
        # settled failure arrive together (the failure is retained by Orca as lastFailure).
        self.orca.post(live_inbox_row(message_id, sequence, "worker-agent", payload))
        self.orca.fail_dispatch(dispatch_id, message_id, name)

    def intent_states(self, task_id: str) -> list[str]:
        with sqlite3.connect(self.root / "admission.sqlite") as con:
            return [row[0] for row in con.execute("SELECT state FROM intents WHERE task_id=?", (task_id,))]

    def first_dispatch(self) -> str:
        run_live_selector_pass(selector_report=SELECTOR_WITHOUT_TARGET, runtime=self.runtime("valid"))
        ids = self.dispatch_ids(DEPENDENT)
        self.assertEqual(len(ids), 1)
        return ids[0]

    def test_repeated_reports_create_one_remediation_and_dispatch_the_target_once(self) -> None:
        dispatch = self.first_dispatch()
        self.post_report("msg_rptA0001", 1, dispatch, "report-a.json")
        first = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual((first.reports_ingested, first.remediations_created), (1, 1))
        self.assertEqual(self.intent_states(PRODUCER), ["PENDING"])
        self.assertEqual(self.orca.start_calls(PRODUCER), [])
        self.orca.set_status(PRODUCER, "ready")
        self.post_report("msg_rptB0002", 2, dispatch, "report-b.json")
        second = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual((second.reports_ingested, second.remediations_created), (1, 0))
        self.assertEqual(self.intent_states(PRODUCER), ["CLAIMED"])
        self.assertEqual(len(self.orca.start_calls(PRODUCER)), 1)
        self.assertEqual(len(self.dispatch_ids(PRODUCER)), 1)
        third = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        restarted = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual((third.remediations_created, restarted.remediations_created), (0, 0))
        self.assertEqual(len(self.orca.start_calls(PRODUCER)), 1)
        self.assertEqual(len(self.intent_states(PRODUCER)), 1)

    def test_late_eligibility_after_recorded_report_creates_remediation(self) -> None:
        dispatch = self.first_dispatch()
        self.post_report("msg_rptL0001", 1, dispatch, "report-l.json")
        early = run_live_selector_pass(selector_report=SELECTOR_WITHOUT_TARGET, runtime=self.runtime("missing"))
        self.assertEqual((early.reports_ingested, early.remediations_created), (1, 0))
        self.orca.set_status(PRODUCER, "ready")
        late = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual(late.remediations_created, 1)
        self.assertEqual(len(self.orca.start_calls(PRODUCER)), 1)

    def test_aged_out_recorded_report_still_creates_remediation_after_restart(self) -> None:
        dispatch = self.first_dispatch()
        self.post_report("msg_rptG0001", 1, dispatch, "report-g.json")
        run_live_selector_pass(selector_report=SELECTOR_WITHOUT_TARGET, runtime=self.runtime("missing"))
        self.orca.age_out_inbox()
        self.orca.set_status(PRODUCER, "ready")
        restarted = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual(restarted.remediations_created, 1)
        self.assertEqual(len(self.orca.start_calls(PRODUCER)), 1)

    def test_aged_out_inbox_after_durable_remediation_dispatches_target_once_after_restart(self) -> None:
        dispatch = self.first_dispatch()
        self.post_report("msg_rptA0001", 1, dispatch, "report-a.json")
        run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.orca.age_out_inbox()
        self.orca.set_status(PRODUCER, "ready")
        result = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual(result.reports_ingested, 0)
        self.assertEqual(len(self.orca.start_calls(PRODUCER)), 1)
        self.assertEqual(len(self.dispatch_ids(PRODUCER)), 1)

    def test_zero_first_dispatch_remediates_then_resumes_same_task_once_with_fresh_evidence(self) -> None:
        # No worker ever ran for the dependent task: its proof is genuinely missing, so nothing is allocated.
        missing = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual(self.states_of(missing)[80], "permanent_orphaned")
        self.assertEqual((missing.remediations_created, self.intent_states(DEPENDENT)), (1, []))
        self.assertEqual(self.orca.start_calls(DEPENDENT), [])
        self.assertEqual(self.intent_states(PRODUCER), ["PENDING"])
        # The producer runs under its remediation intent; the dependent task is still unallocated.
        self.orca.set_status(PRODUCER, "ready")
        producer_run = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual(len(self.orca.start_calls(PRODUCER)), 1)
        self.assertEqual((producer_run.remediations_created, self.orca.start_calls(DEPENDENT)), (0, []))
        # Exact independent evidence now verifies the prerequisite; the same dependent task resumes once.
        self.orca.set_status(PRODUCER, "completed")
        resume = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertEqual(self.states_of(resume)[80], "DISPATCHED")
        calls = self.orca.start_calls(DEPENDENT)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--retry-of", calls[0])
        self.assertEqual(self.states_of(resume)[82], "HELD")
        self.assertEqual(self.orca.start_calls(V42_TASK), [])
        again = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertNotEqual(self.states_of(again)[80], "DISPATCHED")
        self.assertEqual(len(self.orca.start_calls(DEPENDENT)), 1)
        self.assertEqual(len(self.dispatch_ids(DEPENDENT)), 1)

    def test_worker_reported_failed_attempt_is_not_resumed_without_a_settled_failure_proof(self) -> None:
        # The dependent task was dispatched with valid proof; the worker then reports a failed attempt
        # after its prerequisite is genuinely missing. The bound dispatch cannot be retried here.
        dispatch = self.first_dispatch()
        self.orca.set_status(DEPENDENT, "failed")
        self.post_report("msg_rptF0001", 1, dispatch, "report-f.json")
        reported = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual((reported.reports_ingested, reported.remediations_created), (1, 1))
        self.orca.set_status(PRODUCER, "ready")
        run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual(len(self.orca.start_calls(PRODUCER)), 1)
        resumed = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertNotEqual(self.states_of(resumed)[80], "DISPATCHED")
        self.assertEqual(len(self.orca.start_calls(DEPENDENT)), 1)
        # The worker's failure is genuinely settled (retained by Orca), so the attempt is FAILED; with retry_limit 0
        # no resume is authorized, and no second dispatch exists.
        self.assertEqual(self.intent_states(DEPENDENT), ["FAILED"])
        self.assertEqual(len(self.dispatch_ids(DEPENDENT)), 1)

    def test_native_hold_on_v42_persists_after_helper_clears(self) -> None:
        missing = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual(self.states_of(missing)[82], "HELD")
        self.orca.set_status(PRODUCER, "completed")
        cleared = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET,
                                         runtime=self.runtime("valid", native_held=frozenset({V42_TASK})))
        self.assertEqual(self.states_of(cleared)[82], "HELD")
        self.assertEqual(self.orca.start_calls(V42_TASK), [])
        self.assertEqual(self.intent_states(V42_TASK), [])

    def states_of(self, result) -> dict[int, str]:
        return {candidate.issue_number: candidate.state for candidate in result.candidates}

    def blocker_events(self, task_id: str) -> list[str]:
        with sqlite3.connect(self.root / "admission.sqlite") as con:
            return [row[0] for row in con.execute(
                "SELECT e.event_type FROM events e JOIN intents i ON e.intent_id = i.intent_id WHERE i.task_id=?",
                (task_id,))]

    def test_parser_rejects_report_bound_to_another_dispatch_and_creates_nothing(self) -> None:
        dispatch = self.first_dispatch()
        self.post_report("msg_rptX0001", 1, dispatch, "report-x.json", envelope_dispatch="ctx_otherdispatch1")
        result = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual((result.reports_ingested, result.report_conflicts), (0, 0))
        # The misbound envelope is never journaled as a blocker. The attempt's settled FAILED state is separate.
        self.assertNotIn("ORCA_BLOCKER_REPORT", self.blocker_events(DEPENDENT))
        self.assertEqual(self.orca.start_calls(PRODUCER), [])

    def test_parser_rejects_unknown_dependency_identifier(self) -> None:
        dispatch = self.first_dispatch()
        self.post_report("msg_rptU0001", 1, dispatch, "report-u.json", dependency="not-a-pinned-proof")
        result = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual(result.reports_ingested, 0)
        # The unknown identifier is never journaled. Remediation for the genuinely missing pinned proof comes only
        # from the dependency evaluation, never from the rejected report.
        self.assertNotIn("ORCA_BLOCKER_REPORT", self.blocker_events(DEPENDENT))

    def test_stale_report_with_currently_valid_proof_creates_no_remediation(self) -> None:
        # The journal is an obligation to re-check, not proof the prerequisite is still missing.
        dispatch = self.first_dispatch()
        self.post_report("msg_rptV0001", 1, dispatch, "report-v.json")
        result = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertEqual((result.reports_ingested, result.remediations_created), (1, 0))
        self.assertEqual(self.intent_states(PRODUCER), [])
        self.assertEqual(self.orca.start_calls(PRODUCER), [])


class _Clock:
    """Injected store clock: deterministic time for the stored retry backoff."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class IssueEightyPostWorkerRetryTests(unittest.TestCase):
    """Post-worker control: a recorded attempt that settles FAILED after a structured missing-prerequisite
    report is retried exactly once on the original task, only after exact independent evidence and the
    stored backoff. The controller, store, adapter and parser are real; only the Orca process is faked."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.orca = FakeOrcaBoundary(self.root, [dict(task) for task in TASKS])
        self.clock = _Clock(1_800_000_000.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def runtime(self, proof: str = "valid", native_held: frozenset[str] = frozenset()) -> FixtureCampaignRuntime:
        return FixtureCampaignRuntime(db=self.root / "admission.sqlite", orca=self.orca, fixture=self.fixture,
                                      proof=proof, operator_held=frozenset({V42_TASK}),
                                      report_root=self.reports, native_held=native_held, clock=self.clock,
                                      retry_limit=1)

    def states_of(self, result) -> dict[int, str]:
        return {candidate.issue_number: candidate.state for candidate in result.candidates}

    def dispatch_ids(self, task_id: str) -> list[str]:
        return [d["id"] for d in self.orca.state()["dispatches"] if d["task_id"] == task_id]

    def intent_row(self, task_id: str) -> dict:
        with sqlite3.connect(self.root / "admission.sqlite") as con:
            con.row_factory = sqlite3.Row
            return dict(con.execute("SELECT * FROM intents WHERE task_id=?", (task_id,)).fetchone())

    def retry_starts(self) -> list[list[str]]:
        return [call for call in self.orca.start_calls(DEPENDENT) if "--retry-of" in call]

    def post_report(self, message_id: str, sequence: int, dispatch_id: str, name: str) -> None:
        envelope = {"schema": "mjobs.orca_blocker_report", "version": 1, "run_id": RUN,
                    "task_id": DEPENDENT, "dispatch_id": dispatch_id,
                    "class": "permanent_missing_evidence", "missing_dependencies": [PIN_ID],
                    "evidence_refs": [{"type": "repo_path",
                                       "value": "docs/evidence/2026-12-14-mj-req-079-verified-domain-lineage.json"}],
                    "recommended_action": "wait",
                    "summary": "The capsule binding proof is not yet present for the dispatched worker."}
        (self.reports / name).write_text(json.dumps(envelope), encoding="utf-8")
        payload = {"taskId": DEPENDENT, "dispatchId": dispatch_id, "outcome": "failed", "reportPath": name}
        # Current runtime: a blocker is admissible only for a FAILED attempt, so the worker's report and its
        # settled failure arrive together (the failure is retained by Orca as lastFailure).
        self.orca.post(live_inbox_row(message_id, sequence, "worker-agent", payload))
        self.orca.fail_dispatch(dispatch_id, message_id, name)

    def failed_attempt(self) -> str:
        """Legitimate recorded attempt; its worker reports a missing prerequisite and settles FAILED."""
        run_live_selector_pass(selector_report=SELECTOR_WITHOUT_TARGET, runtime=self.runtime("valid"))
        (dispatch,) = self.dispatch_ids(DEPENDENT)
        # The report row and Orca's retained failure arrive together; the pass journals FAILED from the retained
        # record and records the blocker against it.
        self.post_report("msg_rptP0001", 1, dispatch, "report-p.json")
        reported = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.assertEqual((reported.reports_ingested, reported.remediations_created), (1, 1))
        self.orca.set_status(PRODUCER, "ready")
        run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("missing"))
        self.orca.set_status(PRODUCER, "completed")
        row = self.intent_row(DEPENDENT)
        self.assertEqual((row["state"], row["dispatch_id"]), ("FAILED", dispatch))
        return dispatch

    def test_exact_independent_evidence_retries_original_task_once_after_backoff(self) -> None:
        first = self.failed_attempt()
        # Uncertain or wrong proofs never authorize a retry and leave the failed attempt held.
        for proof in ("missing", "wrong_source_v42", "self_attested", "stale_contract", "cross_scope",
                      "unverified", "tampered_capsule"):
            run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime(proof))
            self.assertEqual(self.intent_row(DEPENDENT)["state"], "FAILED", proof)
            self.assertEqual(self.dispatch_ids(DEPENDENT), [first], proof)
        self.assertEqual(self.retry_starts(), [])
        # Exact evidence authorizes one retry, but the stored backoff holds the claim.
        held = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertEqual(self.intent_row(DEPENDENT)["state"], "PENDING")
        self.assertGreater(self.intent_row(DEPENDENT)["next_attempt_at"], self.clock())
        self.assertEqual(self.retry_starts(), [])
        self.assertNotEqual(self.states_of(held)[80], "DISPATCHED")
        self.clock.now += 1
        resumed = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertEqual(self.states_of(resumed)[80], "DISPATCHED")
        starts = self.retry_starts()
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0][starts[0].index("--retry-of") + 1], first)
        second = self.intent_row(DEPENDENT)["dispatch_id"]
        self.assertEqual((self.dispatch_ids(DEPENDENT), self.intent_row(DEPENDENT)["retry_of_dispatch_id"]),
                         ([first, second], first))
        # Restart (fresh runtime), duplicate report and later passes never dispatch again.
        self.post_report("msg_rptP0001", 2, first, "report-p.json")
        self.clock.now += 3600
        again = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertNotEqual(self.states_of(again)[80], "DISPATCHED")
        self.assertEqual(len(self.retry_starts()), 1)
        self.assertEqual(self.dispatch_ids(DEPENDENT), [first, second])
        self.assertEqual(self.states_of(again)[82], "HELD")
        self.assertEqual(self.orca.start_calls(V42_TASK), [])
        with sqlite3.connect(self.root / "admission.sqlite") as con:
            events = [row[0] for row in con.execute(
                "SELECT event_type FROM events WHERE intent_id=? ORDER BY rowid", (self.intent_row(DEPENDENT)["intent_id"],))]
        self.assertIn("SETTLED_FAILURE_RETRY_AUTHORIZED", events)

    def test_settled_failure_with_residual_resources_is_not_retried(self) -> None:
        first = self.failed_attempt()
        self.orca.settle_dispatch(first, "failed", "failed", residual=[{"kind": "worktree", "id": WORKSPACE}])
        run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertEqual(self.intent_row(DEPENDENT)["state"], "FAILED")
        self.assertEqual(self.retry_starts(), [])

    def test_unsettled_lifecycle_is_not_retried(self) -> None:
        first = self.failed_attempt()
        self.orca.settle_dispatch(first, "completed", "failed")
        run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertEqual(self.intent_row(DEPENDENT)["state"], "FAILED")
        self.assertEqual(self.retry_starts(), [])

    def test_failed_task_null_dispatch_retries_same_task_once_and_duplicates_stay_bounded(self) -> None:
        # Current controller: a failed task with null dispatchId is admitted only through its exact durable
        # FAILED attempt. Valid evidence authorizes one retry_of on the original task; backoff then holds it.
        first = self.failed_attempt()
        self.assertEqual(next(t["status"] for t in self.orca.state()["tasks"] if t["id"] == DEPENDENT), "failed")
        run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertEqual(self.intent_row(DEPENDENT)["state"], "PENDING")
        self.assertEqual(self.retry_starts(), [])
        self.clock.now += 1
        resumed = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        self.assertEqual(self.states_of(resumed)[80], "DISPATCHED")
        starts = self.retry_starts()
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0][starts[0].index("--retry-of") + 1], first)
        second = self.intent_row(DEPENDENT)["dispatch_id"]
        self.assertEqual(self.dispatch_ids(DEPENDENT), [first, second])
        # Bounded duplicates: repeated passes and a restart never add another dispatch.
        for _ in range(2):
            self.clock.now += 3600
            again = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
            self.assertNotEqual(self.states_of(again)[80], "DISPATCHED")
        self.assertEqual(len(self.retry_starts()), 1)
        self.assertEqual(self.dispatch_ids(DEPENDENT), [first, second])

    def test_failed_task_without_durable_failure_is_blocked_not_retried(self) -> None:
        run_live_selector_pass(selector_report=SELECTOR_WITHOUT_TARGET, runtime=self.runtime("valid"))
        (first,) = self.dispatch_ids(DEPENDENT)
        self.orca.set_status(DEPENDENT, "failed")
        result = run_live_selector_pass(selector_report=SELECTOR_WITH_TARGET, runtime=self.runtime("valid"))
        # A failed task with no durable FAILED attempt is held at readback; it is never admitted for retry.
        self.assertEqual(self.states_of(result)[80], "HELD_RETRY_READBACK")
        self.assertEqual(self.dispatch_ids(DEPENDENT), [first])
        self.assertEqual(self.retry_starts(), [])



FIRST_PARTY_STUB = r'''
import hashlib, json, os, sys
state_path, log_path = os.environ["FAKE_ORCA_STATE"], os.environ["FAKE_ORCA_LOG"]
argv = sys.argv[1:]
with open(log_path, "a", encoding="utf-8") as log:
    log.write(json.dumps(argv) + "\n")
state = json.load(open(state_path, encoding="utf-8"))
RUN = state["run"]
WS = state["workspace"]
TERMINAL_STATUSES = ("failed", "completed")


def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None


def save():
    with open(state_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, sort_keys=True)


def reply(result):
    save()
    sys.stdout.write(json.dumps({"ok": True, "result": result}))
    sys.exit(0)


def fail(code, message):
    save()
    sys.stdout.write(json.dumps({"ok": False, "error": {"code": code, "message": message}}))
    sys.exit(1)


def dispatches_for(task):
    return [d for d in state["dispatches"] if d["task_id"] == task]


def worker_row(d):
    active = d["status"] not in TERMINAL_STATUSES
    return {"dispatchId": d["id"], "taskId": d["task_id"], "runId": RUN,
            "terminalState": "active" if active else "retained",
            "workerState": d.get("worker_state", "ready"), "dispatchStatus": d["status"],
            "agentTerminalHandle": None, "coordinatedFrom": None,
            "projection": {"dispatchId": d["id"]}, "resource": None}


def page_of(rows):
    return {"limit": 100, "total": len(rows), "hasMore": False, "nextCursor": None}


op = argv[1]
if "--run" in argv and opt("--run") != RUN:
    fail("not_found", "run is not in the stub scope")
if op == "task-list":
    tasks = []
    for t in state["tasks"]:
        latest = dispatches_for(t["id"])
        tasks.append({"id": t["id"], "run_id": RUN, "status": t["status"], "spec": t["spec"],
                      "task_title": t["id"], "dispatchId": None if t["status"] in ("failed",) or not latest
                      else latest[-1]["id"]})
    reply({"runId": RUN, "legacyReadOnly": False, "tasks": tasks, "count": len(tasks)})
if op == "dispatch-show":
    live = dispatches_for(opt("--task"))
    if not live:
        reply({"dispatch": None})
    d = live[-1]
    reply({"dispatch": {"id": d["id"], "run_id": RUN, "task_id": d["task_id"], "status": d["status"],
                        "retry_of_dispatch_id": d.get("retry_of")}})
if op == "worker-show":
    d = next((x for x in state["dispatches"] if x["id"] == opt("--dispatch")), None)
    if d is None:
        fail("not_found", "dispatch not found")
    dispatch = {"id": d["id"], "runId": RUN, "taskId": d["task_id"], "status": d["status"],
                "createdAt": d.get("createdAt", "2026-12-16T06:00:00.000Z"), "retryOfDispatchId": d.get("retry_of"),
                "assigneeHandle": d.get("assignee")}
    if d.get("last_failure") is not None:
        dispatch["lastFailure"] = d["last_failure"]
    reply({"dispatch": dispatch,
           "worker": {"dispatchId": d["id"], "state": d.get("worker_state", "ready"), "stage": "settled",
                      "worktreeId": WS, "residualResources": d.get("residual", []),
                      "startOptions": {"resolvedWorktreeId": WS}}})
if op == "worker-list":
    rows = [worker_row(d) for d in state["dispatches"]]
    if opt("--terminal-state") == "active":
        rows = [r for r in rows if r["terminalState"] == "active"]
    counts = {}
    for r in rows:
        counts[r["terminalState"]] = counts.get(r["terminalState"], 0) + 1
    reply({"workers": rows, "scope": {"source": "flag", "run": RUN}, "page": page_of(rows),
           "counts": counts, "warnings": []})
if op == "inbox":
    if opt("--terminal") != "run:" + RUN:
        fail("invalid_argument", "stub only serves the coordinator terminal inbox")
    rows = [r for r in state["inbox"] if r["run_id"] == RUN]
    reply({"messages": rows, "count": len(rows)})
if op == "worker-start":
    task = opt("--task")
    if opt("--run") != RUN or opt("--worktree") != WS:
        fail("invalid_argument", "placement or run does not match the stub scope")
    seq = len(state["dispatches"]) + 1
    dispatch_id = "ctx_" + hashlib.sha256(f"{task}:{seq}".encode()).hexdigest()[:12]
    state["dispatches"].append({"id": dispatch_id, "task_id": task, "status": "dispatched",
                                "worker_state": "ready", "createdAt": "2026-12-16T07:00:00.000Z",
                                "retry_of": opt("--retry-of"), "assignee": state.get("assignees", {}).get(task, "worker-" + task),
                                "residual": [], "last_failure": None})
    for t in state["tasks"]:
        if t["id"] == task:
            t["status"] = "dispatched"
    reply({"runId": RUN, "taskId": task, "dispatchId": dispatch_id, "state": "ready",
           "effects": [{"kind": "worktree", "id": WS}], "keptOpen": False})
fail("invalid_argument", "unsupported stub operation: " + str(op))
'''

# ---------------------------------------------------------------------------
# Ordinary-local first-party scenario (production CLI, actual runtime, recording external Orca stub).
#
# Test-only boundaries: the external Orca process runner (a recording Python stub that answers the
# adapter's JSON shapes), the Project #1 selector input (live_snapshot and evaluate), and the
# campaign-scoped reports written under the checkout's reports/ directory and removed afterwards.
# The runtime, config validator, SQLite store, controller, gates, parser and adapter are production code.

ORD_RUN = "run_ord80abcd"
ORD_DEP, ORD_FREE, ORD_V42, ORD_HELPER = "task_dep801", "task_free81", "task_v42g82", "task_helper80"
ORD_SCHEMA_PROD, ORD_VSCH, ORD_VART = "task_schema84", "task_vsch85", "task_vart86"
ORD_SCHEMA_ID = "mjobs.source_capsule.v1"
ORD_REPORT_FILES = ("reports/ord-capsule-schema.json", "reports/ord-capsule-80.json",
                    "reports/ord-proof-schema.json", "reports/ord-proof-artifact.json",
                    "reports/ord-blocker-dep80.json")


def _ord_config(workspace: str, schema_sha: str, capsule_sha: str) -> dict:
    launch = {"profile": "codex-gpt-6-luna-medium", "timeout_ms": 120000}

    def registration(issue, task, actor, execution_class, pins):
        return {"issue_number": issue, "task_id": task, "actor_id": actor, "sender_handle": f"worker-{issue}",
                "retry_limit": 1, "placement": {"kind": "existing", "workspace_id": workspace},
                "launch_settings": launch, "contract": {"pins": pins}, "execution_class": execution_class}

    schema_pin = {"id": "capsule-schema", "kind": "schema", "producer_task_id": ORD_SCHEMA_PROD,
                  "producer_actor_id": "schema-agent", "content_sha256": schema_sha, "schema_id": ORD_SCHEMA_ID}
    artifact_pin = {"id": "capsule-binding-proof", "kind": "artifact", "producer_task_id": ORD_HELPER,
                    "producer_actor_id": "helper-agent", "content_sha256": capsule_sha,
                    "schema_id": ORD_SCHEMA_ID, "depends_on": ["capsule-schema"]}
    return {
        "schema_version": 1, "project": "MulattoTech/MJobs", "repo_id": "id:repo_mjobs_80",
        "run_id": ORD_RUN, "item_number": 59, "campaign_id": "campaign-80", "coordinator_handle": "coordinator-80",
        "registrations": [
            registration(80, ORD_DEP, "dep-actor", "ordinary_local", [schema_pin, artifact_pin]),
            registration(81, ORD_FREE, "free-actor", "ordinary_local", []),
            registration(82, ORD_V42, "v42-actor", "native_required", []),
            registration(83, ORD_HELPER, "helper-agent", "operator_required", []),
        ],
        "approved_verifiers": [
            {"pin_id": "capsule-schema", "task_id": ORD_VSCH, "dispatch_id": "ctx_vsch85ab",
             "actor_id": "verify-schema-agent", "run_id": ORD_RUN, "workspace_id": workspace},
            {"pin_id": "capsule-binding-proof", "task_id": ORD_VART, "dispatch_id": "ctx_vart86ab",
             "actor_id": "verify-art-agent", "run_id": ORD_RUN, "workspace_id": workspace},
        ],
        "evidence_sources": [
            {"pin_id": "capsule-schema", "kind": "schema", "producer_task_id": ORD_SCHEMA_PROD,
             "producer_dispatch_id": "ctx_schema84ab", "workspace_id": workspace, "verifier_id": ORD_VSCH,
             "verifier_report_path": "reports/ord-proof-schema.json",
             "relative_path": "reports/ord-capsule-schema.json", "proof_type": "schema_conformance"},
            {"pin_id": "capsule-binding-proof", "kind": "artifact", "producer_task_id": ORD_HELPER,
             "producer_dispatch_id": "ctx_helper83ab", "workspace_id": workspace, "verifier_id": ORD_VART,
             "verifier_report_path": "reports/ord-proof-artifact.json",
             "relative_path": "reports/ord-capsule-80.json", "proof_type": "artifact_sha256"},
        ],
        # One remediation rule per dependency: two rules mapped to one target create a durable conflict.
        "remediation_rules": [
            {"blocker_class": "temporary_missing_evidence", "dependency_id": "capsule-binding-proof",
             "target_issue_number": 83, "target_task_id": ORD_HELPER, "retry_limit": 1},
        ],
        "gate_policy": {"operator_hold": False, "native_hold": False, "host_hold": False, "policy_hold": False},
    }


class HistoricalCapsuleGitReverificationTests(unittest.TestCase):
    """Re-verify the historical five-path capsule against retained local Git objects (no network, no PostgreSQL).

    Each path's blob id and sha256 are recomputed from raw object bytes and compared with the fixture; the capsule
    tree must be the PR-head tree and must not be the V42 tree (a wrong-V42 source is rejected).
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.repo = Path(rt_mod.__file__).resolve().parents[2]
        cls.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def _git(self, *args: str) -> bytes:
        result = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def test_five_capsule_blobs_recompute_from_retained_pr_head_objects(self) -> None:
        capsule = self.fixture["capsule"]
        pr_head = capsule["commit"]
        self.assertEqual(self._git("rev-parse", f"{pr_head}^{{tree}}").decode().strip(), capsule["tree"])
        self.assertEqual(capsule["tree"], PR_HEAD_TREE)
        self.assertEqual(sorted(entry["path"] for entry in capsule["files"]), sorted(FIVE_PATHS))
        for entry in capsule["files"]:
            blob = self._git("rev-parse", f"{pr_head}:{entry['path']}").decode().strip()
            self.assertEqual(blob, entry["blob"], entry["path"])
            data = self._git("cat-file", "blob", blob)
            self.assertEqual(len(data), entry["bytes"], entry["path"])
            self.assertEqual(hashlib.sha256(data).hexdigest(), entry["sha256"], entry["path"])
            self.assertEqual(hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest(),
                             entry["blob"], entry["path"])

    def test_wrong_v42_source_is_rejected_while_helper_binding_is_exact(self) -> None:
        capsule = self.fixture["capsule"]
        v42_tree = self.fixture["v42_source"]["commit"]["tree"]
        self.assertNotEqual(v42_tree, capsule["tree"])
        v42_commit = self.fixture["v42_source"]["commit"]["commit"]
        self.assertEqual(self._git("rev-parse", f"{v42_commit}^{{tree}}").decode().strip(), v42_tree)
        # V42 shares the five blobs of the pre-refresh head (98510dff), not the refreshed merge head, whose
        # ats_enrollment.py and flywheel.py blobs differ. The whole-tree binding is not shared: the verifier must refuse V42.
        pre_refresh = self.fixture["pr_1618"]["pre_refresh_head"]["commit"]
        for entry in capsule["files"]:
            self.assertEqual(self._git("rev-parse", f"{v42_commit}:{entry['path']}").decode().strip(),
                             self._git("rev-parse", f"{pre_refresh}:{entry['path']}").decode().strip())
        self.assertNotEqual(_canonical_digest({k: capsule[k] for k in ("schema", "commit", "tree", "files")}),
                            _canonical_digest({"schema": capsule["schema"], "commit": v42_commit,
                                               "tree": v42_tree, "files": capsule["files"]}))
        helper = self.fixture["retained_helper"]["commit"]["commit"]
        self.assertEqual(self._git("rev-parse", f"{helper}^{{tree}}").decode().strip(),
                         self.fixture["retained_helper"]["commit"]["tree"])


class IssueEightyOrdinaryLocalTests(unittest.TestCase):
    """Actual first-party runtime through the production CLI; only the Orca process and the selector input are test-only."""

    def setUp(self) -> None:
        import io
        from unittest import mock
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.appdata = self.root / "appdata"
        (self.appdata / "MJobs").mkdir(parents=True)
        self.repo = Path(rt_mod.__file__).resolve().parents[2]
        self.workspace = "id:" + self.repo.name
        self.schema_bytes = json.dumps({"schema_id": ORD_SCHEMA_ID, "version": 1, "json_schema": {
            "type": "object", "required": ["schema", "commit", "tree", "files", "manifest_sha256"]}},
            sort_keys=True).encode("utf-8")
        capsule = self._capsule()
        self.capsule_bytes = json.dumps(capsule, sort_keys=True).encode("utf-8")
        config = _ord_config(self.workspace, hashlib.sha256(self.schema_bytes).hexdigest(),
                             hashlib.sha256(self.capsule_bytes).hexdigest())
        (self.appdata / "MJobs" / "campaign-admission.json").write_text(json.dumps(config), encoding="utf-8")
        self.stub = self.root / "fake_orca.py"
        self.stub.write_text(FIRST_PARTY_STUB, encoding="utf-8")
        self.state_path = self.root / "orca-state.json"
        self.log_path = self.root / "orca-argv.jsonl"
        self.state_path.write_text(json.dumps({
            "run": ORD_RUN, "workspace": self.workspace, "inbox": [], "dispatches": [],
            "assignees": {ORD_DEP: "worker-80", ORD_FREE: "worker-81", ORD_V42: "worker-82",
                          ORD_HELPER: "worker-83"},
            "tasks": [{"id": ORD_DEP, "status": "ready", "spec": "Issue 80 dependent"},
                      {"id": ORD_FREE, "status": "ready", "spec": "Unrelated ordinary work"},
                      {"id": ORD_V42, "status": "ready", "spec": "V42 native owner gate"},
                      {"id": ORD_HELPER, "status": "ready", "spec": "Helper remediation target"},
                      {"id": ORD_SCHEMA_PROD, "status": "ready", "spec": "Schema producer"},
                      {"id": ORD_VSCH, "status": "ready", "spec": "Schema verifier"},
                      {"id": ORD_VART, "status": "ready", "spec": "Artifact verifier"}],
        }), encoding="utf-8")
        self._patches = [
            mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.appdata),
                                         "FAKE_ORCA_STATE": str(self.state_path),
                                         "FAKE_ORCA_LOG": str(self.log_path)}),
            mock.patch.object(orca_adapter, "_default_runner", self._external_orca),
            mock.patch.object(queue_module, "live_snapshot", lambda **_: {"test_boundary": "project input"}),
            mock.patch.object(queue_module, "evaluate", lambda _snapshot, **_kwargs: {
                "state": "READY", "candidates": [{"issue": 80}, {"issue": 81}, {"issue": 82}, {"issue": 83}]}),
        ]
        for patcher in self._patches:
            patcher.start()
        self._io = io

    def tearDown(self) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()
        for name in ORD_REPORT_FILES:
            (self.repo / name).unlink(missing_ok=True)
        self._tmp.cleanup()

    # -- boundaries and helpers -------------------------------------------------
    def _external_orca(self, argv, *, input_bytes, timeout, env):
        return subprocess.run([sys.executable, str(self.stub), *argv[1:]], input=input_bytes,
                              capture_output=True, shell=False, timeout=timeout,
                              env={**os.environ, **env}, check=False)

    def _cli(self, *args):
        import contextlib
        out = self._io.StringIO()
        with contextlib.redirect_stdout(out):
            code = queue_module.main(list(args))
        return code, out.getvalue()

    def _state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _write_state(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def _argv_log(self) -> list[list[str]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    def _starts(self, task_id: str) -> list[list[str]]:
        return [argv for argv in self._argv_log()
                if len(argv) > 1 and argv[1] == "worker-start" and argv[argv.index("--task") + 1] == task_id]

    def _candidates(self, text: str) -> dict[int, dict]:
        return {row["issue_number"]: row for row in json.loads(text)["candidates"]}

    def _live_row(self, sequence: int, sender: str, payload: dict) -> dict:
        """Inbox row with the field names of the read-only live coordinator inbox metadata."""
        return {"id": f"msg_ord{sequence:05d}", "run_id": ORD_RUN, "delivery_contract": "current_delivery",
                "from_handle": sender, "to_handle": f"run:{ORD_RUN}", "subject": "worker report",
                "body": "three sentence body", "type": "worker_done", "priority": "normal", "thread_id": None,
                "payload": json.dumps(payload), "read": 0, "sequence": sequence,
                "created_at": "2026-12-16T06:00:00Z", "delivered_at": "2026-12-16T06:00:01Z",
                "sender_pane_key": "pane-test", "whole_offer_operation_id": "op-test",
                "pointer_enter_pending": 0, "pointer_pty_id": None, "pointer_process_incarnation": None}

    def _complete_external_producers(self) -> None:
        """External Orca facts only: producers and verifiers finish, and their live-shaped worker_done rows with
        workerSettings and filesModified reach the coordinator inbox. Proof reports bind the real contract
        fingerprint read through the production runtime."""
        runtime = rt_mod.load_runtime()
        fingerprint = next(reg for reg in runtime.registrations(ORD_RUN) if reg.task_id == ORD_DEP).contract.fingerprint
        schema_sha = hashlib.sha256(self.schema_bytes).hexdigest()
        capsule_sha = hashlib.sha256(self.capsule_bytes).hexdigest()
        state = self._state()
        for task in state["tasks"]:
            if task["id"] in (ORD_SCHEMA_PROD, ORD_HELPER, ORD_VSCH, ORD_VART):
                task["status"] = "completed"
        for dispatch_id, task_id, assignee in (
                ("ctx_schema84ab", ORD_SCHEMA_PROD, "schema-agent"),
                ("ctx_helper83ab", ORD_HELPER, "helper-agent"),
                ("ctx_vsch85ab", ORD_VSCH, "verify-schema-agent"),
                ("ctx_vart86ab", ORD_VART, "verify-art-agent")):
            state["dispatches"].append({"id": dispatch_id, "run_id": ORD_RUN, "task_id": task_id,
                                        "status": "completed", "retry_of": None,
                                        "worker_state": "succeeded", "createdAt": "2026-12-16T06:00:00.000Z",
                                        "assignee": assignee, "residual": [], "last_failure": None})
        def worker_done(sequence, task_id, dispatch_id, sender, report):
            return self._live_row(sequence, sender, {
                "taskId": task_id, "dispatchId": dispatch_id, "outcome": "succeeded", "reportPath": report,
                "workerSettings": {"agent": "codex"}, "filesModified": [report]})
        state["inbox"] += [
            worker_done(7001, ORD_SCHEMA_PROD, "ctx_schema84ab", "schema-agent", "reports/ord-capsule-schema.json"),
            worker_done(7002, ORD_HELPER, "ctx_helper83ab", "helper-agent", "reports/ord-capsule-80.json"),
            worker_done(7003, ORD_VSCH, "ctx_vsch85ab", "verify-schema-agent", "reports/ord-proof-schema.json"),
            worker_done(7004, ORD_VART, "ctx_vart86ab", "verify-art-agent", "reports/ord-proof-artifact.json"),
        ]
        self._write_state(state)
        def proof(pin_id, proof_type, verifier, verifier_dispatch, producer, producer_dispatch, actor, digest, schema):
            return {"schema": "mjobs.dependency_admission_evidence", "version": 1, "run_id": ORD_RUN,
                    "task_id": verifier, "dispatch_id": verifier_dispatch, "contract_fingerprint": fingerprint,
                    "pin_id": pin_id, "proof_type": proof_type, "producer_task_id": producer,
                    "producer_dispatch_id": producer_dispatch, "producer_actor_id": actor,
                    "evidence_sha256": digest, "source_ref": None, "schema_id": schema}
        (self.repo / "reports").mkdir(exist_ok=True)
        (self.repo / "reports" / "ord-capsule-schema.json").write_bytes(self.schema_bytes)
        (self.repo / "reports" / "ord-capsule-80.json").write_bytes(self.capsule_bytes)
        (self.repo / "reports" / "ord-proof-schema.json").write_text(json.dumps(proof(
            "capsule-schema", "schema_conformance", ORD_VSCH, "ctx_vsch85ab", ORD_SCHEMA_PROD, "ctx_schema84ab",
            "schema-agent", schema_sha, ORD_SCHEMA_ID), sort_keys=True), encoding="utf-8")
        (self.repo / "reports" / "ord-proof-artifact.json").write_text(json.dumps(proof(
            "capsule-binding-proof", "artifact_sha256", ORD_VART, "ctx_vart86ab", ORD_HELPER, "ctx_helper83ab",
            "helper-agent", capsule_sha, ORD_SCHEMA_ID), sort_keys=True), encoding="utf-8")

    def _capsule(self) -> dict:
        """Portable default: the checked-in fixture capsule. The Git-backed subclass overrides this."""
        return json.loads(FIXTURE.read_text(encoding="utf-8"))["capsule"]

    def _status(self) -> dict:
        code, text = self._cli("--admission-status")
        self.assertEqual(code, 0, text)
        return json.loads(text)

    # -- controls ----------------------------------------------------------------
    def test_missing_helper_allocates_nothing_for_dependent_and_keeps_native_and_operator_gates_held(self) -> None:
        code, text = self._cli("--admission-reconcile")
        self.assertEqual(code, 0)
        rows = self._candidates(text)
        # Dependent proof is absent: the pin is a correctly scoped pending pin, not an untrusted-evidence block.
        self.assertEqual(rows[80]["state"], "temporarily_pending")
        self.assertEqual(self._dep_intent_count(), 0)
        self.assertEqual(rows[82]["state"], "HELD")
        self.assertEqual(rows[83]["state"], "HELD")
        self.assertEqual(rows[81]["state"], "DISPATCHED")
        self.assertEqual(self._starts(ORD_DEP), [])
        self.assertEqual(self._starts(ORD_V42), [])
        self.assertEqual(self._starts(ORD_HELPER), [])
        # A duplicate pass with the helper still missing changes nothing.
        code, text = self._cli("--admission-reconcile")
        # FREE is now active, so the single-run host cap holds the dependent before evidence is read.
        self.assertEqual(self._candidates(text)[80]["state"], "HELD")
        self.assertIn("hold", self._candidates(text)[80]["reason"])
        self.assertEqual(self._starts(ORD_DEP), [])
        self.assertEqual(json.loads(text)["remediations_created"], 0)

    def test_unrelated_ordinary_work_is_dispatched_once_and_never_restarted(self) -> None:
        self._cli("--admission-reconcile")
        self.assertEqual(len(self._starts(ORD_FREE)), 1)
        state = self._state()
        for task in state["tasks"]:
            if task["id"] == ORD_FREE:
                task["status"] = "completed"
        for dispatch in state["dispatches"]:
            if dispatch["task_id"] == ORD_FREE:
                dispatch["status"], dispatch["worker_state"] = "completed", "succeeded"
        self._write_state(state)
        code, text = self._cli("--admission-reconcile")
        self.assertEqual(code, 0)
        self.assertEqual(self._candidates(text)[81]["state"], "BLOCKED_TASK")
        self.assertEqual(len(self._starts(ORD_FREE)), 1)

    def test_status_cli_subprocess_is_read_only_and_matches_the_in_process_projection(self) -> None:
        self._cli("--admission-reconcile")
        database = self.appdata / "MJobs" / "dependency-admission.sqlite3"
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        env = {**os.environ, "LOCALAPPDATA": str(self.appdata)}
        proc = subprocess.run([sys.executable, "-m", "tools.verification.project_ready_queue", "--admission-status"],
                              cwd=self.repo, env=env, capture_output=True, text=True, timeout=180, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before)
        cli = json.loads(proc.stdout)
        self.assertTrue(cli["read_only"])
        in_process = self._status()
        def facts(status):
            return {row["task_id"]: (row["intent"] and row["intent"]["state"]) for row in status["tasks"]}
        self.assertEqual(facts(cli), facts(in_process))

    def test_read_only_status_matches_durable_store_and_orca_facts(self) -> None:
        self._cli("--admission-reconcile")
        status = self._status()
        self.assertTrue(status["read_only"])
        self.assertEqual(status["run_id"], ORD_RUN)
        by_task = {row["task_id"]: row for row in status["tasks"]}
        self.assertIsNone(by_task[ORD_DEP]["intent"])
        self.assertIsNone(by_task[ORD_V42]["intent"])
        free = by_task[ORD_FREE]["intent"]
        self.assertEqual(free["state"], "CLAIMED")
        self.assertIn("DISPATCH_BOUND", [event["event_type"] for event in by_task[ORD_FREE]["history"]])
        self.assertEqual(len(self._starts(ORD_FREE)), 1)

    def test_exact_worker_reports_verify_evidence_through_the_coordinator_mailbox(self) -> None:
        # Real read path: OrcaTransport.read_coordinator_inbox (inbox --terminal run:<id>) returns the live-shaped
        # worker_done rows, and the runtime's evidence() authenticates the exact producer and verifier reports.
        from tools.verification.dependency_admission import EvaluationContext
        self._complete_external_producers()
        runtime = rt_mod.load_runtime()
        registration = next(reg for reg in runtime.registrations(ORD_RUN) if reg.task_id == ORD_DEP)
        self.assertIsInstance(runtime.evidence(registration), EvaluationContext)
        inbox_argv = [argv for argv in self._argv_log() if len(argv) > 1 and argv[1] == "inbox"]
        self.assertTrue(inbox_argv)
        self.assertTrue(all(argv[argv.index("--terminal") + 1] == f"run:{ORD_RUN}" for argv in inbox_argv))

    def test_native_worker_done_event_drives_one_exact_first_party_cli_pass(self) -> None:
        # The only initial catch-up is the explicit reconcile. Later progress is driven by one
        # exact native verifier completion event through the production CLI and real runtime/store.
        code, text = self._cli("--admission-reconcile")
        self.assertEqual(code, 0, text)
        self.assertNotEqual(self._candidates(text)[80]["state"], "DISPATCHED")
        self.assertEqual(self._starts(ORD_DEP), [])
        self._finish_unrelated_attempt()
        self._complete_external_producers()

        verifier_event = next(row for row in self._state()["inbox"]
                              if row["id"] == "msg_ord07004")
        self.assertEqual(verifier_event["run_id"], ORD_RUN)
        self.assertEqual(verifier_event["from_handle"], "verify-art-agent")
        self.assertEqual(verifier_event["to_handle"], f"run:{ORD_RUN}")
        verifier_payload = json.loads(verifier_event["payload"])
        self.assertEqual(verifier_payload["outcome"], "succeeded")
        delivered_task_id = verifier_payload["taskId"]
        delivered_dispatch_id = verifier_payload["dispatchId"]
        self.assertEqual(delivered_task_id, ORD_VART)
        self.assertEqual(delivered_dispatch_id, "ctx_vart86ab")
        callback = ["--admission-worker-done", "--run-id", verifier_event["run_id"],
                    "--task-id", delivered_task_id, "--dispatch-id", delivered_dispatch_id,
                    "--message-id", verifier_event["id"]]

        # Foreign run, foreign dispatch, and absent message fail before selector evaluation.
        for identity_patch in (
            {"--run-id": "run_foreign80"},
            {"--dispatch-id": "ctx_foreign80"},
            {"--message-id": "msg_absent80"},
        ):
            with self.subTest(identity_patch=identity_patch):
                invalid = list(callback)
                for flag, value in identity_patch.items():
                    invalid[invalid.index(flag) + 1] = value
                code, output = self._cli(*invalid)
                self.assertEqual(code, 2, output)
                self.assertEqual(json.loads(output)["state"], "BLOCKED_ADMISSION_WAKE")
                self.assertEqual(self._starts(ORD_DEP), [])
                self.assertEqual(self._starts(ORD_V42), [])

        code, output = self._cli(*callback)
        self.assertEqual(code, 0, output)
        self.assertEqual(self._candidates(output)[80]["state"], "DISPATCHED")
        self.assertEqual(len(self._starts(ORD_DEP)), 1)
        self.assertEqual(self._starts(ORD_V42), [])

        # Replaying the same native event is harmless; the durable claim prevents a second start.
        code, output = self._cli(*callback)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self._starts(ORD_DEP)), 1)
        self.assertEqual(self._starts(ORD_V42), [])

    def test_failed_worker_done_event_uses_same_authenticated_cli_callback(self) -> None:
        # The failed registered worker's real-shaped event and retained Orca failure flow through
        # the same four-ID callback; the controller journals failure without duplicating the origin.
        self._complete_external_producers()
        code, output = self._cli("--admission-reconcile")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self._starts(ORD_DEP)), 1)
        first = next(dispatch["id"] for dispatch in reversed(self._state()["dispatches"])
                     if dispatch["task_id"] == ORD_DEP)
        self._fail_dependent_attempt(first)
        self._finish_unrelated_attempt()

        failure_event = next(row for row in self._state()["inbox"] if row["id"] == "msg_ord07005")
        payload = json.loads(failure_event["payload"])
        self.assertEqual((failure_event["run_id"], failure_event["from_handle"],
                          failure_event["to_handle"], payload["outcome"]),
                         (ORD_RUN, "worker-80", f"run:{ORD_RUN}", "failed"))
        callback = ["--admission-worker-done", "--run-id", failure_event["run_id"],
                    "--task-id", payload["taskId"], "--dispatch-id", payload["dispatchId"],
                    "--message-id", failure_event["id"]]
        self.assertEqual((payload["taskId"], payload["dispatchId"]), (ORD_DEP, first))
        code, output = self._cli(*callback)
        self.assertEqual(code, 0, output)
        self._assert_failure_journal(first)
        self.assertEqual(len(self._starts(ORD_DEP)), 1)
        self.assertEqual(self._starts(ORD_V42), [])

    def test_verified_chain_dispatches_once_then_retries_same_origin_after_durable_backoff_and_restart(self) -> None:
        # Trusted live-shaped worker_done rows verify evidence before the first dependent dispatch; the retry follows.
        self._complete_external_producers()
        code, text = self._cli("--admission-reconcile")
        self.assertEqual(code, 0)
        dependent_starts = self._starts(ORD_DEP)
        self.assertEqual(len(dependent_starts), 1)
        self.assertNotIn("--retry-of", dependent_starts[0])
        first = [d for d in self._state()["dispatches"] if d["task_id"] == ORD_DEP][-1]["id"]
        self.assertEqual(self._candidates(text)[80]["state"], "DISPATCHED")
        # The first attempt fails. The worker reports a structured missing-prerequisite blocker (inbox row and retained failure).
        self._fail_dependent_attempt(first)
        # The unrelated ordinary attempt finishes externally, so the single-run host cap no longer holds retries.
        self._finish_unrelated_attempt()
        # Restart: a fresh process reads the same store. The stored backoff holds the retry.
        self._cli("--admission-reconcile")
        self._assert_no_retry_before_backoff()
        self.assertEqual(self._dep_retry_count(), 1)
        self._wait_for_backoff()
        code, text = self._cli("--admission-reconcile")
        self.assertEqual(code, 0)
        retries = self._retry_starts()
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0][retries[0].index("--retry-of") + 1], first)
        self.assertEqual(self._starts(ORD_V42), [])
        self.assertEqual(self._starts(ORD_HELPER), [])
        # Duplicate passes and a restart never add another dependent dispatch or a second remediation.
        for _ in range(2):
            self._cli("--admission-reconcile")
        self.assertEqual(len(self._retry_starts()), 1)
        key = self._assert_failure_journal(first)
        self.assertEqual(self._assert_failure_journal(first), key)
        # The helper's artifact proof was supplied before the failure, so the dependency is READY at every pass:
        # the journaled blocker authorizes no remediation for satisfied input.
        self.assertEqual(self._helper_remediations(), [])

    def _dep_intent_id(self) -> str:
        with sqlite3.connect(self.appdata / "MJobs" / "dependency-admission.sqlite3") as con:
            rows = con.execute("SELECT intent_id FROM intents WHERE task_id=?", (ORD_DEP,)).fetchall()
        self.assertEqual(len(rows), 1)
        return rows[0][0]

    def _dep_intent_count(self) -> int:
        database = self.appdata / "MJobs" / "dependency-admission.sqlite3"
        if not database.exists():
            return 0
        with sqlite3.connect(database) as con:
            return con.execute("SELECT COUNT(*) FROM intents WHERE task_id=?", (ORD_DEP,)).fetchone()[0]

    def _assert_failure_journal(self, dispatch_id: str) -> str:
        """Durable, same-scope WORKER_RESULT FAILED and one ORCA_BLOCKER_REPORT for the exact dispatch.

        Read through a fresh store instance (a restart). Returns the blocker event key.
        """
        from tools.verification.dependency_admission_store import DependencyAdmissionStore
        store = DependencyAdmissionStore(self.appdata / "MJobs" / "dependency-admission.sqlite3")
        events = store.events(self._dep_intent_id())
        results = [e for e in events if e["event_type"] == "WORKER_RESULT"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["payload"]["result"], "FAILED")
        self.assertEqual(results[0]["payload"]["dispatch_id"], dispatch_id)
        blockers = [e for e in events if e["event_type"] == "ORCA_BLOCKER_REPORT"]
        self.assertEqual(len(blockers), 1)
        payload = blockers[0]["payload"]
        self.assertEqual((payload["run_id"], payload["task_id"], payload["campaign_id"], payload["dispatch_id"]),
                         (ORD_RUN, ORD_DEP, "campaign-80", dispatch_id))
        self.assertEqual(payload["missing_dependencies"], ["capsule-binding-proof"])
        return blockers[0]["event_id"]

    def _helper_remediations(self) -> list:
        rows = [row for row in self._status()["tasks"] if row["task_id"] == ORD_HELPER][0]["remediations"]
        return [row for row in rows if row["intent_availability"] == "present"]

    def _dep_next_attempt(self) -> float | None:
        intent = [row for row in self._status()["tasks"] if row["task_id"] == ORD_DEP][0]["intent"]
        return None if intent is None else intent["retry"]["next_attempt_at"]

    def _assert_no_retry_before_backoff(self) -> None:
        """Only asserted while the stored backoff is still in the future, so the check cannot race the clock."""
        due = self._dep_next_attempt()
        if due is not None and time.time() < due:
            self.assertEqual(self._retry_starts(), [])

    def _wait_for_backoff(self) -> None:
        due = self._dep_next_attempt()
        self.assertIsNotNone(due)
        time.sleep(max(0.0, due - time.time()) + 0.2)

    def _dep_retry_count(self) -> int:
        return [row for row in self._status()["tasks"] if row["task_id"] == ORD_DEP][0]["intent"]["retry"]["retry_count"]

    def _dep_state(self) -> str | None:
        intent = [row for row in self._status()["tasks"] if row["task_id"] == ORD_DEP][0]["intent"]
        return None if intent is None else intent["state"]

    def _age_out_blocker_and_fail(self) -> str:
        self._complete_external_producers()
        self._cli("--admission-reconcile")
        first = [d for d in self._state()["dispatches"] if d["task_id"] == ORD_DEP][-1]["id"]
        self._fail_dependent_attempt(first)
        state = self._state()
        state["inbox"] = [row for row in state["inbox"] if row["id"] != "msg_ord07005"]
        self._write_state(state)
        self._finish_unrelated_attempt()
        return first

    def test_aged_out_blocker_failure_is_recovered_from_retained_record_then_retries_original_task_once(self) -> None:
        # The mailbox ages the blocker row out. The exact retained lastFailure, bound to the durable dispatch,
        # still authenticates WORKER_RESULT FAILED and one authorized retry of the same origin, across restart.
        first = self._age_out_blocker_and_fail()
        self._cli("--admission-reconcile")
        self._cli("--admission-reconcile")
        self.assertIn(self._dep_state(), ("PENDING", "CLAIMED"))
        self.assertEqual(self._dep_retry_count(), 1)
        key = self._assert_failure_journal(first)
        self._assert_no_retry_before_backoff()
        self._wait_for_backoff()
        self._cli("--admission-reconcile")
        self._cli("--admission-reconcile")
        retries = self._retry_starts()
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0][retries[0].index("--retry-of") + 1], first)
        self.assertEqual(self._dep_retry_count(), 1)
        self.assertEqual(self._assert_failure_journal(first), key)
        self.assertEqual(self._starts(ORD_HELPER), [])

    def _withdraw_artifact_proof(self) -> None:
        """The helper's artifact proof is genuinely missing at recovery: its worker_done row and proof report go."""
        proof = self.repo / "reports" / "ord-proof-artifact.json"
        self._withdrawn_proof = proof.read_bytes()
        state = self._state()
        self._withdrawn_row = next(row for row in state["inbox"] if row["id"] == "msg_ord07002")
        state["inbox"] = [row for row in state["inbox"] if row["id"] != "msg_ord07002"]
        self._write_state(state)
        proof.unlink()

    def _restore_artifact_proof(self) -> None:
        state = self._state()
        state["inbox"].append(self._withdrawn_row)
        self._write_state(state)
        (self.repo / "reports" / "ord-proof-artifact.json").write_bytes(self._withdrawn_proof)

    def test_aged_out_blocker_with_artifact_proof_still_missing_creates_one_remediation_then_one_retry_after_proof(self) -> None:
        # Recovery happens while the helper's artifact proof is genuinely missing. The remediation pass must see
        # the unmet pin and create exactly one remediation; the retry waits until the proof is independently supplied.
        self._complete_external_producers()
        self._cli("--admission-reconcile")
        first = [d for d in self._state()["dispatches"] if d["task_id"] == ORD_DEP][-1]["id"]
        self._fail_dependent_attempt(first)
        state = self._state()
        state["inbox"] = [row for row in state["inbox"] if row["id"] != "msg_ord07005"]
        self._write_state(state)
        self._finish_unrelated_attempt()
        self._withdraw_artifact_proof()
        code, text = self._cli("--admission-reconcile")
        self.assertEqual(code, 0)
        self.assertEqual(len(self._helper_remediations()), 1)
        self.assertEqual(self._retry_starts(), [])
        self._restore_artifact_proof()
        self._cli("--admission-reconcile")
        self._wait_for_backoff()
        self._cli("--admission-reconcile")
        retries = self._retry_starts()
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0][retries[0].index("--retry-of") + 1], first)
        for _ in range(2):
            self._cli("--admission-reconcile")
        self.assertEqual(len(self._retry_starts()), 1)
        self.assertEqual(len(self._helper_remediations()), 1)

    def test_blocker_row_from_untrusted_sender_holds_without_failure_remediation_or_retry(self) -> None:
        # Invalid input: a blocker envelope posted from a handle that is not the dispatch's registered sender
        # must neither settle the attempt nor create remediation or a retry. The live attempt stays unchanged.
        self._complete_external_producers()
        self._cli("--admission-reconcile")
        first = [d for d in self._state()["dispatches"] if d["task_id"] == ORD_DEP][-1]["id"]
        envelope = {"schema": "mjobs.orca_blocker_report", "version": 1, "run_id": ORD_RUN, "task_id": ORD_DEP,
                    "dispatch_id": first, "class": "temporary_missing_evidence",
                    "missing_dependencies": ["capsule-binding-proof"],
                    "evidence_refs": [{"type": "repo_path", "value": "reports/ord-capsule-80.json"}],
                    "recommended_action": "wait", "summary": "Forged by an untrusted sender."}
        (self.repo / "reports").mkdir(exist_ok=True)
        (self.repo / "reports" / "ord-blocker-dep80.json").write_text(json.dumps(envelope), encoding="utf-8")
        state = self._state()
        state["inbox"].append(self._live_row(7006, "intruder-handle", {
            "taskId": ORD_DEP, "dispatchId": first, "outcome": "failed",
            "reportPath": "reports/ord-blocker-dep80.json"}))
        self._write_state(state)
        self._cli("--admission-reconcile")
        self._cli("--admission-reconcile")
        self.assertEqual(self._helper_remediations(), [])
        self.assertNotEqual(self._dep_state(), "FAILED")
        self.assertEqual(self._retry_starts(), [])
        self.assertEqual([d["id"] for d in self._state()["dispatches"] if d["task_id"] == ORD_DEP], [first])

    def _finish_unrelated_attempt(self) -> None:
        state = self._state()
        for task in state["tasks"]:
            if task["id"] == ORD_FREE:
                task["status"] = "completed"
        for dispatch in state["dispatches"]:
            if dispatch["task_id"] == ORD_FREE:
                dispatch["status"], dispatch["worker_state"] = "completed", "succeeded"
        self._write_state(state)

    def _retry_starts(self) -> list[list[str]]:
        return [argv for argv in self._starts(ORD_DEP) if "--retry-of" in argv]

    def _fail_dependent_attempt(self, dispatch_id: str) -> None:
        """External Orca facts for a worker that reports a blocker and settles FAILED.

        The worker writes its envelope and posts a worker_done row from its registered handle. Orca then
        retains the worker report as lastFailure on the failed dispatch. The production controller must
        authenticate that record and write WORKER_RESULT FAILED and ORCA_BLOCKER_REPORT itself.
        """
        envelope = {"schema": "mjobs.orca_blocker_report", "version": 1, "run_id": ORD_RUN, "task_id": ORD_DEP,
                    "dispatch_id": dispatch_id, "class": "temporary_missing_evidence",
                    "missing_dependencies": ["capsule-binding-proof"],
                    "evidence_refs": [{"type": "repo_path", "value": "reports/ord-capsule-80.json"}],
                    "recommended_action": "wait",
                    "summary": "The capsule binding proof is not yet verified for this dependent attempt."}
        (self.repo / "reports").mkdir(exist_ok=True)
        (self.repo / "reports" / "ord-blocker-dep80.json").write_text(json.dumps(envelope), encoding="utf-8")
        message_id = "msg_ord07005"
        row = self._live_row(7005, "worker-80", {
            "taskId": ORD_DEP, "dispatchId": dispatch_id, "outcome": "failed",
            "reportPath": "reports/ord-blocker-dep80.json"})
        row["id"] = message_id
        last_failure = {"provenance": "worker_report", "outcome": "failed", "messageId": message_id,
                        "reportedBy": "worker-80", "subject": "Blocked", "body": "Missing capsule binding proof.",
                        "completedBy": "worker-80", "filesModified": [],
                        "reportPath": "reports/ord-blocker-dep80.json", "completedAt": "2026-12-16T06:30:00.000Z"}
        state = self._state()
        for dispatch in state["dispatches"]:
            if dispatch["id"] == dispatch_id:
                dispatch["status"], dispatch["worker_state"], dispatch["residual"] = "failed", "failed", []
                dispatch["last_failure"] = json.dumps(last_failure, sort_keys=True)
        for task in state["tasks"]:
            if task["id"] == ORD_DEP:
                task["status"] = "failed"
        state["inbox"].append(row)
        self._write_state(state)


def derive_capsule_from_git(repo: Path, commit: str, template: dict) -> dict:
    """Re-derive the five-path capsule manifest from retained Git objects only (no network).

    The file list, modes, blob ids, byte lengths and sha256 values are read from ``commit`` itself; the
    manifest digest is the canonical digest of {schema, commit, tree, files}, as the fixture records it.
    """
    def git(*args: str) -> bytes:
        result = subprocess.run(["git", *args], cwd=repo, capture_output=True, check=False)
        if result.returncode != 0:
            raise AssertionError(result.stderr.decode("utf-8", "replace"))
        return result.stdout

    tree = git("rev-parse", f"{commit}^{{tree}}").decode().strip()
    files = []
    for entry in template["files"]:
        path = entry["path"]
        listing = git("ls-tree", commit, "--", path).decode().strip()
        if not listing:
            raise AssertionError(f"{path} is not a blob at {commit}")
        meta, listed_path = listing.split("\t", 1)
        mode, kind, blob = meta.split()
        if listed_path != path or kind != "blob":
            raise AssertionError(f"{path} is not a blob at {commit}")
        data = git("cat-file", "blob", blob)
        files.append({"path": path, "mode": mode, "blob": blob, "bytes": len(data),
                      "sha256": hashlib.sha256(data).hexdigest()})
    body = {"schema": template["schema"], "commit": commit, "tree": tree, "files": files}
    return {**body, "manifest_sha256": _canonical_digest(body)}


class IssueEightyHistoricalGitFirstPartyTests(IssueEightyOrdinaryLocalTests):
    """Same first-party scenario, but the artifact evidence bytes are re-derived from retained Git objects.

    The inherited tests run unchanged over the Git-derived capsule. The portable default class above keeps the
    checked-in fixture bytes and needs no Git repository state.
    """

    PR_HEAD_COMMIT = "4163f5d0550d21a31d6a88a607e405e5b9106787"
    V42_COMMIT = "a34f6c7fed0561daf0c6ad695eddecf5db3c9610"
    HELPER_COMMIT = "14d140557d8b1097fa87866f8b3485c2d13d4abf"

    def _capsule(self) -> dict:
        template = json.loads(FIXTURE.read_text(encoding="utf-8"))["capsule"]
        derived = derive_capsule_from_git(self.repo, self.PR_HEAD_COMMIT, template)
        # Refuse anything that does not reproduce the recorded manifest exactly.
        self.assertEqual(derived["manifest_sha256"], template["manifest_sha256"])
        self.assertEqual(derived["tree"], PR_HEAD_TREE)
        return derived

    def _derived_bytes(self, commit: str) -> tuple[dict, bytes]:
        template = json.loads(FIXTURE.read_text(encoding="utf-8"))["capsule"]
        derived = derive_capsule_from_git(self.repo, commit, template)
        return derived, json.dumps(derived, sort_keys=True).encode("utf-8")

    def test_wrong_v42_tree_is_refused_and_never_dispatches(self) -> None:
        derived, v42_bytes = self._derived_bytes(self.V42_COMMIT)
        template = json.loads(FIXTURE.read_text(encoding="utf-8"))["capsule"]
        self.assertNotEqual(derived["tree"], PR_HEAD_TREE)
        self.assertNotEqual(derived["manifest_sha256"], template["manifest_sha256"])
        # Feed the V42-derived bytes as the artifact while the pin still names the PR-head capsule.
        self.capsule_bytes = v42_bytes
        self._complete_external_producers()
        code, text = self._cli("--admission-reconcile")
        self.assertEqual(code, 0)
        self.assertEqual(self._starts(ORD_DEP), [])
        self.assertEqual(self._dep_intent_count(), 0)

    def test_invalid_helper_binding_is_refused_and_never_dispatches(self) -> None:
        # The retained helper commit is not a complete five-path capsule: two of its five paths are absent, so
        # re-derivation refuses it before any bytes could be used as evidence.
        with self.assertRaises(AssertionError) as refused:
            self._derived_bytes(self.HELPER_COMMIT)
        self.assertIn("is not a blob", str(refused.exception))
        self.assertEqual(self._starts(ORD_DEP), [])
        self.assertEqual(self._dep_intent_count(), 0)
