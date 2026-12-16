"""Durability, concurrency and fail-closed contracts for dependency admission."""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading

import pytest

from tools.verification.dependency_admission_store import (
    Conflict,
    DependencyAdmissionStore,
    InvalidProof,
    NotFound,
    StoreReadOnlyError,
    StoreError,
    StoreUnavailable,
)

CFP = "a" * 64
PFP = "b" * 64


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def make(path, clock=None):
    clock = clock or Clock()
    return DependencyAdmissionStore(path, clock=clock), clock


def admitted(
    store, *, intent_id="intent-1", task_id="orca-task-1", retry_limit=5, contract=CFP
):
    return store.admit_intent(
        intent_id=intent_id,
        task_id=task_id,
        run_id=f"run-{task_id}",
        campaign_id="campaign-1",
        contract_fingerprint=contract,
        campaign_fingerprint=PFP,
        retry_limit=retry_limit,
    )


def reserve_registration(
    store,
    *,
    source_consumer_id="consumer-1",
    approved_plan_id="approved-plan-1",
    run_id="run-1",
    project_id="project-1",
    campaign_id="campaign-1",
    contract=CFP,
    plan=PFP,
    approval="approval-ref-1",
):
    return store.get_or_reserve_registration(
        approved_plan_id=approved_plan_id,
        run_id=run_id,
        project_id=project_id,
        campaign_id=campaign_id,
        prerequisite_contract_fingerprint=contract,
        plan_spec_fingerprint=plan,
        source_consumer_id=source_consumer_id,
        authenticated_approval_ref=approval,
    )


def claimed(store, *, intent_id="intent-1", attempt="attempt-1", dispatch="dispatch-1"):
    return claim_and_bind(
        store,
        intent_id=intent_id,
        expected_version=store.get_intent(intent_id).version,
        attempt=attempt,
        dispatch=dispatch,
    )


def claim_and_bind(store, *, intent_id, expected_version, attempt, dispatch):
    claim = store.claim_delivery(
        intent_id,
        expected_version=expected_version,
        attempt_id=attempt,
    )
    return store.bind_dispatch(
        intent_id,
        expected_version=claim.version,
        attempt_id=attempt,
        actual_dispatch_id=dispatch,
        authenticated_receipt_ref=f"receipt:{dispatch}",
    )


def settled_failure(
    store, *, intent_id="intent-1", attempt="attempt-1", dispatch="dispatch-1"
):
    claim = store.claim_delivery(
        intent_id,
        expected_version=store.get_intent(intent_id).version,
        attempt_id=attempt,
    )
    bound = store.bind_dispatch(
        intent_id,
        expected_version=claim.version,
        attempt_id=attempt,
        actual_dispatch_id=dispatch,
        authenticated_receipt_ref=f"receipt:{dispatch}",
    )
    return store.record_worker_result(
        intent_id,
        attempt_id=attempt,
        dispatch_id=dispatch,
        result="FAILED",
        outcome="blocked and settled",
    )


def reconcile(
    store, intent, *, proof="proof-1", observation="NO_EFFECT", evidence="readback-1"
):
    proof_type = {
        "ACTIVE": "POSITIVE_READBACK",
        "SUCCEEDED": "POSITIVE_READBACK",
        "NO_EFFECT": "NO_EFFECT_READBACK",
        "UNKNOWN": "AMBIGUOUS_READBACK",
        "TASK_ABSENT": "TASK_LIST_ABSENCE",
    }[observation]
    return store.reconcile(
        intent.intent_id,
        expected_version=intent.version,
        proof_ref=proof,
        attempt_id=intent.attempt_id,
        dispatch_id=intent.dispatch_id,
        attempted_action="START",
        proof_type=proof_type,
        observation=observation,
        evidence_ref=evidence,
    )


def blocker_report_payload(intent, dispatch_id, *, detail="missing prerequisite"):
    return {
        "task_id": intent.task_id,
        "run_id": intent.run_id,
        "campaign_id": intent.campaign_id,
        "contract_fingerprint": intent.contract_fingerprint,
        "campaign_fingerprint": intent.campaign_fingerprint,
        "dispatch_id": dispatch_id,
        "detail": detail,
    }


def test_file_restart_and_multiple_prerequisites_can_share_task(tmp_path):
    path = tmp_path / "state.sqlite3"
    store, clock = make(path)
    one = admitted(store, intent_id="intent-1", task_id="same-task")
    two = admitted(store, intent_id="intent-2", task_id="same-task", contract="c" * 64)
    assert one.task_id == two.task_id and one.retry_limit == 5
    assert make(path, clock)[0].get_intent("intent-1") == one
    assert (
        store.admit_intent(
            intent_id="intent-1",
            task_id="same-task",
            run_id="run-same-task",
            campaign_id="campaign-1",
            contract_fingerprint=CFP,
            campaign_fingerprint=PFP,
            retry_limit=5,
        )
        == one
    )


def test_missing_intent_has_domain_not_found_error(tmp_path):
    store, _ = make(tmp_path / "missing.sqlite3")
    with pytest.raises(NotFound):
        store.get_intent("does-not-exist")


def test_read_only_open_does_not_create_missing_database_or_parent(tmp_path):
    path = tmp_path / "absent" / "nested" / "ledger.sqlite3"
    with pytest.raises(StoreUnavailable, match="does not exist"):
        DependencyAdmissionStore.open_read_only(path)
    assert not path.exists()
    assert not path.parent.exists()


def test_read_only_rejects_unsupported_schema_without_modifying_it(tmp_path):
    path = tmp_path / "unsupported.sqlite3"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute("INSERT INTO metadata VALUES('schema_version','999')")
        con.execute("CREATE TABLE marker(value TEXT)")
        con.execute("INSERT INTO marker VALUES('preserve')")
    with pytest.raises(
        StoreUnavailable, match="unsupported dependency admission schema"
    ):
        DependencyAdmissionStore.open_read_only(path)
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT value FROM marker").fetchone() == ("preserve",)
        assert con.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'"
        ).fetchone() == (2,)


def test_read_only_rejects_incompatible_ledger_scope(tmp_path):
    path = tmp_path / "wrong-scope.sqlite3"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute("INSERT INTO metadata VALUES('schema_version','6')")
        con.execute("INSERT INTO metadata VALUES('store_scope','other-ledger')")
    with pytest.raises(
        StoreUnavailable, match="incompatible dependency admission ledger scope"
    ):
        DependencyAdmissionStore.open_read_only(path)


def test_v5_writer_migration_adds_registration_tables_without_losing_intents(tmp_path):
    path = tmp_path / "v5-additive-migration.sqlite3"
    original, _ = make(path)
    intent = admitted(original)
    with sqlite3.connect(path) as con:
        con.execute("PRAGMA foreign_keys=OFF")
        for table in (
            "remediation_registration_events",
            "remediation_registration_evidence",
            "remediation_registration_attempts",
            "remediation_registration_consumers",
            "remediation_registrations",
        ):
            con.execute(f"DROP TABLE {table}")
        con.execute("UPDATE metadata SET value='5' WHERE key='schema_version'")

    with pytest.raises(
        StoreUnavailable, match="unsupported dependency admission schema"
    ):
        DependencyAdmissionStore.open_read_only(path)
    with sqlite3.connect(path) as con:
        assert con.execute(
            "SELECT value FROM metadata WHERE key='schema_version'"
        ).fetchone() == ("5",)
        assert (
            con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remediation_registrations'"
            ).fetchone()
            is None
        )
    migrated, _ = make(path)
    assert migrated.get_intent(intent.intent_id) == intent
    registration = reserve_registration(migrated)
    assert migrated.get_registration(registration.registration_id) == registration
    with sqlite3.connect(path) as con:
        assert con.execute(
            "SELECT value FROM metadata WHERE key='schema_version'"
        ).fetchone() == ("6",)


