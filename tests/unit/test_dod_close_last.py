"""Closure ordering is distinct from a recorded local DoD PASS."""
from copy import deepcopy
import json
from unittest.mock import patch

import pytest

from tools.verification import dod_close_last as dod


@pytest.fixture
def inputs():
    scope = {"schema_version": 1, "repository": dod.REPOSITORY, "umbrella_issue": 294,
             "issues": [18, 294, 525, 1839],
             "requirements": {"18": "MJ-REQ-017", "294": "MJ-REQ-293"}}
    plan = "| #18 Sources | P1 |\n| #294 DoD | P0 |\n| #525 Audit | P1 |\n| 1 | #1839 Dashboard | UI |\n"
    issues = [{"number": n, "state": "OPEN" if n == 294 else "CLOSED",
               "stateReason": None if n == 294 else "COMPLETED"} for n in scope["issues"]]
    index = {"requirements": [{"issue": int(n), "id": identifier, "status": "PASS"}
                              for n, identifier in scope["requirements"].items()]}
    return scope, plan, issues, index


def test_clear_ordering_does_not_authorize_closure(inputs):
    report = dod.assess(*inputs)
    assert report["result"] == "PREREQUISITES_CLEAR_REVIEW_REQUIRED"
    assert not report["closure_authorized"]
    assert report["acceptance_proof"] == "NOT_EVALUATED"


def test_pass_umbrella_cannot_hide_open_prerequisite(inputs):
    inputs[2][0].update(state="OPEN", stateReason=None)
    report = dod.assess(*inputs)
    assert report["result"] == "BLOCKED"
    assert report["open_prerequisites"] == [18]


@pytest.mark.parametrize("reason", ["NOT_PLANNED", "DUPLICATE"])
def test_owner_disposition_is_never_inferred(inputs, reason):
    inputs[2][2]["stateReason"] = reason
    assert {"issue": 525, "reason": "OWNER_DISPOSITION_REVIEW_REQUIRED"} in dod.assess(*inputs)["blockers"]


def test_closed_issue_with_partial_acceptance_blocks(inputs):
    inputs[3]["requirements"][0]["status"] = "PARTIAL"
    assert dod.assess(*inputs)["blockers"][0]["reason"] == "RECORDED_ACCEPTANCE_NOT_PASS"


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "extra", "unknown", "null", "no_reason"])
def test_incomplete_or_invalid_inventory_fails_closed(inputs, mutation):
    rows = inputs[2]
    if mutation == "missing":
        rows.pop()
    elif mutation == "duplicate":
        rows.append(deepcopy(rows[0]))
    elif mutation == "extra":
        rows.append({"number": 1889, "state": "OPEN"})
    elif mutation == "unknown":
        rows[0]["state"] = "UNKNOWN"
    elif mutation == "null":
        rows[0] = None
    else:
        rows[0].pop("stateReason")
    with pytest.raises(ValueError):
        dod.assess(*inputs)


def test_plan_changes_and_duplicate_rows_fail_closed(inputs):
    scope, plan, issues, index = inputs
    for altered in (plan + "| #1889 New | P1 |\n", plan + "| #18 Again | P1 |\n"):
        with pytest.raises(ValueError):
            dod.assess(scope, altered, issues, index)


def test_deleted_requirement_mapping_fails_closed(inputs):
    inputs[3]["requirements"].pop(0)
    with pytest.raises(ValueError, match="MAPPING_MISMATCH"):
        dod.assess(*inputs)


def test_previously_closed_umbrella_requires_reconciliation(inputs):
    inputs[2][1].update(state="CLOSED", stateReason="COMPLETED")
    assert dod.assess(*inputs)["blockers"][0]["reason"] == "UMBRELLA_ALREADY_CLOSED_RECONCILE"


def test_github_missing_alias_is_not_a_closed_issue():
    with patch.object(dod.subprocess, "run") as run:
        run.return_value.stdout = json.dumps({"data": {"repository": {}}})
        with pytest.raises(ValueError, match="Incomplete GitHub"):
            dod.github_issues([294])


def test_github_batches_include_closed_issues_and_use_timeout():
    calls = []
    def respond(command, **kwargs):
        calls.append((command, kwargs))
        batch = list(range(1, 31)) if len(calls) == 1 else [31]
        payload = {f"i{n}": {"number": n, "state": "CLOSED", "stateReason": "COMPLETED"} for n in batch}
        from types import SimpleNamespace
        return SimpleNamespace(stdout=json.dumps({"data": {"repository": payload}}))
    with patch.object(dod.subprocess, "run", side_effect=respond):
        assert len(dod.github_issues(list(range(1, 32)))) == 31
    assert len(calls) == 2
    assert all(kwargs["timeout"] == 30 for _, kwargs in calls)


def test_checked_in_scope_preserves_owner_holds_and_ui():
    scope = json.loads((dod.ROOT / dod.SCOPE).read_text())
    issues = dod.validate_scope(scope)
    assert {525, 904, 905, *range(1839, 1857)} <= set(issues)
    assert not {1886, 1888, 1889} & set(issues)
