"""Offline observation boundary controls for #131 decision provenance."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services.applications import owned_ats_execution as execution
from services.applications.owned_ats_fixture import OwnedATSFixtureError
from services.applications.form_match_provenance_receipt import build_selection_provenance
from tests.unit.test_form_match_provenance_receipt_131 import _analysis_for, _CONTROL_REQUIRED, _HASHES


class _Locator:
    def __init__(self, shape=None):
        self.shape = shape

    def count(self):
        return 0

    def evaluate(self, *_args, **_kwargs):
        return self.shape


class _Page:
    def __init__(self, fields):
        self.shape = {
            "action": "/ats/native/greenhouse/B/submit", "method": "post",
            "enctype": "multipart/form-data", "submit_controls": 1,
            "controls": [{"name": f["name"], "required": True, "disabled": False}
                         for f in fields],
        }

    def locator(self, selector):
        return _Locator(self.shape if selector == "form" else None)

    def content(self):
        return "<form>synthetic</form>"


def _observation(tier):
    analysis = _analysis_for("greenhouse")
    rows = [{"field_id": field["name"], "control_id": f"control-{i}",
             "tier": tier if i == 0 else "STABLE_ADAPTER_SELECTORS",
             "status": "MATCHED", "reason": None}
            for i, field in enumerate(analysis["fields"])]
    adapter = SimpleNamespace(analyze_page=lambda *_args, **_kwargs: deepcopy(analysis))
    with patch.object(execution, "review_native_form_matches",
                      return_value={"status": "PASS", "fields": rows}):
        return execution._observe(_Page(analysis["fields"]),
                                  {"provider": "greenhouse", "path": "/ats/native/greenhouse/B"},
                                  lambda: None, adapter=adapter)


def test_matching_live_decisions_are_accepted():
    assert _observation("STABLE_ADAPTER_SELECTORS")[1]["status"] == "PASS"


def test_invalid_live_tier_is_refused():
    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_FORM_REVIEW_REQUIRED"):
        _observation("INVALID")


def test_valid_live_fallback_tier_is_accepted():
    assert _observation("LABELS")[1]["status"] == "PASS"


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