def test_registration_shared_prerequisite_dedupes_across_consumers_and_plan_conflict_holds(
    tmp_path,
):
    store, _ = make(tmp_path / "registration-dedupe.sqlite3")
    first = reserve_registration(store, source_consumer_id="consumer-a")
    second = reserve_registration(store, source_consumer_id="consumer-b")
    assert first == second
    assert first.task_id is None
    assert first.marker.startswith("mjobs-remediation-")
    assert len(first.marker) < 200
    assert [
        row["source_consumer_id"]
        for row in store.registration_consumers(first.registration_id)
    ] == ["consumer-a", "consumer-b"]

    different_pin = reserve_registration(
        store, source_consumer_id="consumer-c", contract="c" * 64
    )
    assert different_pin.registration_id != first.registration_id
    assert different_pin.marker != first.marker

    conflict = reserve_registration(
        store, source_consumer_id="consumer-d", plan="d" * 64
    )
    assert conflict.registration_id == first.registration_id
    assert conflict.state == "INTERVENTION"
    assert "Conflicting immutable approved plan" in conflict.intervention
    assert store.get_registration(first.registration_id) == conflict
    with pytest.raises(Conflict, match="plan/spec fingerprint"):
        store.get_registration(
            approved_plan_id=first.approved_plan_id,
            run_id=first.run_id,
            project_id=first.project_id,
            campaign_id=first.campaign_id,
            prerequisite_contract_fingerprint=first.prerequisite_contract_fingerprint,
            plan_spec_fingerprint="d" * 64,
        )


def test_registration_claim_race_and_restart_before_authenticated_receipt(tmp_path):
    path = tmp_path / "registration-claim.sqlite3"
    store, clock = make(path)
    barrier = threading.Barrier(2)

    def reserve(source_consumer_id):
        local = make(path, clock)[0]
        barrier.wait()
        return reserve_registration(local, source_consumer_id=source_consumer_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        reservations = list(pool.map(reserve, ("consumer-a", "consumer-b")))
    reserved = reservations[0]
    assert reservations[0] == reservations[1]
    assert len(store.registration_consumers(reserved.registration_id)) == 2
    barrier = threading.Barrier(2)

    def claim(claim_id):
        local = make(path, clock)[0]
        barrier.wait()
        try:
            return local.claim_create(
                reserved.registration_id,
                expected_version=reserved.version,
                claim_id=claim_id,
            )
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, ("create-claim-a", "create-claim-b")))
    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    claimed_registration = winners[0]
    assert claimed_registration.state == "CREATING"
    assert claimed_registration.task_id is None

    restarted, _ = make(path, clock)
    with pytest.raises(Conflict):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=reserved.version,
            claim_id=claimed_registration.current_claim_id,
        )
    with pytest.raises(Conflict, match="not claimable"):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=claimed_registration.version,
            claim_id=claimed_registration.current_claim_id,
        )
    assert (
        restarted.get_registration(
            approved_plan_id=reserved.approved_plan_id,
            run_id=reserved.run_id,
            project_id=reserved.project_id,
            campaign_id=reserved.campaign_id,
            prerequisite_contract_fingerprint=reserved.prerequisite_contract_fingerprint,
            plan_spec_fingerprint=reserved.plan_spec_fingerprint,
        )
        == claimed_registration
    )
    created = restarted.bind_created_task(
        reserved.registration_id,
        expected_version=claimed_registration.version,
        claim_id=claimed_registration.current_claim_id,
        actual_task_id="orca-task-returned-804",
        marker=claimed_registration.marker,
        authenticated_receipt_ref="authenticated-create-receipt-804",
    )
    assert created.state == "CREATED"
    assert created.task_id == "orca-task-returned-804"
    assert created.marker == claimed_registration.marker
    after_restart, _ = make(path, clock)
    assert (
        after_restart.bind_created_task(
            reserved.registration_id,
            expected_version=claimed_registration.version,
            claim_id=claimed_registration.current_claim_id,
            actual_task_id="orca-task-returned-804",
            marker=claimed_registration.marker,
            authenticated_receipt_ref="authenticated-create-receipt-804",
        )
        == created
    )
    reader = DependencyAdmissionStore.open_read_only(path, clock=clock)
    assert reader.get_registration(reserved.registration_id) == created
    assert (
        reader.get_registration(
            approved_plan_id=reserved.approved_plan_id,
            run_id=reserved.run_id,
            project_id=reserved.project_id,
            campaign_id=reserved.campaign_id,
            prerequisite_contract_fingerprint=reserved.prerequisite_contract_fingerprint,
            plan_spec_fingerprint=reserved.plan_spec_fingerprint,
        )
        == created
    )
    with pytest.raises(StoreReadOnlyError):
        reader.claim_create(
            reserved.registration_id,
            expected_version=created.version,
            claim_id="must-not-create",
        )
    with pytest.raises(NotFound):
        reader.get_registration(
            approved_plan_id="unreserved-plan",
            run_id=reserved.run_id,
            project_id=reserved.project_id,
            campaign_id=reserved.campaign_id,
            prerequisite_contract_fingerprint=reserved.prerequisite_contract_fingerprint,
            plan_spec_fingerprint=reserved.plan_spec_fingerprint,
        )


def test_plan_conflict_retains_intervention_while_recording_original_effect(tmp_path):
    path = tmp_path / "registration-plan-intervention.sqlite3"
    store, clock = make(path)
    reserved = reserve_registration(store)
    claim = store.claim_create(
        reserved.registration_id,
        expected_version=reserved.version,
        claim_id="original-create-claim",
    )
    intervention = reserve_registration(store, plan="d" * 64)
    assert intervention.state == "INTERVENTION"
    assert intervention.version == claim.version + 1
    assert intervention.marker == reserved.marker
    assert intervention.current_claim_id == claim.current_claim_id
    assert intervention.task_id is None

    restarted, _ = make(path, clock)
    with pytest.raises(Conflict):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=intervention.version,
            claim_id="new-create-after-conflict",
        )
    with pytest.raises(Conflict, match="stale"):
        restarted.bind_created_task(
            reserved.registration_id,
            expected_version=intervention.version,
            claim_id="different-claim",
            actual_task_id="orca-task-real-991",
            marker=reserved.marker,
            authenticated_receipt_ref="receipt-wrong-claim-991",
        )
    with pytest.raises(Conflict, match="compare-and-swap"):
        restarted.bind_created_task(
            reserved.registration_id,
            expected_version=claim.version,
            claim_id="original-create-claim",
            actual_task_id="orca-task-real-991",
            marker=reserved.marker,
            authenticated_receipt_ref="receipt-stale-version-991",
        )
    with pytest.raises(ValueError, match="claim_id"):
        restarted.bind_created_task(
            reserved.registration_id,
            expected_version=intervention.version,
            claim_id="",
            actual_task_id="orca-task-real-991",
            marker=reserved.marker,
            authenticated_receipt_ref="receipt-missing-claim-991",
        )
    with pytest.raises(InvalidProof, match="marker differs"):
        restarted.bind_created_task(
            reserved.registration_id,
            expected_version=intervention.version,
            claim_id="original-create-claim",
            actual_task_id="orca-task-real-991",
            marker="wrong-marker",
            authenticated_receipt_ref="receipt-wrong-marker-991",
        )

    bound = restarted.bind_created_task(
        reserved.registration_id,
        expected_version=intervention.version,
        claim_id="original-create-claim",
        actual_task_id="orca-task-real-991",
        marker=reserved.marker,
        authenticated_receipt_ref="receipt-original-effect-991",
    )
    assert bound.state == "INTERVENTION"
    assert bound.task_id == "orca-task-real-991"
    assert bound.marker == reserved.marker
    assert bound.current_claim_id == "original-create-claim"
    assert "Conflicting immutable approved plan" in bound.intervention
    with pytest.raises(Conflict, match="not claimable"):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=bound.version,
            claim_id="original-create-claim",
        )
    assert (
        restarted.bind_created_task(
            reserved.registration_id,
            expected_version=intervention.version,
            claim_id="original-create-claim",
            actual_task_id="orca-task-real-991",
            marker=reserved.marker,
            authenticated_receipt_ref="receipt-original-effect-991",
        )
        == bound
    )
    with pytest.raises(Conflict):
        restarted.bind_created_task(
            reserved.registration_id,
            expected_version=bound.version,
            claim_id="original-create-claim",
            actual_task_id="orca-task-different-992",
            marker=reserved.marker,
            authenticated_receipt_ref="receipt-different-effect-992",
        )
    with pytest.raises(Conflict, match="not claimable"):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=bound.version,
            claim_id="new-create-after-positive-intervention",
        )
    assert restarted.get_registration(reserved.registration_id) == bound


