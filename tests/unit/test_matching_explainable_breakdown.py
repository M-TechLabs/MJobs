"""Unit and contract tests for Explainable Matching Breakdown (MJ-REQ-114)."""

import unittest

from services.matching.explainable_breakdown import (
    MatchFactorItem,
    build_explainable_match_breakdown,
    build_saved_match_breakdown,
    format_canonical_breakdown_text,
    generate_job_match_explanation,
    parse_explainable_text_block,
)


CANONICAL_SPEC_EXAMPLE = """+20 System Administrator title match
+12 Active Directory
+10 Windows Server
+8 PowerShell
+7 Microsoft 365
+6 VMware
+6 Remote US
+5 salary range
+5 relevant infrastructure experience

-5 bachelor's preferred
-3 Azure certification preferred

Score: 91"""


def _contribution(dimension, weight, raw_score, weighted, *, source="posting",
                  evidence_ref=None, explanation="Synthetic contribution."):
    provenance = {"source": source}
    if evidence_ref is not None:
        provenance["evidence_ref"] = evidence_ref
    return {
        "dimension": dimension,
        "weight": weight,
        "raw_score": raw_score,
        "weighted_contribution": weighted,
        "explanation": explanation,
        "provenance": provenance,
    }


class ExplainableBreakdownUnitTests(unittest.TestCase):
    def test_canonical_spec_example_preserves_score_and_discloses_subtotal_mismatch(self):
        breakdown = parse_explainable_text_block(CANONICAL_SPEC_EXAMPLE)

        # The persisted/printed score is authoritative and is not rewritten.
        self.assertEqual(breakdown["total_score"], 91)
        self.assertEqual(breakdown["state"], "MISMATCH")
        self.assertEqual(breakdown["positive_points_sum"], 79)
        self.assertEqual(breakdown["negative_points_deduction"], 8)
        self.assertEqual(breakdown["signed_subtotal"], 71)
        self.assertEqual(breakdown["reconciliation"], {
            "saved_score": 91,
            "signed_subtotal": 71,
            "difference": 20,
            "reason": "signed contributions do not reproduce the saved score",
        })
        self.assertEqual(breakdown["category"], "EXCELLENT")
        self.assertEqual(len(breakdown["positive_factors"]), 9)
        self.assertEqual(len(breakdown["negative_factors"]), 2)
        self.assertEqual(breakdown["unknown_factors"], [])

        # Check signed factor lines.
        self.assertEqual(breakdown["positive_factors"][0]["formatted_line"],
                         "+20 System Administrator title match")
        self.assertEqual(breakdown["positive_factors"][1]["formatted_line"], "+12 Active Directory")
        self.assertEqual(breakdown["positive_factors"][8]["formatted_line"],
                         "+5 relevant infrastructure experience")
        self.assertEqual(breakdown["negative_factors"][0]["formatted_line"],
                         "-5 bachelor's preferred")
        self.assertEqual(breakdown["negative_factors"][1]["formatted_line"],
                         "-3 Azure certification preferred")

        # The literal sample stays visible and the 20-point gap stays explained.
        self.assertIn("Score: 91", breakdown["formatted_text"])
        self.assertIn("-5 bachelor's preferred", breakdown["formatted_text"])
        self.assertIn(
            "Reconciliation: signed subtotal 71; saved score 91; difference 20",
            breakdown["formatted_text"],
        )
        self.assertNotIn("bachelor's preferred\"", breakdown["formatted_text"])

        # Re-parsing the normalized text is stable and does not invent a factor.
        again = parse_explainable_text_block(breakdown["formatted_text"])
        self.assertEqual(again["total_score"], 91)
        self.assertEqual(again["signed_subtotal"], 71)
        self.assertEqual(again["state"], "MISMATCH")
        self.assertEqual(len(again["positive_factors"]), 9)
        self.assertEqual(len(again["negative_factors"]), 2)

    def test_build_explainable_match_breakdown_math(self):
        positives = [
            MatchFactorItem(points=30, description="Senior Python Developer title"),
            MatchFactorItem(points=20, description="FastAPI expertise"),
            MatchFactorItem(points=20, description="PostgreSQL"),
            MatchFactorItem(points=10, description="Remote work"),
        ]
        negatives = [
            MatchFactorItem(points=-5, description="AWS certification preferred"),
        ]

        breakdown = build_explainable_match_breakdown(
            positive_factors=positives,
            negative_factors=negatives,
        )

        self.assertEqual(breakdown["positive_points_sum"], 80)
        self.assertEqual(breakdown["negative_points_deduction"], 5)
        self.assertEqual(breakdown["signed_subtotal"], 75)
        self.assertEqual(breakdown["total_score"], 75)
        self.assertEqual(breakdown["state"], "READY")
        self.assertIsNone(breakdown["reconciliation"])
        self.assertEqual(breakdown["category"], "STRONG")
        self.assertIn("+30 Senior Python Developer title", breakdown["formatted_text"])
        self.assertIn("-5 AWS certification preferred", breakdown["formatted_text"])
        self.assertIn("Score: 75", breakdown["formatted_text"])

    def test_clamping_to_zero_and_hundred_discloses_the_cap(self):
        over_pos = [MatchFactorItem(points=120, description="Over-qualified match")]
        b1 = build_explainable_match_breakdown(positive_factors=over_pos)
        self.assertEqual(b1["total_score"], 100)
        self.assertEqual(b1["signed_subtotal"], 120)
        self.assertEqual(b1["state"], "MISMATCH")
        self.assertEqual(b1["reconciliation"]["difference"], -20)
        self.assertIn("caps the signed subtotal", b1["reconciliation"]["reason"])
        self.assertEqual(b1["category"], "EXCEPTIONAL")

        huge_neg = [MatchFactorItem(points=-150, description="Missing all requirements")]
        b2 = build_explainable_match_breakdown(positive_factors=[], negative_factors=huge_neg)
        self.assertEqual(b2["total_score"], 0)
        self.assertEqual(b2["signed_subtotal"], -150)
        self.assertEqual(b2["state"], "MISMATCH")
        self.assertEqual(b2["category"], "POOR")

    def test_unknown_factors_are_visible_and_never_counted(self):
        breakdown = build_explainable_match_breakdown(
            positive_factors=[MatchFactorItem(points=40, description="Skills")],
            unknown_factors=[MatchFactorItem(
                points=0, description="AI intensity", dimension="ai_intensity",
                evidence="UNKNOWN", unknown=True,
            )],
            explicit_score=40,
        )

        self.assertEqual(breakdown["state"], "READY")
        self.assertEqual(breakdown["signed_subtotal"], 40)
        (unknown,) = breakdown["unknown_factors"]
        self.assertTrue(unknown["unknown"])
        self.assertEqual(unknown["points"], 0)
        self.assertEqual(unknown["formatted_line"], "UNKNOWN AI intensity")
        self.assertIn("UNKNOWN AI intensity", breakdown["formatted_text"])
        self.assertIn("Score: 40", breakdown["formatted_text"])

    def test_parse_retains_unknown_lines_without_counting_them(self):
        breakdown = parse_explainable_text_block(
            "+40 Skills\n\nUNKNOWN AI intensity\n\nScore: 40"
        )
        self.assertEqual(breakdown["state"], "READY")
        self.assertEqual(breakdown["signed_subtotal"], 40)
        self.assertEqual(len(breakdown["unknown_factors"]), 1)
        self.assertEqual(breakdown["unknown_factors"][0]["description"], "AI intensity")
        self.assertIn("UNKNOWN AI intensity", breakdown["formatted_text"])

    def test_score_only_text_is_explicitly_unavailable(self):
        breakdown = parse_explainable_text_block("Score: 91")
        self.assertEqual(breakdown["total_score"], 91)
        self.assertEqual(breakdown["state"], "UNAVAILABLE")
        self.assertEqual(breakdown["signed_subtotal"], 0)
        self.assertIn("no signed factors", breakdown["reconciliation"]["reason"])

    def test_saved_snapshot_projection_preserves_score_and_provenance(self):
        components = {"scoring_contributions": [
            _contribution("skills", 100, 96, 90.0, source="LEGACY_MATCH_BASELINE"),
            _contribution("education", 10, 0, -5.0, source="EDUCATION_RULES",
                          evidence_ref="job:education"),
            _contribution("ai_intensity", 20, None, None, source="UNKNOWN"),
        ]}

        breakdown = build_saved_match_breakdown(85.0, components)

        # The saved score is authoritative even though it is unrelated to the
        # synthetic contribution net; the difference is disclosed, not invented.
        self.assertEqual(breakdown["total_score"], 85.0)
        self.assertEqual(breakdown["signed_subtotal"], 85.0)
        self.assertEqual(breakdown["state"], "READY")
        self.assertEqual(breakdown["positive_factors"][0]["points"], 90.0)
        self.assertEqual(breakdown["negative_factors"][0]["points"], -5.0)
        self.assertEqual(breakdown["negative_factors"][0]["formatted_line"], "-5 Education")
        self.assertEqual(breakdown["negative_factors"][0]["evidence"], "EDUCATION_RULES · job:education")
        (unknown,) = breakdown["unknown_factors"]
        self.assertEqual(unknown["dimension"], "ai_intensity")
        self.assertEqual(unknown["formatted_line"], "UNKNOWN Ai Intensity")
        self.assertEqual(breakdown["reconciliation"], None)

    def test_saved_snapshot_projection_discloses_mismatch_without_a_factor(self):
        components = {"scoring_contributions": [
            _contribution("skills", 100, 96, 96.0),
        ]}

        breakdown = build_saved_match_breakdown(91.0, components)

        self.assertEqual(breakdown["total_score"], 91.0)
        self.assertEqual(breakdown["signed_subtotal"], 96.0)
        self.assertEqual(breakdown["state"], "MISMATCH")
        self.assertEqual(breakdown["reconciliation"]["difference"], -5.0)
        self.assertEqual(len(breakdown["positive_factors"]), 1)
        self.assertEqual(breakdown["negative_factors"], [])
        self.assertIn("difference -5", breakdown["formatted_text"])

    def test_saved_snapshot_projection_is_unavailable_without_contributions(self):
        for components in ({}, {"scoring_contributions": []}, None):
            with self.subTest(components=components):
                breakdown = build_saved_match_breakdown(73.0, components)
                self.assertEqual(breakdown["total_score"], 73.0)
                self.assertEqual(breakdown["state"], "UNAVAILABLE")
                self.assertEqual(breakdown["positive_factors"], [])
                self.assertEqual(breakdown["negative_factors"], [])
                self.assertIn("Score: 73", breakdown["formatted_text"])

    def test_versioned_preferred_denial_receipt_reproduces_actual_partial_floor_deduction(self):
        components = {
            "method": "weighted_skill_evidence_coverage",
            "scoring_method_version": "preferred-denial-points-v1",
            "scoring_method_scope": "ordinary",
            "skill_evidence_coverage": {
                "covered_weight": 5.0, "possible_weight": 100.0, "percentage": 5.0,
            },
            "score_before_preferred_denial": 5.0,
            "preferred_skill_deduction_points": 5.0,
            "requirements": [
                {"skill": "AWS", "strength": "PREFERRED"},
                {"skill": "Kubernetes", "strength": "PREFERRED"},
                {"skill": "Terraform", "strength": "PREFERRED"},
            ],
            "preferred_skill_deductions": [
                {"canonical_id": "AWS", "skill": "AWS",
                 "evidence_reason": "EXPLICIT_APPROVED_DENIAL", "requested_points": 3.0,
                 "applied_points": 3.0},
                {"canonical_id": "KUBERNETES", "skill": "Kubernetes",
                 "evidence_reason": "EXPLICIT_APPROVED_DENIAL", "requested_points": 3.0,
                 "applied_points": 2.0},
                {"canonical_id": "TERRAFORM", "skill": "Terraform",
                 "evidence_reason": "EXPLICIT_APPROVED_DENIAL", "requested_points": 3.0,
                 "applied_points": 0.0},
            ],
        }

        breakdown = build_saved_match_breakdown(0.0, components)

        self.assertEqual(breakdown["state"], "READY")
        self.assertEqual(breakdown["total_score"], 0.0)
        self.assertEqual(breakdown["positive_points_sum"], 5.0)
        self.assertEqual(breakdown["negative_points_deduction"], 5.0)
        self.assertEqual(breakdown["signed_subtotal"], 0.0)
        self.assertEqual(
            [row["points"] for row in breakdown["negative_factors"]], [-3.0, -2.0],
        )
        self.assertIn("-2 Kubernetes preferred skill denial", breakdown["formatted_text"])

    def test_selected_search_keeps_named_contributions_and_appends_preferred_denial(self):
        components = {
            "method": "weighted_skill_evidence_coverage",
            "scoring_method_version": "preferred-denial-points-v1",
            "scoring_method_scope": "selected_search",
            "scoring_profile": {
                "id": "systems-profile", "version": "systems-v1",
                "role_family": "Systems",
            },
            "skill_evidence_coverage": {
                "covered_weight": 1.0, "possible_weight": 1.5,
                "percentage": 66.67,
            },
            "score_before_preferred_denial": 90.0,
            "preferred_skill_deduction_points": 0.0,
            "preferred_skill_deductions": [],
            "requirements": [{"skill": "Kubernetes", "strength": "PREFERRED"}],
            "scoring_contributions": [
                _contribution("skills", 50.0, 100.0, 50.0,
                              source="LEGACY_MATCH_BASELINE"),
                _contribution("ai_intensity", 50.0, 80.0, 40.0,
                              source="EMPLOYER_POSTING_METADATA"),
            ],
        }

        historical = build_saved_match_breakdown(90.0, components)

        self.assertEqual(historical["state"], "READY")
        self.assertEqual(
            [row["formatted_line"] for row in historical["positive_factors"]],
            ["+50 Skills", "+40 Ai Intensity"],
        )
        self.assertEqual(historical["negative_factors"], [])
        self.assertEqual(historical["formatted_text"],
                         "+50 Skills\n+40 Ai Intensity\n\nScore: 90")

        denied_components = {
            **components,
            "preferred_skill_deduction_points": 3.0,
            "preferred_skill_deductions": [{
                "canonical_id": "KUBERNETES", "skill": "Kubernetes",
                "evidence_reason": "EXPLICIT_APPROVED_DENIAL",
                "requested_points": 3.0, "applied_points": 3.0,
            }],
        }
        denied = build_saved_match_breakdown(87.0, denied_components)

        self.assertEqual(denied["state"], "READY")
        self.assertEqual(
            [row["formatted_line"] for row in denied["positive_factors"]],
            ["+50 Skills", "+40 Ai Intensity"],
        )
        self.assertEqual(denied["negative_factors"][0]["formatted_line"],
                         "-3 Kubernetes preferred skill denial")
        self.assertEqual(denied["positive_points_sum"], 90.0)
        self.assertEqual(denied["negative_points_deduction"], 3.0)
        self.assertEqual(denied["signed_subtotal"], 87.0)
        self.assertEqual(denied["formatted_text"],
                         "+50 Skills\n+40 Ai Intensity\n\n"
                         "-3 Kubernetes preferred skill denial\n\nScore: 87")

    def test_versioned_preferred_denial_receipt_rejects_unknown_or_contradictory_method(self):
        common = {
            "method": "weighted_skill_evidence_coverage",
            "scoring_method_scope": "ordinary",
            "score_before_preferred_denial": 10.0,
            "preferred_skill_deduction_points": 0.0,
            "preferred_skill_deductions": [],
            "requirements": [],
            "skill_evidence_coverage": {
                "covered_weight": 10.0, "possible_weight": 100.0, "percentage": 10.0,
            },
        }
        unknown = build_saved_match_breakdown(10.0, {
            **common, "scoring_method_version": "future-unknown",
        })
        contradictory = build_saved_match_breakdown(10.0, {
            **common, "scoring_method_version": "preferred-denial-points-v1",
            "scoring_contributions": [],
        })
        unhashable_scope = build_saved_match_breakdown(10.0, {
            **common, "scoring_method_version": "preferred-denial-points-v1",
            "scoring_method_scope": [],
        })
        unhashable_method = build_saved_match_breakdown(10.0, {
            **common, "scoring_method_version": "preferred-denial-points-v1",
            "method": [],
        })
        oversized_total = build_saved_match_breakdown(10.0, {
            **common, "scoring_method_version": "preferred-denial-points-v1",
            "preferred_skill_deduction_points": 10 ** 1000,
        })
        self.assertEqual(unknown["state"], "UNAVAILABLE")
        self.assertEqual(contradictory["state"], "UNAVAILABLE")
        self.assertEqual(unhashable_scope["state"], "UNAVAILABLE")
        self.assertEqual(unhashable_method["state"], "UNAVAILABLE")
        self.assertEqual(oversized_total["state"], "UNAVAILABLE")

    def test_saved_snapshot_projection_rejects_invalid_contribution_as_unavailable(self):
        components = {"scoring_contributions": [
            {**_contribution("skills", 100, 96, 96.0), "weight": 101},
        ]}
        breakdown = build_saved_match_breakdown(96.0, components)
        self.assertEqual(breakdown["state"], "UNAVAILABLE")
        self.assertEqual(breakdown["total_score"], 96.0)
        self.assertIn("invalid", breakdown["reconciliation"]["reason"])

    def test_saved_snapshot_projection_never_recomputes_the_saved_score(self):
        components = {"scoring_contributions": [
            _contribution("skills", 100, 40, 40.0),
            _contribution("title_similarity", 50, 20, 10.0),
        ]}
        # The current rubric would not produce 84.5 from these rows; the saved
        # score must still win and the mismatch must be explicit.
        breakdown = build_saved_match_breakdown(84.5, components)
        self.assertEqual(breakdown["total_score"], 84.5)
        self.assertEqual(breakdown["signed_subtotal"], 50.0)
        self.assertEqual(breakdown["state"], "MISMATCH")

    def test_generate_job_match_explanation_from_profile_and_job(self):
        job = {
            "title": "Cloud Infrastructure Engineer",
            "remote_type": "REMOTE_US",
            "skills": ["Kubernetes", "Terraform", "AWS"],
            "attributes": {
                "required_skills": ["Kubernetes", "Terraform"],
                "preferred_skills": ["AWS"],
                "experience_level": "SENIOR",
                "education_requirement": "BACHELORS_REQUIRED",
                "salary_min": 130000,
                "salary_max": 160000,
                "employment_type": "FULL_TIME",
                "industry": "Cloud Infrastructure",
            },
            "description": "Leading cloud infrastructure and automation.",
        }
        profile = {
            "preferences": {
                "desired_titles": ["Cloud Infrastructure Engineer", "DevOps Engineer"],
                "remote": "REMOTE",
                "employment_types": ["FULL_TIME"],
                "salary_min": 120000,
            },
            "facts": [
                {"kind": "title", "text": "Cloud Infrastructure Engineer", "user_approved": True, "verified": True},
                {"kind": "skill", "text": "Kubernetes", "user_approved": True, "verified": True},
                {"kind": "skill", "text": "Terraform", "user_approved": True, "verified": True},
                {"kind": "skill", "text": "AWS", "user_approved": True, "verified": True},
                {"kind": "experience", "text": "5 years managing cloud infrastructure", "user_approved": True, "verified": True},
                {"kind": "education", "text": "Bachelor of Science in Computer Science", "user_approved": True, "verified": True},
            ],
        }

        breakdown = generate_job_match_explanation(job, profile)

        self.assertGreaterEqual(breakdown["total_score"], 80)
        self.assertIn(breakdown["category"], ("EXCELLENT", "EXCEPTIONAL"))
        self.assertTrue(len(breakdown["positive_factors"]) > 0)
        self.assertTrue(any("Cloud" in f["description"] for f in breakdown["positive_factors"]))
        self.assertTrue(len(breakdown["unknown_factors"]) > 0)

    def test_generated_unknown_dimension_stays_visible_without_points(self):
        breakdown = generate_job_match_explanation(
            {"skills": [], "attributes": {}},
            {"facts": []},
        )
        unknown_dimensions = {row["dimension"] for row in breakdown["unknown_factors"]}
        self.assertIn("required_skills", unknown_dimensions)
        for row in breakdown["unknown_factors"]:
            self.assertEqual(row["points"], 0)
            self.assertTrue(row["formatted_line"].startswith("UNKNOWN "))

    def test_saved_projection_rejects_out_of_contract_numbers_without_overflow(self):
        for name, weighted in (
            ("huge_integer", 10 ** 400),
            ("huge_finite", 1e308),
            ("huge_negative", -1e308),
            ("infinite", float("inf")),
            ("nan", float("nan")),
        ):
            with self.subTest(case=name):
                breakdown = build_saved_match_breakdown(91.0, {"scoring_contributions": [
                    _contribution("skills", 100, 96, weighted),
                ]})
                self.assertEqual(breakdown["state"], "UNAVAILABLE")
                self.assertEqual(breakdown["total_score"], 91.0)
                self.assertEqual(breakdown["positive_factors"], [])
                self.assertNotIn("inf", breakdown["formatted_text"].lower())
                self.assertNotIn("nan", breakdown["formatted_text"].lower())

    def test_saved_projection_rejects_out_of_contract_weight_and_raw_bounds(self):
        cases = (
            ("weight_high", {"weight": 101, "raw_score": 96, "weighted_contribution": 96}),
            ("weight_negative", {"weight": -1, "raw_score": 96, "weighted_contribution": 96}),
            ("weight_huge_int", {"weight": 10 ** 400, "raw_score": 96, "weighted_contribution": 96}),
            ("raw_high", {"weight": 100, "raw_score": 101, "weighted_contribution": 96}),
            ("raw_negative", {"weight": 100, "raw_score": -1, "weighted_contribution": 96}),
            ("weighted_high", {"weight": 100, "raw_score": 96, "weighted_contribution": 101}),
            ("weighted_low", {"weight": 100, "raw_score": 96, "weighted_contribution": -101}),
        )
        for name, overrides in cases:
            with self.subTest(case=name):
                row = {**_contribution("skills", 100, 96, 96), **overrides}
                breakdown = build_saved_match_breakdown(
                    91.0, {"scoring_contributions": [row]},
                )
                self.assertEqual(breakdown["state"], "UNAVAILABLE")
                self.assertEqual(breakdown["total_score"], 91.0)

    def test_saved_projection_accepts_supported_boundary_values(self):
        breakdown = build_saved_match_breakdown(0.0, {"scoring_contributions": [
            _contribution("positive", 100, 100, 100.0),
            _contribution("negative", 100, 0, -100.0),
        ]})
        self.assertEqual(breakdown["state"], "READY")
        self.assertEqual(breakdown["signed_subtotal"], 0.0)
        self.assertEqual(breakdown["total_score"], 0.0)
        self.assertEqual([row["points"] for row in breakdown["positive_factors"]], [100.0])
        self.assertEqual([row["points"] for row in breakdown["negative_factors"]], [-100.0])

    def test_assembled_nonfinite_arithmetic_is_unavailable_and_preserves_score(self):
        breakdown = build_explainable_match_breakdown(
            positive_factors=[
                MatchFactorItem(points=1e308, description="A"),
                MatchFactorItem(points=1e308, description="B"),
            ],
            explicit_score=91.0,
        )
        self.assertEqual(breakdown["state"], "UNAVAILABLE")
        self.assertEqual(breakdown["total_score"], 91.0)
        self.assertEqual(breakdown["positive_factors"], [])
        self.assertNotIn("inf", breakdown["formatted_text"].lower())


if __name__ == "__main__":
    unittest.main()
