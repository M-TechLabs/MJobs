"""Provider-free tests for the staged grounded section-recommendation engine.

Uses synthetic profiles only. No Store, migration, router, API, UI, provider, or
network dependency is exercised; those integrations remain separate follow-up work.
"""
from __future__ import annotations

import copy
import unittest

from services.career_profile.section_recommendations import (
    MAX_FACT_CONFIDENCE,
    MIN_FACT_CONFIDENCE,
    SECTIONS,
    SectionRecommendationError,
    build_recommendations,
    initial_decisions,
    selectable_goals,
)


BEFORE = {
    "headline": "Old headline",
    "about": "Old about",
    "experience": "Old experience",
    "skills": "Old skills",
}
GOALS = ["Systems Administrator"]


def fact(fact_id, *, kind="skill", text="Linux systems administration",
         source="synthetic-skills-record", verified=True, user_approved=True,
         confidence=90):
    return {
        "id": fact_id,
        "kind": kind,
        "text": text,
        "source": source,
        "verified": verified,
        "user_approved": user_approved,
        "confidence": confidence,
    }


def synthetic_profile(facts=None, preferences=None):
    if facts is None:
        facts = [
            fact("fact-summary", kind="summary",
                 text="Systems Administrator focused on reliable operations.",
                 source="synthetic-work-record", confidence=95),
            fact("fact-skill", text="Linux systems administration", confidence=90),
            fact("fact-experience", kind="experience",
                 text="Maintained Linux systems for a synthetic team.",
                 source="synthetic-role-record", confidence=92),
            fact("fact-pending", kind="experience",
                 text="Managed an enterprise platform team.",
                 source="synthetic-pending-record", verified=False,
                 user_approved=False, confidence=100),
            fact("fact-low", text="Kubernetes",
                 source="synthetic-low-confidence-record", confidence=79),
            fact("fact-unsourced", kind="accomplishment",
                 text="Cut downtime by 90%.", source=" ", confidence=100),
        ]
    if preferences is None:
        preferences = {
            "desired_roles": ["Systems Administrator"],
            "career_goals": "Improve reliable systems operations\nLead a small platform team",
        }
    return {
        "id": "synthetic-profile",
        "name": "Synthetic Candidate",
        "email": "synthetic@example.test",
        "preferences": preferences,
        "facts": facts,
        "answers": [],
    }