def test_registration_rejects_mismatched_receipts_and_globally_reused_task_ids(
    tmp_path,
):
    store, _ = make(tmp_path / "registration-receipts.sqlite3")
    reserved = reserve_registration(store)
    claim = store.claim_create(
        reserved.registration_id, expected_version=reserved.version, claim_id="claim-a"
    )
    with pytest.raises(InvalidProof, match="marker differs"):
        store.bind_created_task(
            reserved.registration_id,
            expected_version=claim.version,
            claim_id="claim-a",
            actual_task_id="orca-task-one",
            marker="wrong-marker",
            authenticated_receipt_ref="receipt-wrong-marker",
        )
    with pytest.raises(Conflict, match="stale"):
        store.bind_created_task(
            reserved.registration_id,
            expected_version=claim.version,
            claim_id="other-claim",
            actual_task_id="orca-task-one",
            marker=reserved.marker,
            authenticated_receipt_ref="receipt-wrong-claim",
        )
    unknown = store.mark_create_uncertain(
        reserved.registration_id,
        expected_version=claim.version,
        claim_id="claim-a",
        authenticated_uncertainty_ref="uncertain-before-positive-readback",
    )
    restarted, _ = make(tmp_path / "registration-receipts.sqlite3")
    with pytest.raises(Conflict, match="not claimable"):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=unknown.version,
            claim_id="claim-a",
        )
    created = restarted.reconcile_created_task(
        reserved.registration_id,
        expected_version=unknown.version,
        claim_id="claim-a",
        actual_task_id="orca-task-one",
        marker=reserved.marker,
        authenticated_readback_ref="trusted-marker-readback-one",
    )
    assert created.state == "CREATED"
    with pytest.raises(Conflict, match="not claimable"):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=created.version,
            claim_id="claim-a",
        )

    other = reserve_registration(
        store, contract="c" * 64, source_consumer_id="consumer-two"
    )
    other_claim = store.claim_create(
        other.registration_id,
        expected_version=other.version,
        claim_id="claim-other",
    )
    with pytest.raises(Conflict, match="already bound"):
        restarted.bind_created_task(
            other.registration_id,
            expected_version=other_claim.version,
            claim_id="claim-other",
            actual_task_id="orca-task-one",
            marker=other.marker,
            authenticated_receipt_ref="different-authenticated-receipt",
        )
    with pytest.raises(Conflict, match="already bound"):
        restarted.bind_created_task(
            other.registration_id,
            expected_version=other_claim.version,
            claim_id="claim-other",
            actual_task_id="orca-task-two",
            marker=other.marker,
            authenticated_receipt_ref="trusted-marker-readback-one",
        )
    assert restarted.get_registration(other.registration_id).state == "CREATING"


def test_registration_ambiguity_requires_proven_no_effect_and_bounded_backoff(tmp_path):
    path = tmp_path / "registration-no-effect.sqlite3"
    store, clock = make(path)
    reserved = reserve_registration(store)
    first = store.claim_create(
        reserved.registration_id, expected_version=reserved.version, claim_id="claim-1"
    )
    unknown = store.mark_create_uncertain(
        reserved.registration_id,
        expected_version=first.version,
        claim_id="claim-1",
        authenticated_uncertainty_ref="uncertainty-1",
    )
    restarted, _ = make(path, clock)
    with pytest.raises(Conflict, match="UNKNOWN"):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=unknown.version,
            claim_id="must-not-reissue",
        )
    pending = restarted.authorize_no_effect_retry(
        reserved.registration_id,
        expected_version=unknown.version,
        claim_id="claim-1",
        authenticated_no_effect_ref="conclusive-no-effect-1",
    )
    assert pending.state == "PENDING"
    assert pending.retry_count == 1
    assert pending.retry_limit == 2
    assert pending.next_attempt_at == 1001.0
    assert (
        restarted.authorize_no_effect_retry(
            reserved.registration_id,
            expected_version=unknown.version,
            claim_id="claim-1",
            authenticated_no_effect_ref="conclusive-no-effect-1",
        )
        == pending
    )
    with pytest.raises(Conflict, match="backoff"):
        restarted.claim_create(
            reserved.registration_id,
            expected_version=pending.version,
            claim_id="claim-2-too-soon",
        )
    clock.advance(1)
    second = restarted.claim_create(
        reserved.registration_id,
        expected_version=pending.version,
        claim_id="claim-2",
    )
    with pytest.raises(Conflict, match="stale"):
        restarted.reconcile_created_task(
            reserved.registration_id,
            expected_version=second.version,
            claim_id="claim-1",
            actual_task_id="late-task-from-old-claim",
            marker=reserved.marker,
            authenticated_readback_ref="late-readback-old-claim",
        )
    second_unknown = restarted.mark_create_uncertain(
        reserved.registration_id,
        expected_version=second.version,
        claim_id="claim-2",
        authenticated_uncertainty_ref="uncertainty-2",
    )
    second_pending = restarted.authorize_no_effect_retry(
        reserved.registration_id,
        expected_version=second_unknown.version,
        claim_id="claim-2",
        authenticated_no_effect_ref="conclusive-no-effect-2",
    )
    assert second_pending.retry_count == 2
    assert second_pending.next_attempt_at == 1003.0
    clock.advance(2)
    third = restarted.claim_create(
        reserved.registration_id,
        expected_version=second_pending.version,
        claim_id="claim-3",
    )
    with pytest.raises(Conflict, match="already consumed"):
        restarted.authorize_no_effect_retry(
            reserved.registration_id,
            expected_version=second_unknown.version,
            claim_id="claim-2",
            authenticated_no_effect_ref="conclusive-no-effect-2",
        )
    third_unknown = restarted.mark_create_uncertain(
        reserved.registration_id,
        expected_version=third.version,
        claim_id="claim-3",
        authenticated_uncertainty_ref="uncertainty-3",
    )
    intervention = restarted.authorize_no_effect_retry(
        reserved.registration_id,
        expected_version=third_unknown.version,
        claim_id="claim-3",
        authenticated_no_effect_ref="conclusive-no-effect-3",
    )
    assert intervention.state == "INTERVENTION"
    assert intervention.retry_count == 2
    assert (
        len(restarted.registration_history(reserved.registration_id)["attempts"]) == 3
    )


