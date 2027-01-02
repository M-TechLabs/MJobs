"""#108: withdrawn or ambiguous legal profile input refuses retry/recovery admission.

The shared retry/recovery blocker is used by the public retry API and the worker
recovery path. A queued APPLY_MOCK operation must not become runnable again when
its pinned legal declaration is changed, withdrawn or persisted unreadably.
"""
import pytest
from sqlalchemy import create_engine

from packages.persistence import models as m
from packages.persistence.store import identity
from services.applications.run_requests import application_retry_blocker
from services.documents.fact_eligibility import approved_fact_row


MARKER = "SYNTHETIC_RETRY_LEGAL_VALUE_DO_NOT_ECHO"


def _legacy_operation_connection(*, pinned, current, operation_params=None,
                                 insert_versions=True, snapshot_id_overrides=None, fact_ids=None,
                                 fact_rows=(), saved_versions=(), saved_timestamps=None,
                                 save_sequences=True):
    """Return a connection with one synthetic legacy APPLY_MOCK queue row."""
    engine = create_engine("sqlite://")
    for table in (
        m.profiles, m.profile_versions, m.routes, m.applications, m.attempts,
        m.operations, m.application_automation_mode_changes, m.facts, m.audit,
        m.uploaded_resumes, m.resume_revisions,
    ):
        table.create(engine)
    connection = engine.connect()
    transaction = connection.begin()
    connection.execute(m.profiles.insert().values(
        id="synthetic", name="Synthetic", email="synthetic@example.invalid",
        version=current["version"],
    ))
    if insert_versions:
        rows = (pinned, current) if pinned["version"] != current["version"] else (current,)
        for row in rows:
            connection.execute(m.profile_versions.insert().values(
                id=(snapshot_id_overrides or {}).get(
                    row["version"], identity("synthetic", row["version"])),
                profile_id=row.get("stored_profile_id", "synthetic"),
                version=row.get("stored_version", row["version"]),
                contact=row["contact"], answers=[],
            ))
    for index, version in enumerate(saved_versions, start=1):
        payload = {"version": version}
        if save_sequences:
            payload["save_sequence"] = index
        timestamp = (
            saved_timestamps[index - 1] if saved_timestamps is not None
            else f"2026-01-01T00:00:{index:02}+00:00"
        )
        connection.execute(m.audit.insert().values(
            id=f"save-{index}", entity_id="synthetic", action="PROFILE_SAVED",
            payload=payload, timestamp=timestamp,
        ))
    connection.execute(m.routes.insert().values(
        id="route-1", job_id="job-1", company_id="company-1",
        provider="mock-ats", tenant="example", requisition="B",
        url="http://127.0.0.1:1/ats/mock/example/B",
    ))
    connection.execute(m.applications.insert().values(
        id="app-1", job_id="job-1", route_id="route-1", profile_id="synthetic",
        profile_version=pinned["version"], state="PREPARED", target="MOCK",
        fact_ids=fact_ids or [], trace={}, document_version=1,
        created_at="2026-01-01T00:00:00Z",
    ))
    for row in fact_rows:
        connection.execute(m.facts.insert().values(**row))
    connection.execute(m.operations.insert().values(
        id="op-1", kind="APPLY_MOCK", entity_id="app-1",
        params=operation_params or {"submit": False},
        state="DEAD_LETTERED",
        updated_at="2026-01-01T00:00:00Z",
    ))
    return engine, connection, transaction


def _blocker(*, pinned, current, operation_params=None, insert_versions=True,
             snapshot_id_overrides=None, fact_ids=None, fact_rows=(), saved_versions=(),
             saved_timestamps=None, save_sequences=True):
    engine, connection, transaction = _legacy_operation_connection(
        pinned=pinned, current=current, operation_params=operation_params,
        insert_versions=insert_versions, snapshot_id_overrides=snapshot_id_overrides,
        fact_ids=fact_ids,
        fact_rows=fact_rows, saved_versions=saved_versions,
        saved_timestamps=saved_timestamps, save_sequences=save_sequences,
    )
    try:
        operation = dict(connection.execute(m.operations.select().where(
            m.operations.c.id == "op-1",
        )).mappings().one())
        return application_retry_blocker(connection, operation)
    finally:
        transaction.rollback()
        connection.close()
        engine.dispose()


def _contact(field, value):
    return {"preferences": {field: value}}


