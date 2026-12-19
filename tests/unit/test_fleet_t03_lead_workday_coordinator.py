"""The recovery coordinator always consults current workspace/application state."""
import pytest

from services.applications.multipage_state import MultipageStateError
from services.applications.workday_recovery import reconcile_workday_checkpoint
from tests.integration.test_fleet_t03_lead_workday_recovery import observation, recovery


def reconcile(store, action, version, **kwargs):
    return reconcile_workday_checkpoint(
        store, "profile", "application", action=action,
        expected_version=version, request_id=f"direct-{action}-{version}",
        current_observation=observation("My Information"),
        operation_mode="FIXTURE", **kwargs,
    )


def test_authoritative_version_and_workspace_prevent_stale_resume(recovery):
    store, _, _ = recovery
    created = reconcile(store, "INITIALIZE", 0)
    assert created["decision"] == "INITIALIZED"
    resumed = reconcile(store, "RESUME", 1)
    assert resumed["decision"] == "RESUME_FROM_CONFIRMED_STEP"
    assert resumed["state"] == created["state"]
    assert resumed["execute"] is False
    with pytest.raises(MultipageStateError, match="reload") as error:
        reconcile(store, "RESUME", 0)
    assert error.value.code == "MULTIPAGE_VERSION_CONFLICT"
    with pytest.raises(MultipageStateError) as error:
        reconcile_workday_checkpoint(
            store, "profile", "application", action="RESUME", request_id="wrong-mode",
            expected_version=1, current_observation=observation("My Information"),
            operation_mode="PERSONAL",
        )
    assert error.value.code == "WORKSPACE_MODE_MISMATCH"


@pytest.mark.parametrize("action,version,request_id,code", [
    ("FINAL_SUBMIT", 0, "request", "INVALID_ACTION"),
    ("INITIALIZE", True, "request", "INVALID_VERSION"),
    ("INITIALIZE", 0, "request with spaces", "INVALID_REQUEST_ID"),
])
def test_invalid_direct_requests_never_persist(recovery, action, version, request_id, code):
    store, _, _ = recovery
    with pytest.raises(MultipageStateError) as error:
        reconcile_workday_checkpoint(
            store, "profile", "application", action=action, request_id=request_id,
            expected_version=version, current_observation=observation("My Information"),
            operation_mode="FIXTURE",
        )
    assert error.value.code == code
    assert store.count("audit_events") == 0


CLEARED = {"authentication_required": False, "answer_known": True, "sensitive": False}


def _gate_reconcile(store, action, version, signals):
    return reconcile(store, action, version, gate_signals=signals)


def test_absent_attestations_require_manual_authentication(recovery):
    store, _, _ = recovery
    created = reconcile(store, "INITIALIZE", 0)
    resumed = reconcile(store, "RESUME", 1)
    for result in (created, resumed):
        assert result["gate"] == {"status": "AUTHENTICATION_REQUIRED",
                                  "reason": "USER_AUTHENTICATION_REQUIRED", "cleared": False}
        assert result["automation_cleared"] is False
        assert result["manual_authentication_required"] is True
        assert result["execute"] is False
        assert result["manual_intervention_required"] is True


@pytest.mark.parametrize("signals", [
    {}, "cleared", ["authentication_required"],
    dict(CLEARED, authentication_required="no"),
    dict(CLEARED, answer_known=1),
    dict(CLEARED, sensitive=None),
    {"authentication_required": False, "sensitive": False},
    {"authentication_required": False, "answer_known": True},
    dict(CLEARED, unexpected_flag=True, sensitive=True),
])
def test_malformed_or_unknown_signals_fail_closed(recovery, signals):
    store, _, _ = recovery
    result = _gate_reconcile(store, "INITIALIZE", 0, signals)
    assert result["gate"]["cleared"] is False
    assert result["automation_cleared"] is False
    assert result["execute"] is False


def test_explicit_cleared_attestations_pass_gate_without_new_capability(recovery):
    from services.applications.adapters.workday import WorkdayApplicationAdapter

    store, _, _ = recovery
    created = _gate_reconcile(store, "INITIALIZE", 0, CLEARED)
    assert created["gate"] == {"status": "READY_FOR_REVIEW",
                               "reason": "SUPPORTED_KNOWN_ANSWER", "cleared": True}
    assert created["automation_cleared"] is True
    assert created["manual_authentication_required"] is False
    assert created["execute"] is False
    assert created["manual_intervention_required"] is True
    caps = WorkdayApplicationAdapter().capabilities()
    assert caps["live_form_interaction"] is False and caps["submission"] is False


def test_cleared_gate_without_confirmed_state_is_not_automation_cleared(recovery):
    store, _, _ = recovery
    result = _gate_reconcile(store, "NEXT", 0, CLEARED)  # not initialized
    assert result["state"] is None
    assert result["gate"]["cleared"] is True
    assert result["automation_cleared"] is False