def test_read_only_reader_returns_existing_ledger_and_writer_still_operates(tmp_path):
    path = tmp_path / "read-ledger.sqlite3"
    writer, clock = make(path)
    admitted(writer)
    attempt = claimed(writer)
    reader = DependencyAdmissionStore.open_read_only(path, clock=clock)
    assert reader.read_only
    assert reader.get_intent("intent-1") == attempt
    assert sorted(event["event_type"] for event in reader.events("intent-1")) == [
        "CLAIMED",
        "DISPATCH_BOUND",
    ]
    completed = writer.record_worker_result(
        "intent-1",
        attempt_id=attempt.attempt_id,
        dispatch_id=attempt.dispatch_id,
        result="SUCCEEDED",
        outcome="done",
    )
    assert reader.get_intent("intent-1") == completed
    assert (
        DependencyAdmissionStore(path, clock=clock).get_intent("intent-1") == completed
    )


def test_read_only_reader_coexists_with_active_wal_writer_without_immutable_snapshot(
    tmp_path,
):
    path = tmp_path / "active-wal.sqlite3"
    writer, clock = make(path)
    intent = admitted(writer)
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE intents SET outcome='uncommitted' WHERE intent_id='intent-1'"
        )
        reader = DependencyAdmissionStore.open_read_only(path, clock=clock)
        assert reader.get_intent(intent.intent_id).outcome is None
        connection.execute("COMMIT")
        assert reader.get_intent(intent.intent_id).outcome == "uncommitted"
    finally:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        connection.close()


def test_read_only_object_blocks_mutations_authorizations_and_sql_writes(tmp_path):
    path = tmp_path / "read-only.sqlite3"
    writer, clock = make(path)
    intent = admitted(writer)
    reader = DependencyAdmissionStore.open_read_only(path, clock=clock)
    with pytest.raises(StoreReadOnlyError):
        reader.admit_intent(
            intent_id="new-intent",
            task_id="task",
            run_id="run",
            campaign_id="campaign",
            contract_fingerprint=CFP,
            campaign_fingerprint=PFP,
        )
    with pytest.raises(StoreReadOnlyError):
        reader.claim_delivery(
            intent.intent_id, expected_version=intent.version, attempt_id="attempt"
        )
    with pytest.raises(StoreReadOnlyError):
        reader.authorize_after_proof(intent.intent_id, expected_version=intent.version)
    with reader._connect() as con:
        assert con.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            con.execute(
                "UPDATE intents SET outcome='blocked' WHERE intent_id='intent-1'"
            )
    assert writer.get_intent(intent.intent_id) == intent


def test_settled_failed_dispatch_authorizes_one_bounded_retry_with_lineage(tmp_path):
    path = tmp_path / "failed-retry.sqlite3"
    store, clock = make(path)
    admitted(store, retry_limit=2)
    failed = settled_failure(store)
    assert failed.state == "FAILED" and failed.dispatch_id == "dispatch-1"
    with pytest.raises(Conflict):
        store.claim_delivery(
            "intent-1", expected_version=failed.version, attempt_id="early-attempt"
        )

    retried = store.authorize_failed_retry(
        "intent-1",
        expected_version=failed.version,
        attempt_id=failed.attempt_id,
        failed_dispatch_id=failed.dispatch_id,
        authenticated_settled_failure_ref="settled-failure:attempt-1",
        verified_prerequisite_ref="verified-prerequisite:campaign-1:rev-7",
    )
    assert retried.state == "PENDING"
    assert retried.retry_limit == 2 and retried.retry_count == 1
    assert retried.next_attempt_at == 1001
    assert retried.attempt_id is None and retried.dispatch_id is None
    assert retried.retry_of_dispatch_id == "dispatch-1"
    assert [
        event["event_type"]
        for event in store.events("intent-1", attempt_id="attempt-1")
    ].count("WORKER_RESULT") == 1

    restarted, _ = make(path, clock)
    assert (
        restarted.authorize_failed_retry(
            "intent-1",
            expected_version=failed.version,
            attempt_id=failed.attempt_id,
            failed_dispatch_id=failed.dispatch_id,
            authenticated_settled_failure_ref="settled-failure:attempt-1",
            verified_prerequisite_ref="verified-prerequisite:campaign-1:rev-7",
        )
        == retried
    )
    assert restarted.get_intent("intent-1").retry_count == 1
    with pytest.raises(Conflict):
        restarted.authorize_failed_retry(
            "intent-1",
            expected_version=failed.version,
            attempt_id=failed.attempt_id,
            failed_dispatch_id=failed.dispatch_id,
            authenticated_settled_failure_ref="different-failure-proof",
            verified_prerequisite_ref="different-current-prerequisite-proof",
        )
    with pytest.raises(Conflict):
        restarted.record_worker_result(
            "intent-1",
            attempt_id=failed.attempt_id,
            dispatch_id=failed.dispatch_id,
            result="FAILED",
            outcome="late replay after authorization",
        )

    clock.advance(1)
    next_attempt = restarted.claim_delivery(
        "intent-1", expected_version=retried.version, attempt_id="attempt-2"
    )
    assert next_attempt.retry_of_dispatch_id == "dispatch-1"
    assert next_attempt.dispatch_id is None
    with pytest.raises(Conflict):
        restarted.authorize_failed_retry(
            "intent-1",
            expected_version=failed.version,
            attempt_id=failed.attempt_id,
            failed_dispatch_id=failed.dispatch_id,
            authenticated_settled_failure_ref="settled-failure:attempt-1",
            verified_prerequisite_ref="verified-prerequisite:campaign-1:rev-7",
        )


def test_concurrent_failed_retry_authorization_consumes_scoped_evidence_once(tmp_path):
    path = tmp_path / "failed-retry-concurrent.sqlite3"
    store, clock = make(path)
    admitted(store, retry_limit=1)
    failed = settled_failure(store)
    barrier = threading.Barrier(2)

    def authorize():
        local = make(path, clock)[0]
        barrier.wait()
        return local.authorize_failed_retry(
            "intent-1",
            expected_version=failed.version,
            attempt_id=failed.attempt_id,
            failed_dispatch_id=failed.dispatch_id,
            authenticated_settled_failure_ref="failure-proof-one-use",
            verified_prerequisite_ref="prerequisite-proof-one-use",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: authorize(), range(2)))
    assert results[0] == results[1]
    assert results[0].retry_count == 1
    assert results[0].next_attempt_at == 1001


def test_failed_retry_is_attempt_bound_and_stops_at_immutable_limit(tmp_path):
    path = tmp_path / "failed-retry-limit.sqlite3"
    store, clock = make(path)
    admitted(store, retry_limit=1)
    failed = settled_failure(store)
    for expected_version, attempt_id, dispatch_id in (
        (failed.version + 1, failed.attempt_id, failed.dispatch_id),
        (failed.version, "stale-attempt", failed.dispatch_id),
        (failed.version, failed.attempt_id, "stale-dispatch"),
    ):
        with pytest.raises(Conflict):
            store.authorize_failed_retry(
                "intent-1",
                expected_version=expected_version,
                attempt_id=attempt_id,
                failed_dispatch_id=dispatch_id,
                authenticated_settled_failure_ref=f"failure:{attempt_id}",
                verified_prerequisite_ref=f"prerequisite:{dispatch_id}",
            )
    assert store.get_intent("intent-1") == failed
    authorized = store.authorize_failed_retry(
        "intent-1",
        expected_version=failed.version,
        attempt_id=failed.attempt_id,
        failed_dispatch_id=failed.dispatch_id,
        authenticated_settled_failure_ref="failure:attempt-1",
        verified_prerequisite_ref="prerequisite:dispatch-1",
    )
    clock.advance(authorized.next_attempt_at - clock())
    next_claim = store.claim_delivery(
        "intent-1", expected_version=authorized.version, attempt_id="attempt-2"
    )
    next_bound = store.bind_dispatch(
        "intent-1",
        expected_version=next_claim.version,
        attempt_id="attempt-2",
        actual_dispatch_id="dispatch-2",
        authenticated_receipt_ref="receipt:dispatch-2",
    )
    second_failure = store.record_worker_result(
        "intent-1",
        attempt_id=next_bound.attempt_id,
        dispatch_id=next_bound.dispatch_id,
        result="FAILED",
        outcome="second settled blocker",
    )
    with pytest.raises(Conflict, match="retry limit"):
        store.authorize_failed_retry(
            "intent-1",
            expected_version=second_failure.version,
            attempt_id=second_failure.attempt_id,
            failed_dispatch_id=second_failure.dispatch_id,
            authenticated_settled_failure_ref="failure:attempt-2",
            verified_prerequisite_ref="prerequisite:dispatch-2",
        )
    assert store.get_intent("intent-1") == second_failure


