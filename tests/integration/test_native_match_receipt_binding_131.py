"""Synthetic mounted native execution must bind provenance to the live match."""
from unittest.mock import patch

from sqlalchemy import select

from packages.persistence import models as m
from services.applications import owned_ats_execution as execution
from services.applications.attempt_history import attempt_id_for_request
from services.applications.form_match_provenance_receipt import ACTION, read_selection_provenance
from tests.integration.test_owned_ats_execution import native_application, run_native


def test_mounted_receipt_matches_live_decisions(native_application):
    seen = []
    original = execution.review_native_form_matches

    def capture(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append(result)
        return result

    with patch.object(execution, "review_native_form_matches", side_effect=capture):
        application, operation = run_native(native_application, "match-binding", submit=False)
    assert application["state"] == "DRY_RUN_COMPLETE"
    attempt = attempt_id_for_request(native_application["app_id"], operation)
    receipt = read_selection_provenance(native_application["store"], native_application["app_id"], attempt)
    assert receipt is not None
    assert receipt["fields"] == sorted([
        {"field_key": r["field_id"], "status": r["status"], "tier": r["tier"],
         "control_id": r["control_id"], "reason": r["reason"]}
        for r in seen[-1]["fields"]
    ], key=lambda row: row["field_key"])
    assert native_application["faults"]["posts"] == 0


def test_mounted_tier_disagreement_refuses_receipt_and_interaction(native_application):
    original = execution.review_native_form_matches

    def disagree(*args, **kwargs):
        result = original(*args, **kwargs)
        result["fields"][0]["tier"] = "LABELS"
        return result

    with patch.object(execution, "review_native_form_matches", side_effect=disagree):
        application, _ = run_native(native_application, "match-disagreement", submit=False)
    assert application["state"] != "DRY_RUN_COMPLETE"
    with native_application["store"].engine.connect() as connection:
        receipts = list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == native_application["app_id"], m.audit.c.action == ACTION)).scalars())
    assert receipts == []
    assert native_application["faults"]["posts"] == 0