def test_withdrawn_legal_declaration_blocks_retry_admission():
    blocker = _blocker(
        pinned={"version": "v1", "contact": _contact(
            "criminal_history_attestation", MARKER)},
        current={"version": "v2", "contact": _contact(
            "criminal_history_attestation", "")},
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_changed_legal_declaration_blocks_retry_admission():
    blocker = _blocker(
        pinned={"version": "v1", "contact": _contact(
            "work_authorization", MARKER)},
        current={"version": "v2", "contact": _contact(
            "work_authorization", "SYNTHETIC_OTHER_VALUE")},
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_same_version_unreadable_legal_input_blocks_retry_admission():
    blocker = _blocker(
        pinned={"version": "v1", "contact": _contact(
            "sponsorship_needs", "MAYBE")},
        current={"version": "v1", "contact": _contact(
            "sponsorship_needs", "MAYBE")},
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_nonlegal_profile_change_with_same_legal_value_allows_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": _contact(
            "criminal_history_attestation", MARKER)},
        current={"version": "v2", "contact": _contact(
            "criminal_history_attestation", MARKER)},
    )
    assert blocker is None


def test_legacy_null_pinned_snapshot_blocks_instead_of_being_treated_as_missing():
    blocker = _blocker(
        pinned={"version": "v1", "contact": None},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "legacy-null-snapshot"},
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_noncanonical_pinned_snapshot_blocks_even_when_version_matches():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "noncanonical-snapshot"},
        snapshot_id_overrides={"v1": "wrong-snapshot-id"},
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_legacy_outbox_missing_version_snapshot_remains_retryable():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "legacy-outbox"},
        insert_versions=False,
    )
    assert blocker is None


def test_contracted_run_missing_version_snapshot_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={
            "request_id": "contracted-run", "submit": False,
            "run_contract_version": 1,
        },
        insert_versions=False,
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_legacy_unbound_outbox_ignores_fact_receipt_changes_without_snapshot():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "legacy-unbound-facts"},
        insert_versions=False,
        fact_ids=["python"],
        fact_rows=(
            {
                "id": "pinned-python", "profile_id": "synthetic",
                "version": "v1", "fact_id": "python", "kind": "skill",
                "text": "Python", "source": "fictional-source",
                "verified": True, "user_approved": True, "confidence": 100,
            },
            {
                "id": "current-python", "profile_id": "synthetic",
                "version": "v2", "fact_id": "python", "kind": "skill",
                "text": "Python", "source": "changed-source",
                "verified": True, "user_approved": False, "confidence": 90,
            },
        ),
    )
    assert blocker is None


def _fact_row(**overrides):
    row = {
        "profile_id": "synthetic",
        "kind": "skill",
        "text": "Python",
        "source": "synthetic-source",
        "verified": True,
        "user_approved": True,
        "confidence": 100,
    }
    row.update(overrides)
    return row


def test_repeated_legacy_restore_chain_keeps_same_approved_source_retryable():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "legacy-chain"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-python", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(
                id="row-v3-python", version="v3", fact_id="row-v2-python",
            ),
        ),
    )
    assert blocker is None


def test_logical_reidentification_after_legacy_restore_keeps_same_approved_source_retryable():
    blocker = _blocker(
        pinned={"version": "v2", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "legacy-reidentify"},
        fact_ids=["row-v1-python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-python", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(id="row-v3-python", version="v3", fact_id="python"),
        ),
    )
    assert blocker is None