def test_dispatch_bind_replay_cannot_confirm_superseded_attempt_after_restart(tmp_path):
    path = tmp_path / "superseded-bind.sqlite3"
    store, clock = make(path)
    admitted(store)
    first_claim = store.claim_delivery(
        "intent-1", expected_version=1, attempt_id="attempt-1"
    )
    first_bound = store.bind_dispatch(
        "intent-1",
        expected_version=first_claim.version,
        attempt_id="attempt-1",
        actual_dispatch_id="dispatch-1",
        authenticated_receipt_ref="receipt:dispatch-1",
    )
    failed = store.record_worker_result(
        "intent-1",
        attempt_id="attempt-1",
        dispatch_id="dispatch-1",
        result="FAILED",
        outcome="settled first attempt",
    )
    retry = store.authorize_failed_retry(
        "intent-1",
        expected_version=failed.version,
        attempt_id="attempt-1",
        failed_dispatch_id="dispatch-1",
        authenticated_settled_failure_ref="failure:attempt-1",
        verified_prerequisite_ref="prerequisite:attempt-1",
    )
    clock.advance(retry.next_attempt_at - clock())
    second_claim = store.claim_delivery(
        "intent-1", expected_version=retry.version, attempt_id="attempt-2"
    )
    second_bound = store.bind_dispatch(
        "intent-1",
        expected_version=second_claim.version,
        attempt_id="attempt-2",
        actual_dispatch_id="dispatch-2",
        authenticated_receipt_ref="receipt:dispatch-2",
    )

    restarted, _ = make(path, clock)
    with pytest.raises(Conflict, match="superseded attempt"):
        restarted.bind_dispatch(
            "intent-1",
            expected_version=first_claim.version,
            attempt_id="attempt-1",
            actual_dispatch_id="dispatch-1",
            authenticated_receipt_ref="receipt:dispatch-1",
        )
    assert restarted.get_intent("intent-1") == second_bound
    # Exact replay remains idempotent for the still-current attempt.
    assert (
        restarted.bind_dispatch(
            "intent-1",
            expected_version=second_claim.version,
            attempt_id="attempt-2",
            actual_dispatch_id="dispatch-2",
            authenticated_receipt_ref="receipt:dispatch-2",
        )
        == second_bound
    )
    assert first_bound.dispatch_id == "dispatch-1"


def test_failed_retry_rejects_unqualified_and_cross_task_evidence(tmp_path):
    store, _ = make(tmp_path / "failed-retry-evidence.sqlite3")
    admitted(store, intent_id="one", task_id="task-one")
    failed = settled_failure(
        store, intent_id="one", attempt="attempt-one", dispatch="dispatch-one"
    )
    with pytest.raises(ValueError):
        store.authorize_failed_retry(
            "one",
            expected_version=failed.version,
            attempt_id=failed.attempt_id,
            failed_dispatch_id=failed.dispatch_id,
            authenticated_settled_failure_ref=" ",
            verified_prerequisite_ref="prerequisite-proof",
        )
    with pytest.raises(InvalidProof):
        store.authorize_failed_retry(
            "one",
            expected_version=failed.version,
            attempt_id=failed.attempt_id,
            failed_dispatch_id=failed.dispatch_id,
            authenticated_settled_failure_ref="same-reference",
            verified_prerequisite_ref="same-reference",
        )
    store.authorize_failed_retry(
        "one",
        expected_version=failed.version,
        attempt_id=failed.attempt_id,
        failed_dispatch_id=failed.dispatch_id,
        authenticated_settled_failure_ref="failure-proof-one-use",
        verified_prerequisite_ref="prerequisite-proof-one-use",
    )

    admitted(store, intent_id="two", task_id="task-two")
    second = settled_failure(
        store, intent_id="two", attempt="attempt-two", dispatch="dispatch-two"
    )
    with pytest.raises(Conflict):
        store.authorize_failed_retry(
            "two",
            expected_version=second.version,
            attempt_id=second.attempt_id,
            failed_dispatch_id=second.dispatch_id,
            authenticated_settled_failure_ref="failure-proof-one-use",
            verified_prerequisite_ref="prerequisite-proof-one-use",
        )


def test_memory_database_rejected_before_sqlite_open(tmp_path):
    with pytest.raises(ValueError, match="file-backed"):
        DependencyAdmissionStore(":memory:")


def test_unrecognized_legacy_store_is_rejected_without_schema_mutation(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute("INSERT INTO metadata VALUES('schema_version','1')")
        con.execute("CREATE TABLE legacy_marker(value TEXT)")
        con.execute("INSERT INTO legacy_marker VALUES('preserve')")
    with pytest.raises(StoreError, match="unsupported dependency admission schema"):
        DependencyAdmissionStore(path)
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT value FROM legacy_marker").fetchone() == (
            "preserve",
        )
        assert con.execute(
            "SELECT value FROM metadata WHERE key='schema_version'"
        ).fetchone() == ("1",)


def test_concurrent_connections_only_one_claim_succeeds(tmp_path):
    path = tmp_path / "concurrent.sqlite3"
    store, _ = make(path)
    admitted(store)
    barrier = threading.Barrier(2)

    def claim(attempt, dispatch):
        barrier.wait()
        try:
            return make(path)[0].claim_delivery(
                "intent-1", expected_version=1, attempt_id=attempt
            )
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda pair: claim(*pair),
                [("attempt-a", "dispatch-a"), ("attempt-b", "dispatch-b")],
            )
        )
    assert len([x for x in results if x]) == 1
    final = make(path)[0].get_intent("intent-1")
    assert final.state == "CLAIMED" and final.dispatch_id is None


