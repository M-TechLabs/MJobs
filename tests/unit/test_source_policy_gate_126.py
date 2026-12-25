"""Fail-closed application gates consuming MJ-REQ-125 source policy."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from packages.domain.profile import JobPreferences
from services.applications import source_policy_gate as gate
from services.automation.source_submission_policy import (
    resolve_source_submission_policy,
)


def profile_with(policy=None, *, switches=None):
    preferences = JobPreferences().model_dump()
    if policy is not None:
        preferences["source_submission_policy"] = policy
    if switches is not None:
        preferences["automation_switches"] = switches
    return {"id": "fixture-profile", "preferences": preferences}


ALLOW_UNKNOWN = {
    "sources": {},
    "unknown": {"autofill": True, "autosubmit": True},
}


class SourceAutofillGateTests(unittest.TestCase):
    def test_default_rows_and_unknown_fallback(self):
        profile = profile_with()
        self.assertEqual(gate.evaluate_source_autofill(profile, "greenhouse").reasons, ())
        self.assertEqual(gate.evaluate_source_autofill(profile, "Workday").reasons, ())
        self.assertEqual(gate.evaluate_source_autofill(profile, "unlisted").reasons, ())

        denied = gate.evaluate_source_autofill(profile_with({
            "sources": {"greenhouse": {"autofill": False, "autosubmit": True}},
            "unknown": {"autofill": True, "autosubmit": False},
        }), "Greenhouse")
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reasons, (gate.SOURCE_AUTOFILL_DISABLED,))

        unknown_denied = gate.evaluate_source_autofill(profile_with({
            "sources": {},
            "unknown": {"autofill": False, "autosubmit": True},
        }), "ashby")
        self.assertFalse(unknown_denied.allowed)
        self.assertEqual(unknown_denied.reasons, (gate.SOURCE_AUTOFILL_DISABLED,))

    def test_missing_malformed_or_unavailable_policy_fails_closed(self):
        malformed = profile_with({
            "sources": {"greenhouse": {"autofill": True, "autosubmit": True}},
            "unknown": {"autofill": True, "autosubmit": False},
            "unexpected": True,
        })
        for profile in (malformed, None, [], "profile"):
            with self.subTest(profile=type(profile).__name__):
                decision = gate.evaluate_source_autofill(profile, "greenhouse")
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reasons, (gate.SOURCE_SUBMISSION_POLICY_INVALID,),
                )

        for outcome in (None, [], {}, {"matched": "PROVIDER"},
                        {"matched": "PROVIDER", "autofill": True,
                         "autosubmit": False, "autosubmit_authorized": False,
                         "reasons": "not-a-list"}):
            with self.subTest(outcome=outcome):
                with patch.object(gate, "resolve_source_submission_policy",
                                  return_value=outcome):
                    decision = gate.evaluate_source_autofill(
                        profile_with(), "greenhouse")
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reasons, (gate.SOURCE_SUBMISSION_POLICY_INVALID,),
                )

        with patch.object(gate, "resolve_source_submission_policy",
                          side_effect=RuntimeError("secret")):
            decision = gate.evaluate_source_autofill(profile_with(), "greenhouse")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, (gate.SOURCE_SUBMISSION_POLICY_INVALID,))
        self.assertNotIn("secret", " ".join(decision.reasons))


class SourceAutosubmitGateTests(unittest.TestCase):
    def test_row_global_switch_and_external_gate_are_all_required(self):
        enabled_switch = {"auto_submit_enabled": True}
        profile = profile_with(switches=enabled_switch)
        allowed = gate.evaluate_source_autosubmit(
            profile, "greenhouse", external_submissions_enabled=True)
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.reasons, ())

        workday = gate.evaluate_source_autosubmit(
            profile, "Workday", external_submissions_enabled=True)
        self.assertFalse(workday.allowed)
        self.assertEqual(workday.reasons, (gate.SOURCE_AUTOSUBMIT_DISABLED,))

        unknown = gate.evaluate_source_autosubmit(
            profile, "unlisted", external_submissions_enabled=True)
        self.assertFalse(unknown.allowed)
        self.assertEqual(unknown.reasons, (gate.SOURCE_AUTOSUBMIT_DISABLED,))

        switch_off = gate.evaluate_source_autosubmit(
            profile_with(switches={"auto_submit_enabled": False}),
            "greenhouse", external_submissions_enabled=True)
        self.assertFalse(switch_off.allowed)
        self.assertEqual(
            switch_off.reasons, ("AUTOMATION_AUTO_SUBMIT_DISABLED",),
        )

        external_off = gate.evaluate_source_autosubmit(
            profile, "greenhouse", external_submissions_enabled=False)
        self.assertFalse(external_off.allowed)
        self.assertEqual(external_off.reasons, ("EXTERNAL_SUBMISSION_DISABLED",))

        both_off = gate.evaluate_source_autosubmit(
            profile_with(switches={"auto_submit_enabled": False}),
            "greenhouse", external_submissions_enabled=False)
        self.assertFalse(both_off.allowed)
        self.assertEqual(both_off.reasons, (
            "AUTOMATION_AUTO_SUBMIT_DISABLED", "EXTERNAL_SUBMISSION_DISABLED",
        ))

    def test_user_override_can_admit_an_unknown_source_only_with_all_gates(self):
        profile = profile_with(
            ALLOW_UNKNOWN, switches={"auto_submit_enabled": True})
        allowed = gate.evaluate_source_autosubmit(
            profile, "custom-ats", external_submissions_enabled=True)
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.reasons, ())
        blocked = gate.evaluate_source_autosubmit(
            profile, "custom-ats", external_submissions_enabled=False)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.reasons, ("EXTERNAL_SUBMISSION_DISABLED",))

        overridden = profile_with({
            "sources": {"greenhouse": {"autofill": True, "autosubmit": True}},
            "unknown": {"autofill": True, "autosubmit": False},
        }, switches={"auto_submit_enabled": True})
        self.assertTrue(gate.evaluate_source_autosubmit(
            overridden, "greenhouse", external_submissions_enabled=True).allowed)
        self.assertEqual(gate.evaluate_source_autosubmit(
            overridden, "unlisted", external_submissions_enabled=True).reasons,
            (gate.SOURCE_AUTOSUBMIT_DISABLED,))

    def test_invalid_or_unavailable_policy_fails_closed(self):
        malformed = profile_with({
            "sources": {"greenhouse": {"autofill": True, "autosubmit": True}},
            "unknown": {"autofill": True, "autosubmit": False},
            "unexpected": True,
        }, switches={"auto_submit_enabled": True})
        for profile, provider, external in (
                (malformed, "greenhouse", True),
                (None, "greenhouse", True),
                ({"preferences": []}, "greenhouse", True)):
            with self.subTest(profile=type(profile).__name__):
                decision = gate.evaluate_source_autosubmit(
                    profile, provider, external_submissions_enabled=external)
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reasons, (gate.SOURCE_SUBMISSION_POLICY_INVALID,),
                )

        with patch.object(gate, "resolve_source_submission_policy",
                          side_effect=RuntimeError("unavailable")):
            decision = gate.evaluate_source_autosubmit(
                profile_with(switches={"auto_submit_enabled": True}),
                "greenhouse", external_submissions_enabled=True)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, (gate.SOURCE_SUBMISSION_POLICY_INVALID,))

        # A claimed authorization without the row flag remains denied.
        inconsistent = {
            "provider": "greenhouse", "matched": "PROVIDER",
            "autofill": True, "autosubmit": False,
            "autosubmit_authorized": True, "reasons": [],
        }
        with patch.object(gate, "resolve_source_submission_policy",
                          return_value=inconsistent):
            decision = gate.evaluate_source_autosubmit(
                profile_with(), "greenhouse", external_submissions_enabled=True)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, (gate.SOURCE_AUTOSUBMIT_DISABLED,))

        # Missing failure reasons fall back to a denial instead of allowing.
        reasonless = {
            "provider": "greenhouse", "matched": "PROVIDER",
            "autofill": True, "autosubmit": True,
            "autosubmit_authorized": False, "reasons": [],
        }
        with patch.object(gate, "resolve_source_submission_policy",
                          return_value=reasonless):
            decision = gate.evaluate_source_autosubmit(
                profile_with(), "greenhouse", external_submissions_enabled=True)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, (gate.SOURCE_AUTOSUBMIT_DISABLED,))

    def test_present_falsy_non_mapping_stored_policy_is_invalid(self):
        for stored in (None, [], "", False, 0):
            with self.subTest(stored=stored):
                preferences = JobPreferences().model_dump()
                preferences["source_submission_policy"] = stored
                profile = {
                    "id": "fixture-profile",
                    "preferences": {
                        **preferences,
                        "automation_switches": {"auto_submit_enabled": True},
                    },
                }
                autofill = gate.evaluate_source_autofill(profile, "greenhouse")
                self.assertFalse(autofill.allowed)
                self.assertEqual(
                    autofill.reasons, (gate.SOURCE_SUBMISSION_POLICY_INVALID,),
                )
                autosubmit = gate.evaluate_source_autosubmit(
                    profile, "greenhouse", external_submissions_enabled=True)
                self.assertFalse(autosubmit.allowed)
                self.assertEqual(
                    autosubmit.reasons, (gate.SOURCE_SUBMISSION_POLICY_INVALID,),
                )
                resolved = resolve_source_submission_policy(
                    profile, "greenhouse", external_submissions_enabled=True)
                self.assertEqual(resolved["matched"], "INVALID_POLICY")
                self.assertIs(resolved["autofill"], False)
                self.assertIs(resolved["autosubmit"], False)
                self.assertIs(resolved["autosubmit_authorized"], False)
                self.assertIn(
                    gate.SOURCE_SUBMISSION_POLICY_INVALID, resolved["reasons"],
                )


if __name__ == "__main__":
    unittest.main()