class ProfileSectionRecommendationEngineTests(unittest.TestCase):
    def test_deterministic_suggestions_use_only_authorized_facts_and_mark_gaps(self):
        profile = synthetic_profile()
        before_snapshot = copy.deepcopy(BEFORE)
        profile_snapshot = copy.deepcopy(profile)
        goals_snapshot = list(GOALS)

        first = build_recommendations(profile, GOALS, BEFORE)
        second = build_recommendations(profile, GOALS, BEFORE)

        self.assertEqual(first, second)
        self.assertEqual([item["section"] for item in first], list(SECTIONS))
        self.assertEqual(BEFORE, before_snapshot)
        self.assertEqual(profile, profile_snapshot)
        self.assertEqual(GOALS, goals_snapshot)
        by_section = {item["section"]: item for item in first}
        self.assertEqual(by_section["headline"]["fact_ids"], ["fact-summary", "fact-skill"])
        self.assertEqual(by_section["about"]["fact_ids"],
                         ["fact-summary", "fact-skill", "fact-experience"])
        self.assertEqual(by_section["experience"]["fact_ids"], ["fact-experience"])
        self.assertEqual(by_section["skills"]["fact_ids"], ["fact-skill"])
        for section, rec in by_section.items():
            self.assertTrue(rec["recommendation_id"].startswith(f"{section}-"))
            self.assertEqual(rec["fact_ids"],
                             [item["fact_id"] for item in rec["supporting_facts"]])
            self.assertEqual(rec["after_text"],
                             "\n".join(item["text"] for item in rec["supporting_facts"]))
        cited = {fact_id for rec in first for fact_id in rec["fact_ids"]}
        for denied in ("fact-pending", "fact-low", "fact-unsourced"):
            self.assertNotIn(denied, cited)
        self.assertIn("GOAL_NOT_DIRECTLY_SUPPORTED:Systems Administrator",
                      by_section["experience"]["missing_evidence"])
        self.assertIn("GOAL_NOT_DIRECTLY_SUPPORTED:Systems Administrator",
                      by_section["skills"]["missing_evidence"])
        self.assertNotIn("GOAL_NOT_DIRECTLY_SUPPORTED:Systems Administrator",
                         by_section["about"]["missing_evidence"])

    def test_confidence_bounds_are_inclusive_and_non_finite_or_malformed_values_are_denied(self):
        accepted = (MIN_FACT_CONFIDENCE, MAX_FACT_CONFIDENCE, 80.0, 100.0)
        for confidence in accepted:
            with self.subTest(confidence=confidence):
                profile = synthetic_profile(
                    facts=[fact("fact-boundary", text="Linux systems administration",
                                confidence=confidence)],
                    preferences={"desired_roles": ["Linux"], "career_goals": ""},
                )
                rec = next(item for item in build_recommendations(profile, ["Linux"], BEFORE)
                           if item["section"] == "skills")
                self.assertEqual(rec["fact_ids"], ["fact-boundary"])
                self.assertEqual(rec["after_text"], "Linux systems administration")

        denied = (
            79, 79.9, 100.1, 101, 1000, -1, 10 ** 400,
            float("nan"), float("inf"), float("-inf"),
            "95", None, True, False, [95], {"value": 95},
        )
        for confidence in denied:
            with self.subTest(confidence=confidence):
                profile = synthetic_profile(
                    facts=[fact("fact-invalid", text="Linux systems administration",
                                confidence=confidence)],
                    preferences={"desired_roles": ["Linux"], "career_goals": ""},
                )
                recommendations = build_recommendations(profile, ["Linux"], BEFORE)
                self.assertFalse(any("fact-invalid" in rec["fact_ids"] for rec in recommendations))
                skills = next(item for item in recommendations if item["section"] == "skills")
                self.assertEqual(skills["after_text"], "")
                self.assertIn("NO_APPROVED_FACTS_FOR_SECTION", skills["missing_evidence"])

        profile = synthetic_profile(
            facts=[fact("fact-missing")],
            preferences={"desired_roles": ["Linux"], "career_goals": ""},
        )
        del profile["facts"][0]["confidence"]
        self.assertFalse(any(
            "fact-missing" in rec["fact_ids"]
            for rec in build_recommendations(profile, ["Linux"], BEFORE)
        ))

    def test_unverified_unapproved_unsourced_or_malformed_facts_are_denied(self):
        good = fact("fact-good", kind="summary",
                    text="Systems Administrator focused on reliable operations.")
        changes = (
            ("verified false", {"verified": False}),
            ("verified truthy", {"verified": 1}),
            ("approved false", {"user_approved": False}),
            ("approved truthy", {"user_approved": "yes"}),
            ("empty source", {"source": ""}),
            ("whitespace source", {"source": "   "}),
            ("non-text source", {"source": 7}),
            ("empty text", {"text": ""}),
            ("whitespace text", {"text": "  "}),
            ("non-text text", {"text": 7}),
            ("unsupported kind", {"kind": "unsupported_kind"}),
            ("non-text kind", {"kind": 7}),
            ("oversize text", {"text": "x" * 10_001}),
        )
        for name, change in changes:
            with self.subTest(case=name):
                changed = dict(good, **change)
                profile = synthetic_profile(
                    facts=[changed],
                    preferences={"desired_roles": ["Systems Administrator"], "career_goals": ""},
                )
                recommendations = build_recommendations(profile, GOALS, BEFORE)
                self.assertFalse(any("fact-good" in rec["fact_ids"] for rec in recommendations))
                self.assertIn("NO_APPROVED_FACTS_FOR_SECTION",
                              recommendations[0]["missing_evidence"])

        malformed = synthetic_profile(
            facts=[
                None,
                "not-a-fact",
                ["nested"],
                {"id": " ", "kind": "skill", "text": "Linux", "source": "synthetic",
                 "verified": True, "user_approved": True, "confidence": 90},
                {"id": "x" * 129, "kind": "skill", "text": "Linux", "source": "synthetic",
                 "verified": True, "user_approved": True, "confidence": 90},
                fact("fact-non-string-id"),
            ],
            preferences={"desired_roles": ["Linux"], "career_goals": ""},
        )
        malformed["facts"][-1]["id"] = 42
        recommendations = build_recommendations(malformed, ["Linux"], BEFORE)
        self.assertFalse(any(rec["fact_ids"] for rec in recommendations))
        non_list = synthetic_profile(facts={"not": "a-list"})
        recommendations = build_recommendations(non_list, GOALS, BEFORE)
        self.assertTrue(all("NO_APPROVED_FACTS_FOR_SECTION" in rec["missing_evidence"]
                            for rec in recommendations))

    def test_duplicate_fact_ids_are_ambiguous_and_never_cited(self):
        profile = synthetic_profile(
            facts=[
                fact("duplicate-id", kind="skill", text="Linux systems administration"),
                fact("duplicate-id", kind="summary",
                     text="Systems Administrator focused on reliable operations."),
                fact("unique-id", kind="skill", text="Linux systems administration"),
            ],
            preferences={"desired_roles": ["Systems Administrator"], "career_goals": ""},
        )
        recommendations = build_recommendations(profile, GOALS, BEFORE)
        cited = [fact_id for rec in recommendations for fact_id in rec["fact_ids"]]
        self.assertNotIn("duplicate-id", cited)
        self.assertIn("unique-id", cited)

    def test_fact_id_via_fact_id_key_is_supported_and_sections_map_supported_kinds(self):
        rows = [
            {"fact_id": "fact-alias", "kind": "certification",
             "text": "Systems Administrator certification", "source": "synthetic-certificate",
             "verified": True, "user_approved": True, "confidence": 88},
        ]
        profile = synthetic_profile(
            facts=rows,
            preferences={"desired_roles": ["Systems Administrator"], "career_goals": ""},
        )
        by_section = {item["section"]: item
                      for item in build_recommendations(profile, GOALS, BEFORE)}
        self.assertEqual(by_section["headline"]["fact_ids"], ["fact-alias"])
        self.assertEqual(by_section["about"]["fact_ids"], [])
        self.assertEqual(by_section["experience"]["fact_ids"], [])
        self.assertEqual(by_section["skills"]["fact_ids"], ["fact-alias"])
        self.assertEqual(by_section["headline"]["after_text"],
                         "Systems Administrator certification")

    def test_lexical_relevance_orders_supported_facts_deterministically(self):
        profile = synthetic_profile(
            facts=[
                fact("fact-windows", text="Windows administration"),
                fact("fact-linux", text="Linux"),
                fact("fact-linux-systems", text="Linux systems"),
                fact("fact-tie-first", text="Linux tools"),
                fact("fact-tie-second", text="Linux utilities"),
            ],
            preferences={"desired_roles": ["Linux systems"], "career_goals": ""},
        )
        skills = next(item for item in build_recommendations(profile, ["Linux systems"], BEFORE)
                      if item["section"] == "skills")
        self.assertEqual(skills["fact_ids"], [
            "fact-linux-systems",
            "fact-linux",
            "fact-tie-first",
            "fact-tie-second",
            "fact-windows",
        ])
        self.assertEqual(skills["after_text"], "\n".join([
            "Linux systems", "Linux", "Linux tools", "Linux utilities", "Windows administration",
        ]))

    def test_missing_current_section_text_and_missing_section_inputs(self):
        profile = synthetic_profile()
        empty_before = dict(BEFORE, headline="", experience="   ")
        by_section = {item["section"]: item
                      for item in build_recommendations(profile, GOALS, empty_before)}
        self.assertIn("NO_CURRENT_SECTION_TEXT",
                      by_section["headline"]["missing_evidence"])
        self.assertIn("NO_CURRENT_SECTION_TEXT",
                      by_section["experience"]["missing_evidence"])
        self.assertNotIn("NO_CURRENT_SECTION_TEXT", by_section["about"]["missing_evidence"])
        self.assertEqual(by_section["headline"]["before_text"], "")

        invalid_inputs = (
            {"headline": "a", "about": "b", "experience": "c"},
            {**BEFORE, "extra": "d"},
            ["headline", "about", "experience", "skills"],
            {**BEFORE, "about": None},
            {**BEFORE, "skills": 12},
            {**BEFORE, "skills": "x" * 20_001},
        )
        for before in invalid_inputs:
            with self.subTest(before=before if not isinstance(before, dict) else "invalid-dict"):
                with self.assertRaises(SectionRecommendationError) as raised:
                    build_recommendations(profile, GOALS, before)
                self.assertEqual(raised.exception.code, "SECTION_INPUT_INVALID")

        empty_profile = synthetic_profile(
            facts=[],
            preferences={"desired_roles": ["Systems Administrator"], "career_goals": ""},
        )
        empty_before = {section: "" for section in SECTIONS}
        rec = build_recommendations(empty_profile, GOALS, empty_before)[0]
        self.assertEqual(rec["fact_ids"], [])
        self.assertIn("NO_CURRENT_SECTION_TEXT", rec["missing_evidence"])
        self.assertIn("NO_APPROVED_FACTS_FOR_SECTION", rec["missing_evidence"])

    def test_goal_selection_and_validation(self):
        profile = synthetic_profile(preferences={
            "desired_roles": [
                "Systems Administrator", "systems administrator ", 123, "", "x",
                "A" * 500, "B" * 501,
            ],
            "career_goals": " Lead team \n\nImprove ops\nlead team\n",
        })
        self.assertEqual(selectable_goals(profile), [
            "Systems Administrator", "x", "A" * 500, "Lead team", "Improve ops",
        ])
        self.assertEqual(selectable_goals(None), [])
        self.assertEqual(selectable_goals({}), [])
        self.assertEqual(selectable_goals({"preferences": {"desired_roles": "not-a-list"}}), [])
        many = synthetic_profile(preferences={
            "desired_roles": [f"Role {index}" for index in range(25)],
            "career_goals": "",
        })
        self.assertEqual(selectable_goals(many), [f"Role {index}" for index in range(20)])

        for selected in ([], None, "Systems Administrator", (GOALS[0],)):
            with self.subTest(selected=selected):
                with self.assertRaises(SectionRecommendationError) as raised:
                    build_recommendations(synthetic_profile(), selected, BEFORE)
                self.assertEqual(raised.exception.code, "SELECT_GOAL_REQUIRED")
        for selected in (
            ["Invented Role"],
            ["Systems Administrator", "Systems Administrator"],
            ["Systems Administrator", 7],
        ):
            with self.subTest(selected=selected):
                with self.assertRaises(SectionRecommendationError) as raised:
                    build_recommendations(synthetic_profile(), selected, BEFORE)
                self.assertEqual(raised.exception.code, "GOAL_NOT_AVAILABLE")
        missing_preferences = synthetic_profile(preferences=None)
        missing_preferences.pop("preferences")
        with self.assertRaises(SectionRecommendationError) as raised:
            build_recommendations(missing_preferences, GOALS, BEFORE)
        self.assertEqual(raised.exception.code, "GOAL_NOT_AVAILABLE")

    def test_initial_decisions_are_pending_and_do_not_mutate_recommendations(self):
        recommendations = build_recommendations(synthetic_profile(), GOALS, BEFORE)
        snapshot = copy.deepcopy(recommendations)
        decisions = initial_decisions(recommendations)
        self.assertEqual(recommendations, snapshot)
        self.assertEqual(set(decisions), {item["recommendation_id"] for item in recommendations})
        self.assertTrue(all(value == {"decision": "PENDING", "edited_text": None}
                            for value in decisions.values()))
        self.assertEqual(initial_decisions(recommendations), decisions)


if __name__ == "__main__":
    unittest.main()