def test_unbound_claim_restart_concurrent_exact_bind_and_result_replay(tmp_path):
    path = tmp_path / "bind.sqlite3"
    store, clock = make(path)
    admitted(store)
    claim = store.claim_delivery(
        "intent-1", expected_version=1, attempt_id="attempt-unbound"
    )
    restarted, _ = make(path, clock)
    assert restarted.get_intent("intent-1") == claim
    with pytest.raises(Conflict):
        restarted.record_worker_result(
            "intent-1",
            attempt_id=claim.attempt_id,
            dispatch_id="too-early",
            result="SUCCEEDED",
            outcome="unbound result",
        )

    barrier = threading.Barrier(2)

    def bind(receipt):
        local = make(path, clock)[0]
        barrier.wait()
        return local.bind_dispatch(
            "intent-1",
            expected_version=claim.version,
            attempt_id=claim.attempt_id,
            actual_dispatch_id="orca-dispatch-1",
            authenticated_receipt_ref=receipt,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(bind, ["receipt-exact", "receipt-exact"]))
    assert results[0] == results[1]
    bound = results[0]
    assert bound.dispatch_id == "orca-dispatch-1" and bound.version == claim.version + 1
    with pytest.raises(Conflict):
        restarted.bind_dispatch(
            "intent-1",
            expected_version=claim.version,
            attempt_id=claim.attempt_id,
            actual_dispatch_id="unexpected-dispatch",
            authenticated_receipt_ref="different-receipt",
        )
    result = restarted.record_worker_result(
        "intent-1",
        attempt_id=claim.attempt_id,
        dispatch_id=bound.dispatch_id,
        result="UNKNOWN",
        outcome="résultat incertain ✓",
    )
    after_restart, _ = make(path, clock)
    assert (
        after_restart.record_worker_result(
            "intent-1",
            attempt_id=claim.attempt_id,
            dispatch_id=bound.dispatch_id,
            result="UNKNOWN",
            outcome="résultat incertain ✓",
        )
        == result
    )
    with pytest.raises(Conflict):
        after_restart.record_worker_result(
            "intent-1",
            attempt_id=claim.attempt_id,
            dispatch_id=bound.dispatch_id,
            result="UNKNOWN",
            outcome="different payload",
        )


def test_durable_retry_limit_backoff_and_stale_or_new_dispatch_results(tmp_path):
    path = tmp_path / "results.sqlite3"
    store, clock = make(path)
    admitted(store, retry_limit=1)
    first = store.claim_delivery("intent-1", expected_version=1, attempt_id="attempt-1")
    uncertain = store.mark_unknown(
        "intent-1", attempt_id=first.attempt_id, reason="response lost"
    )
    with pytest.raises(Conflict):
        store.record_worker_result(
            "intent-1",
            attempt_id="attempt-1",
            dispatch_id="unbound-dispatch",
            result="FAILED",
            outcome="worker failed",
        )
    retry = store.reconcile(
        "intent-1",
        expected_version=uncertain.version,
        proof_ref="no-effect-1",
        attempt_id="attempt-1",
        dispatch_id=None,
        attempted_action="START",
        proof_type="NO_EFFECT_READBACK",
        observation="NO_EFFECT",
        evidence_ref="coordinator-effect-readback",
    )
    assert retry.state == "PENDING" and retry.next_attempt_at == 1001
    with pytest.raises(Conflict):
        store.claim_delivery(
            "intent-1",
            expected_version=retry.version,
            attempt_id="attempt-2",
        )
    clock.advance(1)
    second = store.claim_delivery(
        "intent-1", expected_version=retry.version, attempt_id="attempt-2"
    )
    with pytest.raises(Conflict):
        store.record_worker_result(
            "intent-1",
            attempt_id=first.attempt_id,
            dispatch_id="unbound-dispatch",
            result="SUCCEEDED",
            outcome="late",
        )
    uncertain_again = store.mark_unknown(
        "intent-1", attempt_id=second.attempt_id, reason="second response lost"
    )
    final = store.reconcile(
        "intent-1",
        expected_version=uncertain_again.version,
        proof_ref="no-effect-2",
        attempt_id="attempt-2",
        dispatch_id=None,
        attempted_action="START",
        proof_type="NO_EFFECT_READBACK",
        observation="NO_EFFECT",
        evidence_ref="coordinator-effect-readback-2",
    )
    assert final.state == "INTERVENTION" and final.retry_limit == 1


def test_worker_result_duplicate_replay_and_payload_collision_after_restart(tmp_path):
    path = tmp_path / "replay.sqlite3"
    store, clock = make(path)
    admitted(store)
    claimed(store)
    result = store.record_worker_result(
        "intent-1",
        attempt_id="attempt-1",
        dispatch_id="dispatch-1",
        result="SUCCEEDED",
        outcome="finished",
    )
    restarted, _ = make(path, clock)
    assert (
        restarted.record_worker_result(
            "intent-1",
            attempt_id="attempt-1",
            dispatch_id="dispatch-1",
            result="SUCCEEDED",
            outcome="finished",
        )
        == result
    )
    with pytest.raises(Conflict):
        restarted.record_worker_result(
            "intent-1",
            attempt_id="attempt-1",
            dispatch_id="dispatch-1",
            result="FAILED",
            outcome="different",
        )


def test_unknown_survives_restart_and_no_lease_or_absence_reissues(tmp_path):
    path = tmp_path / "unknown.sqlite3"
    store, clock = make(path)
    admitted(store)
    claim = store.claim_delivery("intent-1", expected_version=1, attempt_id="attempt-1")
    unknown = store.mark_unknown(
        "intent-1",
        attempt_id=claim.attempt_id,
        reason="start reply lost",
    )
    restarted, _ = make(path, clock)
    absent = restarted.reconcile(
        "intent-1",
        expected_version=unknown.version,
        proof_ref="absence-proof",
        attempt_id=claim.attempt_id,
        dispatch_id=None,
        attempted_action="START",
        proof_type="TASK_LIST_ABSENCE",
        observation="TASK_ABSENT",
        evidence_ref="coordinator-readback-absent",
    )
    assert absent.state == "UNKNOWN"
    with pytest.raises(Conflict):
        claimed(restarted)
    with pytest.raises(Conflict):
        restarted.record_worker_result(
            "intent-1",
            attempt_id=claim.attempt_id,
            dispatch_id="new-dispatch",
            result="SUCCEEDED",
            outcome="unexpected",
        )
    pending = restarted.reconcile(
        "intent-1",
        expected_version=absent.version,
        proof_ref="effect-proof",
        attempt_id=claim.attempt_id,
        dispatch_id=None,
        attempted_action="START",
        proof_type="NO_EFFECT_READBACK",
        observation="NO_EFFECT",
        evidence_ref="coordinator-effect-readback",
    )
    clock.advance(1)
    next_attempt = restarted.claim_delivery(
        "intent-1", expected_version=pending.version, attempt_id="attempt-2"
    )
    with pytest.raises(Conflict):
        restarted.reconcile(
            "intent-1",
            expected_version=next_attempt.version,
            proof_ref="effect-proof",
            attempt_id=claim.attempt_id,
            dispatch_id=None,
            attempted_action="START",
            proof_type="NO_EFFECT_READBACK",
            observation="NO_EFFECT",
            evidence_ref="coordinator-effect-readback",
        )


def test_positive_readback_after_lost_response_binds_and_resolves_once(tmp_path):
    path = tmp_path / "success-proof.sqlite3"
    store, _ = make(path)
    admitted(store)
    claim = store.claim_delivery("intent-1", expected_version=1, attempt_id="attempt-1")
    success = store.reconcile(
        "intent-1",
        expected_version=claim.version,
        proof_ref="proof-1",
        attempt_id=claim.attempt_id,
        dispatch_id="dispatch-from-readback",
        attempted_action="START",
        proof_type="POSITIVE_READBACK",
        observation="SUCCEEDED",
        evidence_ref="authenticated-success-readback",
    )
    assert (
        success.state == "SUCCEEDED" and success.dispatch_id == "dispatch-from-readback"
    )
    restarted, _ = make(path)
    with pytest.raises(Conflict):
        claimed(restarted, attempt="attempt-2", dispatch="dispatch-2")
    assert (
        restarted.reconcile(
            "intent-1",
            expected_version=success.version,
            proof_ref="proof-1",
            attempt_id=claim.attempt_id,
            dispatch_id="dispatch-from-readback",
            attempted_action="START",
            proof_type="POSITIVE_READBACK",
            observation="SUCCEEDED",
            evidence_ref="authenticated-success-readback",
        )
        == success
    )


