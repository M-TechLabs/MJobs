"""Offline builder boundary controls for #131 explicit decision provenance.

The adapter evidence entry accepts exact caller-supplied selection decisions and
must bind them to the observed control order; malformed or crossed decisions
fail closed before any receipt is recorded.
"""
from services.applications.form_match_provenance_receipt import build_selection_provenance
from tests.unit.test_form_match_provenance_receipt_131 import _analysis_for, _CONTROL_REQUIRED, _HASHES


def test_provenance_uses_exact_immutable_decisions_and_refuses_malformed():
    analysis = _analysis_for("greenhouse")
    snapshot = tuple((f["name"], "MATCHED", "LABELS", f"control-{i}", None)
                     for i, f in enumerate(analysis["fields"]))
    def build(decisions):
        return build_selection_provenance(
            provider="greenhouse", analysis=analysis, control_required=_CONTROL_REQUIRED,
            application_id="app", attempt_id="attempt", decisions=decisions, **_HASHES)

    payload = build(snapshot)
    assert payload is not None
    assert all(row["tier"] == "LABELS" for row in payload["fields"])
    assert build(snapshot[:-1]) is None
    assert build(list(snapshot)) is None
    assert build(snapshot[:-1] + (snapshot[0],)) is None
    wrong_control = ((snapshot[0][0], "MATCHED", "LABELS", "control-1", None),) + snapshot[1:]
    assert build(wrong_control) is None
    invalid_tier = ((snapshot[0][0], "MATCHED", [], "control-0", None),) + snapshot[1:]
    assert build(invalid_tier) is None