def test_archived_approved_same_text_copy_does_not_rescue_withdrawn_source():
    blocker = _blocker(
        pinned={"version": "v2", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "legacy-archived-withdraw"},
        fact_ids=["row-v1-python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-python", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(
                id="row-v3-python", version="v3", fact_id="python",
                user_approved=False,
            ),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_unrelated_approved_same_text_copy_does_not_rescue_legacy_source():
    blocker = _blocker(
        pinned={"version": "v2", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "legacy-unrelated-copy"},
        fact_ids=["row-v1-python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-python", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(id="row-v3-other", version="v3", fact_id="other"),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_duplicate_persisted_current_fact_identifier_blocks_ambiguous_retry():
    for second_approved in (False, True):
        blocker = _blocker(
            pinned={"version": "v1", "contact": {}},
            current={"version": "v2", "contact": {}},
            operation_params={"request_id": "duplicate-identifier"},
            fact_ids=["python"],
            fact_rows=(
                _fact_row(id="row-v1-python", version="v1", fact_id="python"),
                _fact_row(id="row-v2-python-a", version="v2", fact_id="python"),
                _fact_row(
                    id="row-v2-python-b", version="v2", fact_id="python",
                    user_approved=second_approved,
                ),
            ),
        )
        assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_same_version_duplicate_current_fact_identifier_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v1", "contact": {}},
        operation_params={"request_id": "same-version-duplicate"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python-a", version="v1", fact_id="python"),
            _fact_row(id="row-v1-python-b", version="v1", fact_id="python"),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_changed_fact_kind_blocks_retry_even_when_approved_text_is_same():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "changed-fact-kind"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-python", version="v2", fact_id="python",
                kind="certification",
            ),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_out_of_range_confidence_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "invalid-fact-confidence"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-python", version="v2", fact_id="python",
                confidence=101,
            ),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_nan_confidence_is_not_an_approved_fact():
    assert approved_fact_row(_fact_row(confidence=float("nan"))) is None


def test_intermediate_fork_resolved_to_one_current_source_allows_explicit_logical_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "intermediate-fork-resolved"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(id="row-v2-logical", version="v2", fact_id="python"),
            _fact_row(id="row-v3-python", version="v3", fact_id="python"),
        ),
    )
    assert blocker is None


def test_intermediate_fork_with_withdrawn_branch_allows_explicit_logical_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "intermediate-fork-withdrawn"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(id="row-v2-logical", version="v2", fact_id="python"),
            _fact_row(id="row-v3-python", version="v3", fact_id="python"),
            _fact_row(
                id="row-v3-legacy", version="v3", fact_id="row-v2-legacy",
                user_approved=False,
            ),
        ),
    )
    assert blocker is None


def test_retired_alias_after_restore_pinned_legacy_allows_explicit_logical_retry():
    blocker = _blocker(
        pinned={"version": "v2", "contact": {}},
        current={"version": "v4", "contact": {}},
        operation_params={"request_id": "retired-alias-logical-root"},
        fact_ids=["row-v1-python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(id="row-v3-logical", version="v3", fact_id="python"),
            _fact_row(
                id="row-v3-legacy", version="v3", fact_id="row-v2-legacy",
            ),
            _fact_row(id="row-v4-logical", version="v4", fact_id="python"),
        ),
    )
    assert blocker is None


def test_converged_historical_roots_same_value_reapproval_allows_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "converged-roots-reapproved"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="root-a", version="v1", fact_id="python"),
            _fact_row(id="root-b", version="v1", fact_id="sql"),
            _fact_row(
                id="root-a-legacy", version="v2", fact_id="root-a",
            ),
            _fact_row(
                id="root-b-legacy", version="v2", fact_id="root-b",
            ),
            _fact_row(id="sql", version="v3", fact_id="root-a"),
        ),
    )
    assert blocker is None


def test_converged_historical_roots_conflicting_value_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "converged-roots-conflict"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="root-a", version="v1", fact_id="python"),
            _fact_row(
                id="root-b", version="v1", fact_id="sql",
                text="SQL",
            ),
            _fact_row(
                id="root-a-legacy", version="v2", fact_id="root-a",
            ),
            _fact_row(
                id="root-b-legacy", version="v2", fact_id="root-b",
                text="SQL",
            ),
            _fact_row(id="sql", version="v3", fact_id="root-a"),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_converged_historical_roots_withdrawn_current_alias_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "converged-roots-withdrawn"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="root-a", version="v1", fact_id="python"),
            _fact_row(id="root-b", version="v1", fact_id="sql"),
            _fact_row(
                id="root-a-legacy", version="v2", fact_id="root-a",
            ),
            _fact_row(
                id="root-b-legacy", version="v2", fact_id="root-b",
            ),
            _fact_row(
                id="sql", version="v3", fact_id="root-a",
                user_approved=False,
            ),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_converged_historical_roots_withdrawn_linked_source_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "converged-roots-linked-withdrawn"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="root-a", version="v1", fact_id="python"),
            _fact_row(
                id="root-b", version="v1", fact_id="sql",
                user_approved=False,
            ),
            _fact_row(
                id="root-a-legacy", version="v2", fact_id="root-a",
            ),
            _fact_row(
                id="root-b-legacy", version="v2", fact_id="root-b",
                user_approved=False,
            ),
            _fact_row(id="sql", version="v3", fact_id="root-a"),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_withdrawn_pinned_approved_fact_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "withdrawn-pinned-approved-fact"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(
                id="row-v1-python", version="v1", fact_id="python",
                user_approved=False,
            ),
            _fact_row(id="row-v2-python", version="v2", fact_id="python"),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_legacy_alias_reapproval_after_historical_withdrawal_allows_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v4", "contact": {}},
        operation_params={"request_id": "legacy-alias-reapproved-history"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(
                id="row-v3-legacy", version="v3", fact_id="row-v1-python",
                user_approved=False,
            ),
            _fact_row(id="row-v4-legacy", version="v4", fact_id="row-v1-python"),
        ),
    )
    assert blocker is None