def test_active_readback_keeps_same_dispatch_and_proven_no_effect_allows_bounded_retry(
    tmp_path,
):
    path = tmp_path / "reconcile.sqlite3"
    store, clock = make(path)
    admitted(store)
    claim = claimed(store)
    active = reconcile(store, claim, observation="ACTIVE")
    assert active.state == "DISPATCHED" and active.dispatch_id == claim.dispatch_id
    with pytest.raises(InvalidProof):
        store.reconcile(
            "intent-1",
            expected_version=active.version,
            proof_ref="contradicted-no-effect",
            attempt_id=claim.attempt_id,
            dispatch_id=claim.dispatch_id,
            attempted_action="START",
            proof_type="NO_EFFECT_READBACK",
            observation="NO_EFFECT",
            evidence_ref="no-effect-assertion",
        )
    done = store.reconcile(
        "intent-1",
        expected_version=active.version,
        proof_ref="success-after-active",
        attempt_id=claim.attempt_id,
        dispatch_id=claim.dispatch_id,
        attempted_action="START",
        proof_type="POSITIVE_READBACK",
        observation="SUCCEEDED",
        evidence_ref="same-attempt-success-readback",
    )
    assert done.state == "SUCCEEDED"

    other, _ = make(tmp_path / "no-effect.sqlite3", clock)
    admitted(other, intent_id="other")
    attempt = other.claim_delivery("other", expected_version=1, attempt_id="attempt-x")
    pending = reconcile(other, attempt, observation="NO_EFFECT")
    assert pending.state == "PENDING" and pending.next_attempt_at == 1001


def test_stale_and_cross_task_proofs_rejected_and_proof_ref_collision_mapped(tmp_path):
    path = tmp_path / "proofs.sqlite3"
    store, _ = make(path)
    admitted(store)
    old = claimed(store)
    unknown = store.mark_unknown(
        "intent-1",
        attempt_id=old.attempt_id,
        dispatch_id=old.dispatch_id,
        reason="uncertain",
    )
    with pytest.raises(InvalidProof):
        store.reconcile(
            "intent-1",
            expected_version=unknown.version,
            proof_ref="bad-proof",
            attempt_id="older-attempt",
            dispatch_id=old.dispatch_id,
            attempted_action="START",
            proof_type="NO_EFFECT_READBACK",
            observation="NO_EFFECT",
            evidence_ref="evidence",
        )
    reconcile(store, unknown, proof="stale-proof", observation="SUCCEEDED")
    other = admitted(store, intent_id="intent-2", task_id="other-task")
    other_claim = claimed(
        store,
        intent_id=other.intent_id,
        attempt="other-attempt",
        dispatch="other-dispatch",
    )
    with pytest.raises(Conflict):
        store.reconcile(
            "intent-2",
            expected_version=other_claim.version,
            proof_ref="stale-proof",
            attempt_id=other_claim.attempt_id,
            dispatch_id=other_claim.dispatch_id,
            attempted_action="START",
            proof_type="POSITIVE_READBACK",
            observation="SUCCEEDED",
            evidence_ref="evidence",
        )
    with pytest.raises(InvalidProof):
        store.reconcile(
            "intent-1",
            expected_version=unknown.version,
            proof_ref="bad-action",
            attempt_id=old.attempt_id,
            dispatch_id=old.dispatch_id,
            attempted_action="STOP",
            proof_type="NO_EFFECT_READBACK",
            observation="NO_EFFECT",
            evidence_ref="evidence",
        )


def test_exact_proof_content_replay_conflict_and_proof_consumption_atomic(tmp_path):
    path = tmp_path / "proof-replay.sqlite3"
    store, clock = make(path)
    admitted(store)
    claim = store.claim_delivery("intent-1", expected_version=1, attempt_id="attempt-1")
    unknown = store.mark_unknown(
        "intent-1",
        attempt_id=claim.attempt_id,
        reason="lost",
    )
    # A concurrent consumer sees one commit; a duplicate cannot consume the same proof twice.
    barrier = threading.Barrier(2)

    def consume():
        barrier.wait()
        try:
            return store.reconcile(
                "intent-1",
                expected_version=unknown.version,
                proof_ref="one-use",
                attempt_id=claim.attempt_id,
                dispatch_id=None,
                attempted_action="START",
                proof_type="NO_EFFECT_READBACK",
                observation="NO_EFFECT",
                evidence_ref="readback",
            )
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: consume(), range(2)))
    assert len([x for x in outcomes if x]) == 1
    state = store.get_intent("intent-1")
    assert (
        store.reconcile(
            "intent-1",
            expected_version=state.version,
            proof_ref="one-use",
            attempt_id=claim.attempt_id,
            dispatch_id=None,
            attempted_action="START",
            proof_type="NO_EFFECT_READBACK",
            observation="NO_EFFECT",
            evidence_ref="readback",
        )
        == state
    )
    with pytest.raises(Conflict):
        store.reconcile(
            "intent-1",
            expected_version=state.version,
            proof_ref="one-use",
            attempt_id=claim.attempt_id,
            dispatch_id=None,
            attempted_action="START",
            proof_type="NO_EFFECT_READBACK",
            observation="NO_EFFECT",
            evidence_ref="different",
        )


def test_attempt_event_replay_is_idempotent_and_payload_collision_is_conflict(tmp_path):
    path = tmp_path / "events.sqlite3"
    store, clock = make(path)
    admitted(store)
    claim = claimed(store)
    payload = {"kind": "blocker", "prerequisite": "postgres"}
    assert store.record_event(
        "intent-1",
        attempt_id=claim.attempt_id,
        event_id="evt-1",
        event_type="BLOCKER",
        payload=payload,
    )
    restarted, _ = make(path, clock)
    assert not restarted.record_event(
        "intent-1",
        attempt_id=claim.attempt_id,
        event_id="evt-1",
        event_type="BLOCKER",
        payload=payload,
    )
    with pytest.raises(Conflict):
        restarted.record_event(
            "intent-1",
            attempt_id=claim.attempt_id,
            event_id="evt-1",
            event_type="BLOCKER",
            payload={"kind": "changed"},
        )
    with pytest.raises(Conflict):
        restarted.record_event(
            "intent-1",
            attempt_id="stale-attempt",
            event_id="evt-old",
            event_type="BLOCKER",
            payload=payload,
        )


