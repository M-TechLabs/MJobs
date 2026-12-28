"""Synthetic mounted native execution persists #131 selection provenance.

The native observation/receipt writer reconstructs ordered-matching decisions
from the analyzed controls when no caller supplies live decisions, and binds
the value-free provenance receipt to the observation receipt digests.
"""
from services.applications.attempt_history import attempt_id_for_request
from services.applications.form_match_provenance_receipt import (
    FIELD_KEYS,
    read_selection_provenance,
)
from tests.integration.test_owned_ats_execution import native_application, run_native


def test_mounted_native_execution_persists_reconstructed_selection_provenance(native_application):
    application, operation = run_native(native_application, "match-binding", submit=False)
    assert application["state"] == "DRY_RUN_COMPLETE"
    attempt = attempt_id_for_request(native_application["app_id"], operation)
    receipt = read_selection_provenance(native_application["store"], native_application["app_id"], attempt)
    assert receipt is not None
    assert receipt["provider"] == native_application["provider"]
    assert [row["field_key"] for row in receipt["fields"]] == sorted(FIELD_KEYS)
    assert all(row["status"] == "MATCHED"
               and row["tier"] == "STABLE_ADAPTER_SELECTORS"
               and row["reason"] is None
               for row in receipt["fields"])
    assert native_application["faults"]["posts"] == 0
