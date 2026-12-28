"""Synthetic mounted native execution must bind provenance to the live match."""
from contextlib import contextmanager
from copy import deepcopy
import sys

from sqlalchemy import select

from packages.persistence import models as m
from services.applications import owned_ats_execution as execution
from services.applications.attempt_history import attempt_id_for_request
from services.applications.form_match_provenance_receipt import ACTION, read_selection_provenance
from tests.integration.test_owned_ats_execution import native_application, run_native


@contextmanager
def _observe_matches(*, tier_override=None):
    """Inspect the real return values without replacing revision-tracked code."""
    seen = []
    prior = sys.getprofile()

    def observe(frame, event, result):
        if event == "return" and frame.f_code is execution.review_native_form_matches.__code__:
            if tier_override is not None and result["fields"]:
                result["fields"][0]["tier"] = tier_override
            seen.append(deepcopy(result))

    sys.setprofile(observe)
    try:
        yield seen
    finally:
        sys.setprofile(prior)


def test_mounted_receipt_matches_live_decisions(native_application):
    with _observe_matches(tier_override="LABELS") as seen:
        application, operation = run_native(native_application, "match-binding", submit=False)
    assert application["state"] == "DRY_RUN_COMPLETE"
    attempt = attempt_id_for_request(native_application["app_id"], operation)
    receipt = read_selection_provenance(native_application["store"], native_application["app_id"], attempt)
    assert receipt is not None
    assert any(row["tier"] == "LABELS" for row in receipt["fields"])
    assert receipt["fields"] == sorted([
        {"field_key": r["field_id"], "status": r["status"], "tier": r["tier"],
         "control_id": r["control_id"], "reason": r["reason"]}
        for r in seen[-1]["fields"]
    ], key=lambda row: row["field_key"])
    assert native_application["faults"]["posts"] == 0


def test_mounted_tier_disagreement_refuses_receipt_and_interaction(native_application):
    with _observe_matches(tier_override="INVALID") as seen:
        application, _ = run_native(native_application, "match-disagreement", submit=False)
    assert seen
    assert application["state"] != "DRY_RUN_COMPLETE"
    with native_application["store"].engine.connect() as connection:
        receipts = list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == native_application["app_id"], m.audit.c.action == ACTION)).scalars())
    assert receipts == []
    assert native_application["faults"]["posts"] == 0
