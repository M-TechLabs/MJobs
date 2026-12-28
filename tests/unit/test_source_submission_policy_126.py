"""Unit contract for MJ-REQ-125 source-specific submission policy."""
from __future__ import annotations

import unittest

from pydantic import ValidationError

from packages.domain.profile import JobPreferences, SourceSubmissionPolicy
from services.automation.source_submission_policy import (
    normalize_source_provider,
    resolve_source_submission_policy,
    source_autofill_allowed,
    source_autosubmit_authorized,
)

DEFAULT_SOURCES = {
    "greenhouse": {"autofill": True, "autosubmit": True},
    "lever": {"autofill": True, "autosubmit": True},
    "workday": {"autofill": True, "autosubmit": False},
}


def profile_with(policy=None, *, switches=None):
    preferences = JobPreferences().model_dump()
    if policy is not None:
        preferences["source_submission_policy"] = policy
    if switches is not None:
        preferences["automation_switches"] = switches
    return {"id": "fixture-profile", "preferences": preferences}


class SourceSubmissionPolicyModelTests(unittest.TestCase):
    def test_defaults_match_requirement_example(self):
        policy = SourceSubmissionPolicy()
        self.assertEqual(policy.model_dump()["sources"], DEFAULT_SOURCES)
        self.assertEqual(
            policy.unknown.model_dump(),
            {"autofill": True, "autosubmit": False},
        )
        default = JobPreferences()
        self.assertEqual(
            default.source_submission_policy.model_dump(),
            {"sources": DEFAULT_SOURCES,
             "unknown": {"autofill": True, "autosubmit": False}},
        )

    def test_source_keys_normalize_case_and_reject_invalid_shapes(self):
        policy = SourceSubmissionPolicy.model_validate({
            "sources": {
                "Greenhouse": {"autofill": False, "autosubmit": False},
            },
            "unknown": {"autofill": True, "autosubmit": False},
        })
        self.assertTrue(policy.sources["greenhouse"].autofill is False)

        bad_payloads = [
            {"sources": {"unknown": {"autofill": True, "autosubmit": False}}},
            {"sources": {"Bad Provider!": {"autofill": True, "autosubmit": False}}},
            {"sources": {"greenhouse": {"autofill": 1, "autosubmit": False}}},
            {"sources": {"greenhouse": {"autofill": True}}},
            {"sources": {"greenhouse": {"autofill": True, "autosubmit": False,
                                        "extra": True}}},
            {"sources": {}, "unknown": {"autofill": True}},
            {"sources": {"Greenhouse": {"autofill": True, "autosubmit": False},
                         "greenhouse": {"autofill": True, "autosubmit": False}}},
            {"sources": {"ashby": {"autofill": True, "autosubmit": False}},
             "unexpected": True},
            {"sources": {
                f"source-{index}": {"autofill": True, "autosubmit": False}
                for index in range(65)
            }},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=str(payload)[:120]):
                with self.assertRaises((ValidationError, ValueError)):
                    SourceSubmissionPolicy.model_validate(payload)

    def test_normalize_provider_rejects_unknown_and_malformed_values(self):
        for value, expected in (
            ("Greenhouse", "greenhouse"),
            ("  LEVER ", "lever"),
            ("workday", "workday"),
            ("ashby", "ashby"),
            ("unknown", None),
            ("", None),
            ("bad provider", None),
            (None, None),
            (123, None),
            ("é", None),
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_source_provider(value), expected)