def test_removed_logical_withdrawal_still_blocks_legacy_alias_continuation():
    blocker = _blocker(
        pinned={"version": "v2", "contact": {}},
        current={"version": "v4", "contact": {}},
        operation_params={"request_id": "logical-withdrawal-alias"},
        fact_ids=["row-v1-python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-alias", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(
                id="row-v3-python", version="v3", fact_id="python",
                user_approved=False,
            ),
            _fact_row(
                id="row-v4-alias", version="v4", fact_id="row-v1-python",
            ),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_superseded_value_before_pinned_legacy_alias_does_not_block():
    for earlier_approved in (True, False):
        blocker = _blocker(
            pinned={"version": "v2", "contact": {}},
            current={"version": "v3", "contact": {}},
            operation_params={"request_id": f"pre-pin-superseded-{earlier_approved}"},
            fact_ids=["row-v1-python"],
            fact_rows=(
                _fact_row(
                    id="row-v1-python", version="v1", fact_id="python",
                    text="Earlier approved value", user_approved=earlier_approved,
                ),
                _fact_row(
                    id="row-v2-alias", version="v2", fact_id="row-v1-python",
                    text="Pinned approved value",
                ),
                _fact_row(
                    id="row-v3-alias", version="v3", fact_id="row-v2-alias",
                    text="Pinned approved value",
                ),
            ),
        )
        assert blocker is None


@pytest.mark.parametrize("historical_approved", [True, False])
@pytest.mark.parametrize("saved_versions,refused", [
    (("root", "other", "pin", "current"), False),
    (("root", "other", "pin", "other", "current"), True),
    (("root", "pin", "current"), True),
])
def test_nonancestor_receipt_requires_evidence_it_was_superseded(
    historical_approved, saved_versions, refused,
):
    blocker = _blocker(
        pinned={"version": "pin", "contact": {}},
        current={"version": "current", "contact": {}},
        fact_ids=["root-row"],
        fact_rows=(
            _fact_row(id="root-row", version="root", fact_id="python"),
            _fact_row(id="other-row", version="other", fact_id="python",
                      text="Superseded value", user_approved=historical_approved),
            _fact_row(id="pinned-alias", version="pin", fact_id="root-row"),
            _fact_row(id="current-alias", version="current", fact_id="pinned-alias"),
        ),
        saved_versions=saved_versions,
    )
    assert blocker == ("APPLICATION_RUN_INPUT_CHANGED" if refused else None)


@pytest.mark.parametrize("historical_approved", [True, False])
def test_clock_rollback_does_not_make_later_conflicting_receipt_pre_pin(
    historical_approved,
):
    blocker = _blocker(
        pinned={"version": "pin", "contact": {}},
        current={"version": "current", "contact": {}},
        fact_ids=["root-row"],
        fact_rows=(
            _fact_row(id="root-row", version="root", fact_id="python"),
            _fact_row(id="other-row", version="other", fact_id="python",
                      text="Superseded value", user_approved=historical_approved),
            _fact_row(id="pinned-alias", version="pin", fact_id="root-row"),
            _fact_row(id="current-alias", version="current", fact_id="pinned-alias"),
        ),
        saved_versions=("root", "other", "pin", "other", "current"),
        saved_timestamps=(
            "2026-01-01T00:00:01+00:00",
            "2026-01-01T00:00:02+00:00",
            "2026-01-01T00:00:03+00:00",
            "2025-01-01T00:00:00+00:00",
            "2026-01-01T00:00:05+00:00",
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_unsequenced_legacy_save_receipts_fail_closed_for_exemption():
    blocker = _blocker(
        pinned={"version": "pin", "contact": {}},
        current={"version": "current", "contact": {}},
        fact_ids=["root-row"],
        fact_rows=(
            _fact_row(id="root-row", version="root", fact_id="python"),
            _fact_row(id="other-row", version="other", fact_id="python",
                      text="Superseded value"),
            _fact_row(id="pinned-alias", version="pin", fact_id="root-row"),
            _fact_row(id="current-alias", version="current", fact_id="pinned-alias"),
        ),
        saved_versions=("root", "other", "pin", "current"),
        save_sequences=False,
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


@pytest.mark.parametrize("ancestor_approved", [True, False])
@pytest.mark.parametrize("current_fact_id", ["pinned-alias", "python"])
def test_pinned_authority_checks_linked_ancestor(current_fact_id, ancestor_approved):
    blocker = _blocker(
        pinned={"version": "pin", "contact": {}},
        current={"version": "current", "contact": {}},
        fact_ids=["pinned-alias"],
        fact_rows=(
            _fact_row(id="root-row", version="pin", fact_id="python",
                      text="Conflicting value" if ancestor_approved else "Python",
                      user_approved=ancestor_approved),
            _fact_row(id="pinned-alias", version="pin", fact_id="root-row"),
            _fact_row(id="current-row", version="current", fact_id=current_fact_id),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


@pytest.mark.parametrize("metadata", [
    {"stored_version": "other-version"},
    {"stored_profile_id": "other-profile"},
])
def test_legacy_canonical_snapshot_with_wrong_metadata_is_not_absent(metadata):
    blocker = _blocker(
        pinned={"version": "v1", "contact": None, **metadata},
        current={"version": "v2", "contact": {}},
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_every_requested_fact_id_must_resolve_to_pinned_approval():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "missing-pinned-fact"},
        fact_ids=["python", "missing"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(id="row-v2-python", version="v2", fact_id="python"),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_retired_legacy_alias_with_approved_conflicting_receipt_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v4", "contact": {}},
        operation_params={"request_id": "legacy-alias-conflicting-receipt"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
                text="SQL",
            ),
            _fact_row(
                id="row-v3-legacy", version="v3", fact_id="row-v1-python",
                user_approved=False,
            ),
            _fact_row(id="row-v4-legacy", version="v4", fact_id="row-v1-python"),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_intermediate_fork_all_approved_distinct_candidates_keeps_retryable():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v2", "contact": {}},
        operation_params={"request_id": "intermediate-fork-idempotent"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(id="row-v2-python", version="v2", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
        ),
    )
    assert blocker is None


def test_linear_restore_explicit_logical_approval_with_conflicting_alias_allows_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "linear-restore-conflicting-alias"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(id="row-v3-logical", version="v3", fact_id="python"),
            _fact_row(
                id="row-v3-alias", version="v3", fact_id="row-v1-python",
                user_approved=False,
            ),
        ),
    )
    assert blocker is None


def test_conflicting_approved_alias_with_different_text_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "linear-restore-conflicting-value"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(id="row-v3-logical", version="v3", fact_id="python"),
            _fact_row(
                id="row-v3-alias", version="v3", fact_id="row-v1-python",
                text="Python-Other",
            ),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_unapproved_explicit_logical_with_approved_alias_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "linear-restore-unapproved-logical"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(
                id="row-v3-logical", version="v3", fact_id="python",
                user_approved=False,
            ),
            _fact_row(
                id="row-v3-alias", version="v3", fact_id="row-v1-python",
            ),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_unapproved_legacy_continuation_blocks_retry():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "linear-restore-unapproved-legacy"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(
                id="row-v3-legacy", version="v3", fact_id="row-v2-legacy",
                user_approved=False,
            ),
        ),
    )
    assert blocker == "APPLICATION_RUN_INPUT_CHANGED"


def test_explicit_logical_and_approved_alias_same_value_keeps_retryable():
    blocker = _blocker(
        pinned={"version": "v1", "contact": {}},
        current={"version": "v3", "contact": {}},
        operation_params={"request_id": "linear-restore-approved-alias"},
        fact_ids=["python"],
        fact_rows=(
            _fact_row(id="row-v1-python", version="v1", fact_id="python"),
            _fact_row(
                id="row-v2-legacy", version="v2", fact_id="row-v1-python",
            ),
            _fact_row(id="row-v3-logical", version="v3", fact_id="python"),
            _fact_row(
                id="row-v3-alias", version="v3", fact_id="row-v1-python",
            ),
        ),
    )
    assert blocker is None