def test_retained_blocker_report_appends_after_failed_result_and_replays_after_restart(
    tmp_path,
):
    path = tmp_path / "retained-blocker.sqlite3"
    store, clock = make(path)
    admitted(store)
    failed = settled_failure(store)
    payload = blocker_report_payload(failed, failed.dispatch_id)

    # The same event key and canonical payload from the live and retained
    # transport carriers is one append, including after opening a new store.
    assert store.record_event(
        "intent-1",
        attempt_id=failed.attempt_id,
        event_id="orca-report:attempt-1:dispatch-1",
        event_type="ORCA_BLOCKER_REPORT",
        payload=payload,
    )
    restarted, _ = make(path, clock)
    assert not restarted.record_event(
        "intent-1",
        attempt_id=failed.attempt_id,
        event_id="orca-report:attempt-1:dispatch-1",
        event_type="ORCA_BLOCKER_REPORT",
        payload=dict(reversed(list(payload.items()))),
    )
    with pytest.raises(Conflict, match="different payload"):
        restarted.record_event(
            "intent-1",
            attempt_id=failed.attempt_id,
            event_id="orca-report:attempt-1:dispatch-1",
            event_type="ORCA_BLOCKER_REPORT",
            payload=blocker_report_payload(
                failed, failed.dispatch_id, detail="different report"
            ),
        )
    assert restarted.get_intent("intent-1") == failed
    assert [
        event
        for event in restarted.events("intent-1", attempt_id=failed.attempt_id)
        if event["event_type"] == "ORCA_BLOCKER_REPORT"
    ] == [
        {
            "event_id": "orca-report:attempt-1:dispatch-1",
            "attempt_id": failed.attempt_id,
            "event_type": "ORCA_BLOCKER_REPORT",
            "payload": payload,
            "created_at": 1000.0,
        }
    ]

    # Recording retained evidence cannot itself grant a retry or another claim.
    with pytest.raises(Conflict):
        restarted.claim_delivery(
            "intent-1", expected_version=failed.version, attempt_id="premature"
        )
    authorized = restarted.authorize_failed_retry(
        "intent-1",
        expected_version=failed.version,
        attempt_id=failed.attempt_id,
        failed_dispatch_id=failed.dispatch_id,
        authenticated_settled_failure_ref="settled:retained-report",
        verified_prerequisite_ref="prerequisite:retained-report",
    )
    assert authorized.state == "PENDING"
    with pytest.raises(Conflict):
        restarted.record_event(
            "intent-1",
            attempt_id=failed.attempt_id,
            event_id="late-report-after-retry",
            event_type="ORCA_BLOCKER_REPORT",
            payload=payload,
        )


def test_retained_blocker_report_requires_exact_failed_dispatch_and_scope(tmp_path):
    store, _ = make(tmp_path / "retained-blocker-negative.sqlite3")
    admitted(store, intent_id="one", task_id="task-one")
    failed = settled_failure(
        store, intent_id="one", attempt="attempt-one", dispatch="dispatch-one"
    )

    def append(intent_id, attempt_id, event_id, payload):
        return store.record_event(
            intent_id,
            attempt_id=attempt_id,
            event_id=event_id,
            event_type="ORCA_BLOCKER_REPORT",
            payload=payload,
        )

    with pytest.raises(Conflict):
        append(
            "one",
            "stale-attempt",
            "stale-attempt-report",
            blocker_report_payload(failed, "dispatch-one"),
        )
    with pytest.raises(Conflict):
        append(
            "one",
            "attempt-one",
            "wrong-dispatch-report",
            blocker_report_payload(failed, "unexpected-dispatch"),
        )
    with pytest.raises(InvalidProof):
        append(
            "one",
            "attempt-one",
            "wrong-scope-report",
            {**blocker_report_payload(failed, "dispatch-one"), "run_id": "other-run"},
        )

    admitted(store, intent_id="two", task_id="task-two")
    second_claim = store.claim_delivery(
        "two", expected_version=1, attempt_id="attempt-two"
    )
    store.record_event(
        "two",
        attempt_id=second_claim.attempt_id,
        event_id="ordinary-event",
        event_type="BLOCKER",
        payload={"kind": "ordinary"},
    )
    with pytest.raises(InvalidProof):
        append(
            "two",
            "attempt-two",
            "cross-intent-report",
            blocker_report_payload(failed, "dispatch-one"),
        )

    admitted(store, intent_id="unknown", task_id="task-unknown")
    unknown_bound = claimed(
        store,
        intent_id="unknown",
        attempt="attempt-unknown",
        dispatch="dispatch-unknown",
    )
    unknown = store.record_worker_result(
        "unknown",
        attempt_id=unknown_bound.attempt_id,
        dispatch_id=unknown_bound.dispatch_id,
        result="UNKNOWN",
        outcome="external effect uncertain",
    )
    with pytest.raises(Conflict):
        store.record_event(
            "unknown",
            attempt_id=unknown.attempt_id,
            event_id="unknown-report",
            event_type="ORCA_BLOCKER_REPORT",
            payload=blocker_report_payload(unknown, unknown.dispatch_id),
        )
    assert store.get_intent("unknown") == unknown


def test_retained_blocker_report_and_retry_authorization_are_atomic(tmp_path):
    path = tmp_path / "retained-blocker-race.sqlite3"
    store, clock = make(path)
    admitted(store, retry_limit=1)
    failed = settled_failure(store)
    payload = blocker_report_payload(failed, failed.dispatch_id)
    barrier = threading.Barrier(2)

    def append_report():
        local = make(path, clock)[0]
        barrier.wait()
        try:
            return local.record_event(
                "intent-1",
                attempt_id=failed.attempt_id,
                event_id="race-report",
                event_type="ORCA_BLOCKER_REPORT",
                payload=payload,
            )
        except Conflict:
            return False

    def authorize():
        local = make(path, clock)[0]
        barrier.wait()
        return local.authorize_failed_retry(
            "intent-1",
            expected_version=failed.version,
            attempt_id=failed.attempt_id,
            failed_dispatch_id=failed.dispatch_id,
            authenticated_settled_failure_ref="race-settled-failure",
            verified_prerequisite_ref="race-current-prerequisite",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        report_future = pool.submit(append_report)
        authorization_future = pool.submit(authorize)
        report_was_appended = report_future.result()
        authorized = authorization_future.result()

    assert authorized.state == "PENDING"
    assert store.get_intent("intent-1") == authorized
    report_events = [
        event
        for event in store.events("intent-1", attempt_id=failed.attempt_id)
        if event["event_type"] == "ORCA_BLOCKER_REPORT"
    ]
    assert bool(report_events) is report_was_appended
    if report_was_appended:
        with pytest.raises(Conflict):
            store.record_event(
                "intent-1",
                attempt_id=failed.attempt_id,
                event_id="late-after-race-retry",
                event_type="ORCA_BLOCKER_REPORT",
                payload=payload,
            )


def test_unique_collisions_are_domain_conflicts_and_remediation_spans_tasks(tmp_path):
    store, _ = make(tmp_path / "unique.sqlite3")
    first, created = store.create_remediation(
        intent_id="rem-1",
        task_id="task-a",
        run_id="run-a",
        campaign_id="campaign-1",
        prerequisite_key="postgres",
        contract_fingerprint=CFP,
        campaign_fingerprint=PFP,
    )
    again, created_again = store.create_remediation(
        intent_id="rem-2",
        task_id="task-b",
        run_id="run-b",
        campaign_id="campaign-1",
        prerequisite_key="postgres",
        contract_fingerprint=CFP,
        campaign_fingerprint=PFP,
    )
    assert created and not created_again and first.intent_id == again.intent_id
    with pytest.raises(Conflict):
        store.create_remediation(
            intent_id="rem-1",
            task_id="task-c",
            run_id="run-c",
            campaign_id="campaign-2",
            prerequisite_key="redis",
            contract_fingerprint="c" * 64,
            campaign_fingerprint=PFP,
        )
    with pytest.raises(Conflict):
        store.admit_intent(
            intent_id="rem-1",
            task_id="other",
            run_id="other",
            campaign_id="campaign-2",
            contract_fingerprint="c" * 64,
            campaign_fingerprint=PFP,
        )


def test_dispatch_id_cannot_be_reused_across_intents(tmp_path):
    store, _ = make(tmp_path / "dispatches.sqlite3")
    admitted(store, intent_id="one", task_id="task-one")
    claimed(
        store,
        intent_id="one",
        attempt="attempt-one",
        dispatch="globally-unique-dispatch",
    )
    admitted(store, intent_id="two", task_id="task-two")
    with pytest.raises(Conflict):
        claimed(
            store,
            intent_id="two",
            attempt="attempt-two",
            dispatch="globally-unique-dispatch",
        )