class SourceSubmissionPolicyResolutionTests(unittest.TestCase):
    def test_requirement_defaults_resolve_per_source_with_unknown_fallback(self):
        profile = profile_with()
        cases = [
            ("greenhouse", "PROVIDER", True, True),
            ("Greenhouse", "PROVIDER", True, True),
            ("lever", "PROVIDER", True, True),
            ("workday", "PROVIDER", True, False),
            ("ashby", "UNKNOWN", True, False),
            ("unknown", "UNKNOWN", True, False),
            (None, "UNKNOWN", True, False),
        ]
        for provider, matched, autofill, autosubmit in cases:
            with self.subTest(provider=provider):
                resolved = resolve_source_submission_policy(profile, provider)
                self.assertEqual(resolved["matched"], matched)
                self.assertIs(resolved["autofill"], autofill)
                self.assertIs(resolved["autosubmit"], autosubmit)
                self.assertIs(resolved["autosubmit_authorized"], False)

    def test_user_overrides_are_resolved_and_missing_provider_stays_unknown(self):
        profile = profile_with({
            "sources": {
                "Greenhouse": {"autofill": False, "autosubmit": False},
                "workday": {"autofill": True, "autosubmit": True},
            },
            "unknown": {"autofill": False, "autosubmit": False},
        })
        greenhouse = resolve_source_submission_policy(profile, "greenhouse")
        self.assertEqual((greenhouse["autofill"], greenhouse["autosubmit"]),
                         (False, False))
        workday = resolve_source_submission_policy(profile, "workday")
        self.assertEqual((workday["autofill"], workday["autosubmit"]), (True, True))
        lever = resolve_source_submission_policy(profile, "lever")
        self.assertEqual(lever["matched"], "UNKNOWN")
        self.assertEqual((lever["autofill"], lever["autosubmit"]), (False, False))
        self.assertFalse(source_autofill_allowed(profile, "lever"))
        self.assertFalse(source_autosubmit_authorized(profile, "workday"))

    def test_pause_all_overrides_submission_opt_in_without_editing_source_preferences(self):
        profile = profile_with(switches={"auto_submit_enabled": True, "paused": True})
        policy = resolve_source_submission_policy(
            profile, "greenhouse", external_submissions_enabled=True,
        )
        self.assertTrue(policy["autosubmit"])
        self.assertFalse(policy["autosubmit_authorized"])
        self.assertTrue(policy["autofill"])

    def test_autosubmit_authorization_requires_both_global_gates(self):
        switches_on = {"auto_submit_enabled": True}
        profile = profile_with(switches=switches_on)
        # External submission stays OFF by deployment policy.
        resolved = resolve_source_submission_policy(profile, "greenhouse")
        self.assertIs(resolved["autosubmit"], True)
        self.assertIs(resolved["autosubmit_authorized"], False)
        self.assertCountEqual(resolved["reasons"], (
            "EXTERNAL_SUBMISSION_DISABLED",
        ))

        # Global Auto Submit switch OFF blocks even if external were enabled.
        no_switch = profile_with(switches={"auto_submit_enabled": False})
        resolved = resolve_source_submission_policy(
            no_switch, "greenhouse", external_submissions_enabled=True,
        )
        self.assertIs(resolved["autosubmit_authorized"], False)
        self.assertEqual(resolved["reasons"], ["AUTOMATION_AUTO_SUBMIT_DISABLED"])
        self.assertFalse(source_autosubmit_authorized(
            no_switch, "greenhouse", external_submissions_enabled=True,
        ))

        # All gates explicit in memory permit only the configured true row.
        enabled = resolve_source_submission_policy(
            profile, "greenhouse", external_submissions_enabled=True,
        )
        self.assertIs(enabled["autosubmit_authorized"], True)
        self.assertEqual(enabled["reasons"], [])
        self.assertTrue(source_autosubmit_authorized(
            profile, "greenhouse", external_submissions_enabled=True,
        ))
        self.assertFalse(source_autosubmit_authorized(
            profile, "workday", external_submissions_enabled=True,
        ))
        self.assertFalse(source_autosubmit_authorized(
            profile, "custom-ats", external_submissions_enabled=True,
        ))

        # A user can opt an unknown row in; existing global gates still apply.
        custom = profile_with({
            "sources": {},
            "unknown": {"autofill": True, "autosubmit": True},
        }, switches=switches_on)
        self.assertFalse(source_autosubmit_authorized(
            custom, "custom-ats", external_submissions_enabled=False,
        ))
        self.assertTrue(source_autosubmit_authorized(
            custom, "custom-ats", external_submissions_enabled=True,
        ))

    def test_malformed_stored_policy_or_switches_fail_closed(self):
        malformed_policy = profile_with({
            "sources": {"greenhouse": {"autofill": True, "autosubmit": True}},
            "unknown": {"autofill": True, "autosubmit": False},
            "unexpected": True,
        }, switches={"auto_submit_enabled": True})
        resolved = resolve_source_submission_policy(
            malformed_policy, "greenhouse", external_submissions_enabled=True,
        )
        self.assertEqual(resolved["matched"], "INVALID_POLICY")
        self.assertIs(resolved["autofill"], False)
        self.assertIs(resolved["autosubmit"], False)
        self.assertIs(resolved["autosubmit_authorized"], False)
        self.assertIn("SOURCE_SUBMISSION_POLICY_INVALID", resolved["reasons"])

        malformed_switches = profile_with(switches={"auto_submit_enabled": "yes"})
        resolved = resolve_source_submission_policy(
            malformed_switches, "greenhouse", external_submissions_enabled=True,
        )
        self.assertIs(resolved["autosubmit"], True)
        self.assertIs(resolved["autosubmit_authorized"], False)
        self.assertIn("AUTOMATION_AUTO_SUBMIT_DISABLED", resolved["reasons"])

        missing_preferences = {"id": "fixture-profile"}
        resolved = resolve_source_submission_policy(missing_preferences, "greenhouse")
        self.assertEqual(resolved["matched"], "PROVIDER")
        self.assertIs(resolved["autosubmit"], True)
        self.assertIs(resolved["autosubmit_authorized"], False)
        fallback = resolve_source_submission_policy(missing_preferences, None)
        self.assertEqual(fallback["matched"], "UNKNOWN")
        self.assertIs(fallback["autosubmit"], False)

        invalid_env = resolve_source_submission_policy(
            profile_with(switches={"auto_submit_enabled": True}),
            "greenhouse",
            environ={"MJOBS_SUBMISSION_HOURLY_LIMIT": "bad"},
        )
        self.assertIs(invalid_env["autosubmit_authorized"], False)

    def test_non_mapping_profile_or_preferences_fail_closed(self):
        for bad_profile in (None, [], "profile", 123):
            with self.subTest(profile=repr(bad_profile)):
                resolved = resolve_source_submission_policy(
                    bad_profile, "greenhouse", external_submissions_enabled=True,
                )
                self.assertEqual(resolved["matched"], "INVALID_POLICY")
                self.assertIs(resolved["autofill"], False)
                self.assertIs(resolved["autosubmit"], False)
                self.assertIs(resolved["autosubmit_authorized"], False)
                self.assertIn("SOURCE_SUBMISSION_POLICY_INVALID", resolved["reasons"])
                self.assertFalse(source_autofill_allowed(bad_profile, "greenhouse"))
                self.assertFalse(source_autosubmit_authorized(
                    bad_profile, "greenhouse", external_submissions_enabled=True,
                ))

        for bad_prefs in ([], "", False, 0, "corrupt"):
            with self.subTest(preferences=repr(bad_prefs)):
                profile = {"id": "fixture-profile", "preferences": bad_prefs}
                resolved = resolve_source_submission_policy(
                    profile, "greenhouse", external_submissions_enabled=True,
                )
                self.assertEqual(resolved["matched"], "INVALID_POLICY")
                self.assertIs(resolved["autofill"], False)
                self.assertIs(resolved["autosubmit"], False)
                self.assertIs(resolved["autosubmit_authorized"], False)
                self.assertIn("SOURCE_SUBMISSION_POLICY_INVALID", resolved["reasons"])
                self.assertFalse(source_autofill_allowed(profile, "greenhouse"))

    def test_non_boolean_external_submission_override_fails_closed(self):
        profile = profile_with(switches={"auto_submit_enabled": True})
        for value in ("yes", 1, [], {}):
            with self.subTest(external_submissions_enabled=repr(value)):
                resolved = resolve_source_submission_policy(
                    profile, "greenhouse", external_submissions_enabled=value,
                )
                self.assertIs(resolved["autosubmit_authorized"], False)
                self.assertIn("EXTERNAL_SUBMISSION_DISABLED", resolved["reasons"])


if __name__ == "__main__":
    unittest.main()
