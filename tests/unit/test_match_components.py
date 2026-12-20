"""Unit tests for services/matching/components.py (MJ-REQ-113)."""
import pytest

from services.matching.components import (
    evaluate_match_components,
    MATCH_DIMENSIONS,
    DEFAULT_DIMENSION_WEIGHTS,
)


PROFILE = {
    "id": "cand-1",
    "name": "Jordan Engineer",
    "preferences": {
        "desired_titles": ["DevOps Engineer", "Cloud Infrastructure Engineer"],
        "remote": "REMOTE",
        "employment_types": ["FULL_TIME"],
        "salary_min": 120000,
        "industries": ["Cloud Infrastructure", "FinTech"],
        "negative_keywords": ["legacy cobol", "on-call 24/7"],
    },
    "facts": [
        {"kind": "title", "text": "Senior DevOps Engineer", "user_approved": True, "verified": True},
        {"kind": "skill", "text": "Kubernetes", "user_approved": True, "verified": True},
        {"kind": "skill", "text": "Terraform", "user_approved": True, "verified": True},
        {"kind": "skill", "text": "AWS", "user_approved": True, "verified": True},
        {"kind": "experience", "text": "5 years managing production Kubernetes on AWS", "user_approved": True, "verified": True},
        {"kind": "education", "text": "Bachelor of Science in Computer Science", "user_approved": True, "verified": True},
        {"kind": "certification", "text": "AWS Certified Solutions Architect", "user_approved": True, "verified": True},
    ],
}


def test_match_components_all_dimensions_evaluated():
    job = {
        "id": "job-devops-1",
        "title": "Cloud Infrastructure Engineer",
        "company_id": "comp-cloud",
        "remote_type": "REMOTE_US",
        "skills": ["Kubernetes", "Terraform", "AWS"],
        "attributes": {
            "required_skills": ["Kubernetes", "Terraform"],
            "preferred_skills": ["AWS"],
            "experience_level": "SENIOR",
            "education_requirement": "BACHELORS_REQUIRED",
            "certifications": [{"name": "AWS Certified Solutions Architect"}],
            "salary_min": 130000,
            "salary_max": 160000,
            "employment_type": "FULL_TIME",
            "industry": "Cloud Infrastructure",
        },
        "description": "We are seeking a senior cloud infrastructure engineer to lead cloud automation.",
    }
    company_prefs = {"comp-cloud": "PREFERRED"}

    result = evaluate_match_components(job, PROFILE, company_preferences=company_prefs)

    assert result["score"] is not None
    assert result["score"] >= 85.0  # Should be an excellent match
    assert len(result["dimensions"]) == 12

    dims_by_name = {d["dimension"]: d for d in result["dimensions"]}

    # Title similarity
    assert dims_by_name["title_similarity"]["status"] == "KNOWN"
    assert dims_by_name["title_similarity"]["raw_score"] == 100.0

    # Required skills
    assert dims_by_name["required_skills"]["status"] == "KNOWN"
    assert dims_by_name["required_skills"]["raw_score"] == 100.0

    # Preferred skills
    assert dims_by_name["preferred_skills"]["status"] == "KNOWN"
    assert dims_by_name["preferred_skills"]["raw_score"] == 100.0

    # Experience
    assert dims_by_name["experience"]["status"] == "KNOWN"

    # Education
    assert dims_by_name["education"]["status"] == "KNOWN"
    assert dims_by_name["education"]["raw_score"] == 100.0

    # Certifications
    assert dims_by_name["certifications"]["status"] == "KNOWN"
    assert dims_by_name["certifications"]["raw_score"] == 100.0

    # Remote location
    assert dims_by_name["remote_location"]["status"] == "KNOWN"
    assert dims_by_name["remote_location"]["raw_score"] == 100.0

    # Salary
    assert dims_by_name["salary"]["status"] == "KNOWN"
    assert dims_by_name["salary"]["raw_score"] == 100.0

    # Employment type
    assert dims_by_name["employment_type"]["status"] == "KNOWN"
    assert dims_by_name["employment_type"]["raw_score"] == 100.0

    # Industry
    assert dims_by_name["industry"]["status"] == "KNOWN"
    assert dims_by_name["industry"]["raw_score"] == 100.0

    # Company preference
    assert dims_by_name["company_preference"]["status"] == "KNOWN"
    assert dims_by_name["company_preference"]["raw_score"] == 100.0

    # Negative requirements (clean)
    assert dims_by_name["negative_requirements"]["status"] == "KNOWN"
    assert dims_by_name["negative_requirements"]["raw_score"] == 100.0
    assert result["negative_signals_triggered"] == []


def test_negative_requirements_trigger_severely_penalizes_score():
    job_with_disallowed = {
        "id": "job-cobol",
        "title": "Cloud Engineer with Legacy Cobol",
        "description": "Must be willing to perform on-call 24/7 and maintain legacy cobol systems.",
        "skills": ["Kubernetes"],
    }
    result = evaluate_match_components(job_with_disallowed, PROFILE)

    assert "legacy cobol" in [t.casefold() for t in result["negative_signals_triggered"]]
    assert "on-call 24/7" in [t.casefold() for t in result["negative_signals_triggered"]]
    assert result["score"] == 0.0


def test_unknown_dimensions_do_not_penalize_score():
    """Missing signals drop from active weight denominator so they do not artificially penalize."""
    sparse_job = {
        "id": "job-sparse",
        "title": "DevOps Engineer",
        "skills": ["Kubernetes"],
        # No salary, no education, no industry, no certs
    }
    result = evaluate_match_components(sparse_job, PROFILE)

    assert result["score"] is not None
    # Score should still reflect matched title and required skills (around 100%)
    assert result["score"] >= 80.0

    dims_by_name = {d["dimension"]: d for d in result["dimensions"]}
    assert dims_by_name["salary"]["status"] == "UNKNOWN"
    assert dims_by_name["education"]["status"] == "UNKNOWN"
    assert dims_by_name["certifications"]["status"] == "UNKNOWN"


def test_custom_weights_configuration():
    job = {
        "id": "job-weights",
        "title": "Cloud Architect",
        "skills": ["Kubernetes"],
        "attributes": {"salary_min": 150000, "salary_max": 180000},
    }
    # Configure custom weights: heavily weight salary
    custom_weights = {
        "salary": 80.0,
        "title_similarity": 20.0,
    }
    result = evaluate_match_components(job, PROFILE, weights=custom_weights)

    dims_by_name = {d["dimension"]: d for d in result["dimensions"]}
    assert dims_by_name["salary"]["weight"] == 80.0
    assert dims_by_name["title_similarity"]["weight"] == 20.0
    assert result["score"] is not None


def test_weights_ignore_boolean_and_nonfinite_values():
    job = {"title": "DevOps Engineer", "skills": ["Kubernetes"]}
    result = evaluate_match_components(
        job,
        PROFILE,
        weights={"title_similarity": True, "required_skills": float("nan"), "salary": float("inf")},
    )
    dims = {d["dimension"]: d for d in result["dimensions"]}
    assert dims["title_similarity"]["weight"] == DEFAULT_DIMENSION_WEIGHTS["title_similarity"]
    assert dims["required_skills"]["weight"] == DEFAULT_DIMENSION_WEIGHTS["required_skills"]
    assert dims["salary"]["weight"] == DEFAULT_DIMENSION_WEIGHTS["salary"]


def test_title_similarity_combines_preference_keys_and_excludes_unverified_facts():
    profile = {
        "preferences": {
            "desired_roles": ["Platform Engineer"],
            "desired_titles": ["Systems Administrator"],
        },
        "facts": [
            {"kind": "title", "text": "Principal Wizard", "user_approved": True, "verified": False},
        ],
    }
    res_pref = evaluate_match_components({"title": "Windows Systems Administrator"}, profile)
    res_unverified = evaluate_match_components({"title": "Principal Wizard"}, profile)
    t_pref = next(d for d in res_pref["dimensions"] if d["dimension"] == "title_similarity")
    t_unv = next(d for d in res_unverified["dimensions"] if d["dimension"] == "title_similarity")

    assert t_pref["provenance"]["target_title"] == "Systems Administrator"
    assert t_pref["provenance"]["title_family"] == "SYSTEMS_ADMINISTRATION"
    assert t_unv["raw_score"] == 0.0


def test_skills_avoid_double_counting_and_withhold_denied_or_aspirational_facts():
    job = {
        "title": "Engineer",
        "skills": ["Python", "AWS", "k8s", "Kubernetes"],
        "attributes": {"preferred_skills": ["AWS"]},
    }
    profile = {
        "facts": [
            {"kind": "skill", "text": "Python", "user_approved": True, "verified": True},
            {"kind": "skill", "text": "No Kubernetes experience", "user_approved": True, "verified": True},
            {"kind": "skill", "text": "Interested in learning AWS", "user_approved": True, "verified": True},
        ],
    }
    result = evaluate_match_components(job, profile)
    dims = {d["dimension"]: d for d in result["dimensions"]}
    req = dims["required_skills"]
    pref = dims["preferred_skills"]

    # AWS is excluded from required fallback; k8s and Kubernetes deduplicate to one skill.
    assert req["provenance"]["total"] == 2
    assert req["provenance"]["matched_skills"] == ["Python"]
    assert req["raw_score"] == 50.0
    assert pref["provenance"]["matched_skills"] == []
    assert pref["raw_score"] == 0.0


def test_experience_years_comparison_and_unverified_level_disclosure():
    job_years = {
        "title": "Engineer",
        "description": "Minimum 10+ years of infrastructure engineering required.",
    }
    res_years = evaluate_match_components(job_years, PROFILE)
    exp_years = next(d for d in res_years["dimensions"] if d["dimension"] == "experience")
    assert exp_years["provenance"]["source"] == "EXPERIENCE_YEARS_COMPARISON"
    assert exp_years["provenance"]["candidate_years"] == 5.0
    assert exp_years["provenance"]["required_years"] == 10.0
    assert exp_years["raw_score"] == 50.0

    profile_no_years = {
        "facts": [{"kind": "experience", "text": "Maintained Linux servers", "user_approved": True, "verified": True}],
    }
    res_level = evaluate_match_components({"attributes": {"experience_level": "SENIOR"}}, profile_no_years)
    exp_level = next(d for d in res_level["dimensions"] if d["dimension"] == "experience")
    assert exp_level["provenance"]["level_verified"] is False
    assert "not independently verified" in exp_level["explanation"]


def test_education_hierarchy_and_equivalent_experience_require_evidence():
    bachelor_profile = {
        "facts": [{"kind": "education", "text": "B.S. in Computer Science", "user_approved": True, "verified": True}],
    }
    masters_job = {"attributes": {"education_requirement": "MASTERS_REQUIRED"}}
    edu_masters = next(
        d for d in evaluate_match_components(masters_job, bachelor_profile)["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu_masters["raw_score"] == 50.0
    assert edu_masters["provenance"]["candidate_rank"] == 2
    assert edu_masters["provenance"]["required_rank"] == 3

    equiv_job = {"attributes": {"education_requirement": "BACHELORS_OR_EQUIVALENT"}}
    edu_no_exp = next(
        d for d in evaluate_match_components(equiv_job, {"facts": []})["dimensions"]
        if d["dimension"] == "education"
    )
    exp_only_profile = {
        "facts": [{"kind": "experience", "text": "8 years running Linux infrastructure", "user_approved": True, "verified": True}],
    }
    edu_with_exp = next(
        d for d in evaluate_match_components(equiv_job, exp_only_profile)["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu_no_exp["raw_score"] == 40.0
    assert edu_with_exp["raw_score"] == 80.0
    assert edu_with_exp["provenance"]["source"] == "EXPERIENCE_SUBSTITUTION"


def test_certifications_boundaries_strength_and_blank_entries():
    job = {
        "attributes": {
            "certifications": [
                {"name": "", "strength": "REQUIRED"},
                {"name": "CKA", "strength": "REQUIRED"},
                {"name": "AZ-104", "strength": "PREFERRED"},
            ]
        }
    }
    profile = {
        "facts": [
            {"kind": "certification", "text": "AWS", "user_approved": True, "verified": True},
            {"kind": "certification", "text": "CKA", "user_approved": True, "verified": True},
        ]
    }
    certs = next(d for d in evaluate_match_components(job, profile)["dimensions"] if d["dimension"] == "certifications")
    assert certs["provenance"]["total"] == 2
    assert certs["provenance"]["matched_certifications"] == ["CKA"]
    assert certs["provenance"]["missing_certifications"] == ["AZ-104"]
    # Required (1.0) matched out of required (1.0) + preferred (0.5) = 66.67%
    assert certs["raw_score"] == 66.67

    short_cert_job = {"attributes": {"certifications": ["AWS Certified Security Specialty"]}}
    short_cert = next(
        d for d in evaluate_match_components(short_cert_job, profile)["dimensions"]
        if d["dimension"] == "certifications"
    )
    assert short_cert["raw_score"] == 0.0


def test_remote_employment_industry_and_company_preference_normalization():
    job = {
        "company_id": "comp-untracked",
        "remote_type": "ON_SITE",
        "attributes": {"employment_type": "full-time", "industry": "Retail"},
    }
    profile = {
        "preferences": {
            "work_arrangements": ["ONSITE"],
            "employment_types": ["FULL_TIME"],
            "industries": ["AI"],
        }
    }
    result = evaluate_match_components(job, profile, company_preferences={"comp-other": "PREFERRED"})
    dims = {d["dimension"]: d for d in result["dimensions"]}

    assert dims["remote_location"]["raw_score"] == 100.0
    assert dims["employment_type"]["raw_score"] == 100.0
    # "AI" must not falsely match "Retail" as a substring.
    assert dims["industry"]["raw_score"] == 60.0
    # Unrecorded company must stay UNKNOWN instead of fabricating NEUTRAL.
    assert dims["company_preference"]["status"] == "UNKNOWN"


def test_salary_rejects_nonfinite_bool_inverted_currency_and_period_mismatches():
    cases = [
        ({"salary_min": float("nan"), "salary_max": 150000}, {"salary_min": 120000}),
        ({"salary_min": float("inf")}, {"salary_min": 120000}),
        ({"salary_min": True, "salary_max": 150000}, {"salary_min": 120000}),
        ({"salary_min": 180000, "salary_max": 120000}, {"salary_min": 120000}),
        ({"salary_min": 120000, "salary_currency": "GBP"}, {"salary_min": 120000, "salary_currency": "USD"}),
        ({"salary_min": 75, "salary_period": "HOUR"}, {"salary_min": 120000, "salary_period": "YEAR"}),
    ]
    for attrs, prefs in cases:
        res = evaluate_match_components({"attributes": attrs}, {"preferences": prefs})
        sal = next(d for d in res["dimensions"] if d["dimension"] == "salary")
        assert sal["status"] == "UNKNOWN", f"Expected UNKNOWN for {attrs} vs {prefs}, got {sal}"
        assert sal["raw_score"] is None


def test_negative_requirements_title_skills_boundaries_and_false_flags():
    profile = {
        "preferences": {
            "avoid_terms": ["java", "cobol", "polygraph", "   "],
        }
    }
    # No false positive on "JavaScript" or polygraph_required=False
    clean_job = {
        "title": "JavaScript Platform Engineer",
        "description": "Write modern JavaScript and TypeScript.",
        "skills": ["JavaScript", "Good communication"],
        "attributes": {"polygraph_required": False, "notes": None},
    }
    clean_res = evaluate_match_components(clean_job, profile)
    assert clean_res["negative_signals_triggered"] == []

    # True trigger from title and multi-word skill list entry
    flagged_job = {
        "title": "Legacy COBOL Maintainer",
        "skills": ["Enterprise Java"],
        "attributes": {"polygraph_required": True},
    }
    flagged_res = evaluate_match_components(flagged_job, profile)
    assert flagged_res["negative_signals_triggered"] == ["java", "cobol", "polygraph"]
    neg_dim = next(d for d in flagged_res["dimensions"] if d["dimension"] == "negative_requirements")
    assert neg_dim["provenance"]["gate_applied"] is True


def test_negative_requirements_normalized_dicts_and_string_booleans():
    profile = {
        "preferences": {
            "avoid_terms": ["polygraph", "clearance", "work authorization", "us citizenship", "on-call", "travel", "java,"],
        }
    }

    # Unset / false-like normalized dicts and string flags must NOT false-trigger.
    clean_job = {
        "title": "Backend Engineer",
        "description": "Build modern APIs.",
        "attributes": {
            "polygraph_required": "false",
            "travel_required": "0",
            "notes": "no",
            "clearance": {"level": "NONE_STATED", "raw": None, "clause": None},
            "work_authorization": {"flags": [], "statements": []},
            "negative_conditions": {"flags": [], "travel_percent": None, "evidence": []},
        },
    }
    assert evaluate_match_components(clean_job, profile)["negative_signals_triggered"] == []

    # String-encoded true flags and string clearance attribute must trigger.
    str_flag_job = {
        "title": "Platform Engineer",
        "description": "Standard infrastructure role.",
        "attributes": {
            "polygraph_required": "true",
            "security_clearance": "SECRET",
            "required_skills": ["Java"],
        },
    }
    str_res = evaluate_match_components(str_flag_job, profile)
    assert "polygraph" in str_res["negative_signals_triggered"]
    assert "clearance" in str_res["negative_signals_triggered"]
    assert "java," in str_res["negative_signals_triggered"]
    assert str_res["score"] == 0.0

    # Numeric "1" string-encoded boolean flag triggers.
    one_flag_res = evaluate_match_components(
        {"title": "Analyst", "attributes": {"polygraph_required": "1"}},
        profile,
    )
    assert "polygraph" in one_flag_res["negative_signals_triggered"]

    # Normalized dict attributes trigger even when description omits the key term.
    dict_job = {
        "title": "Systems Engineer",
        "description": "Must hold TS/SCI.",
        "attributes": {
            "clearance": {"level": "TS_SCI", "raw": "TS/SCI", "clause": "Must hold TS/SCI."},
            "work_authorization": {
                "flags": ["US_CITIZENSHIP_REQUIRED"],
                "statements": [
                    {
                        "flag": "US_CITIZENSHIP_REQUIRED",
                        "raw": "U.S. citizenship required",
                        "clause": "Must be a U.S. citizen.",
                    }
                ],
            },
            "negative_conditions": {
                "flags": ["ON_CALL"],
                "travel_percent": 0,
                "evidence": [{"condition": "ON_CALL", "raw": "on-call", "clause": "On-call rotation."}],
            },
        },
    }
    dict_res = evaluate_match_components(dict_job, profile)
    triggered = set(dict_res["negative_signals_triggered"])
    assert {"clearance", "work authorization", "us citizenship", "on-call"} <= triggered
    assert "travel" not in triggered
    dict_neg = next(d for d in dict_res["dimensions"] if d["dimension"] == "negative_requirements")
    assert dict_neg["raw_score"] == 0.0
    assert dict_neg["provenance"]["gate_applied"] is True
    # When at least one weighted dimension is known, the negative gate zeroes overall score.
    dict_weighted_res = evaluate_match_components(
        dict_job,
        {**profile, "preferences": {**profile["preferences"], "desired_titles": ["Systems Engineer"]}},
    )
    assert dict_weighted_res["score"] == 0.0


def test_experience_canonical_dict_empty_list_fallback_and_missing_tenure():
    # Canonical dict shape produced by experience_requirement_summary()
    dict_job = {
        "title": "Platform Engineer",
        "description": "",
        "attributes": {
            "experience_requirements": {
                "requirements": [{"minimum_years": 10.0, "requirement_strength": "REQUIRED"}],
                "minimum_years": 10.0,
                "maximum_years": None,
                "preferred_years": None,
                "equivalent_experience_accepted": False,
            }
        },
    }
    exp_dict = next(d for d in evaluate_match_components(dict_job, PROFILE)["dimensions"] if d["dimension"] == "experience")
    assert exp_dict["provenance"]["source"] == "EXPERIENCE_YEARS_COMPARISON"
    assert exp_dict["provenance"]["required_years"] == 10.0
    assert exp_dict["provenance"]["candidate_years"] == 5.0
    assert exp_dict["raw_score"] == 50.0

    # Empty list must NOT mask description parsing.
    empty_list_job = {
        "title": "Platform Engineer",
        "description": "Minimum 10+ years of infrastructure engineering required.",
        "attributes": {"experience_requirements": []},
    }
    exp_empty = next(d for d in evaluate_match_components(empty_list_job, PROFILE)["dimensions"] if d["dimension"] == "experience")
    assert exp_empty["provenance"]["required_years"] == 10.0
    assert exp_empty["raw_score"] == 50.0

    # Preferred-only list must fall back to description for required years.
    pref_list_job = {
        "title": "Platform Engineer",
        "description": "Minimum 10+ years required.",
        "attributes": {"experience_requirements": [{"minimum_years": 12, "requirement_strength": "PREFERRED"}]},
    }
    exp_pref = next(d for d in evaluate_match_components(pref_list_job, PROFILE)["dimensions"] if d["dimension"] == "experience")
    assert exp_pref["provenance"]["required_years"] == 10.0
    assert exp_pref["raw_score"] == 50.0

    # Lowercase requirement_strength is normalized.
    lower_list_job = {
        "title": "Platform Engineer",
        "attributes": {"experience_requirements": [{"minimum_years": 10, "requirement_strength": "required"}]},
    }
    exp_lower = next(d for d in evaluate_match_components(lower_list_job, PROFILE)["dimensions"] if d["dimension"] == "experience")
    assert exp_lower["provenance"]["required_years"] == 10.0
    assert exp_lower["raw_score"] == 50.0

    # Known required years + candidate facts without tenure discloses required_years.
    no_tenure_profile = {
        "facts": [
            {"kind": "experience", "text": "Maintained Linux servers", "user_approved": True, "verified": True},
            {"kind": "experience", "text": "Migrated app 3 years ago", "user_approved": True, "verified": True},
            {"kind": "project", "text": "Refactored 10 years of legacy COBOL", "user_approved": True, "verified": True},
        ]
    }
    exp_missing = next(
        d for d in evaluate_match_components(
            {"description": "Minimum 10+ years of experience required."},
            no_tenure_profile,
        )["dimensions"]
        if d["dimension"] == "experience"
    )
    assert exp_missing["provenance"]["required_years"] == 10.0
    assert exp_missing["provenance"]["candidate_years"] is None
    assert exp_missing["provenance"]["level_verified"] is False
    assert exp_missing["raw_score"] == 55.0
    assert "10 year" in exp_missing["explanation"]


def test_education_equivalent_experience_with_lower_degree():
    assoc_with_exp = {
        "facts": [
            {"kind": "education", "text": "Associate of Science in IT", "user_approved": True, "verified": True},
            {"kind": "experience", "text": "8 years running Linux infrastructure", "user_approved": True, "verified": True},
        ]
    }
    edu_bach_equiv = next(
        d for d in evaluate_match_components(
            {"attributes": {"education_requirement": "BACHELORS_OR_EQUIVALENT"}},
            assoc_with_exp,
        )["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu_bach_equiv["raw_score"] == 80.0
    assert edu_bach_equiv["provenance"]["source"] == "EXPERIENCE_SUBSTITUTION"
    assert edu_bach_equiv["provenance"]["candidate_rank"] == 1
    assert edu_bach_equiv["provenance"]["required_rank"] == 2

    bach_with_exp = {
        "facts": [
            {"kind": "education", "text": "BS in CS", "user_approved": True, "verified": True},
            {"kind": "experience", "text": "10 years leading platform teams", "user_approved": True, "verified": True},
        ]
    }
    edu_masters_equiv = next(
        d for d in evaluate_match_components(
            {"attributes": {"education_requirement": "MASTERS_OR_EQUIVALENT"}},
            bach_with_exp,
        )["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu_masters_equiv["raw_score"] == 80.0
    assert edu_masters_equiv["provenance"]["source"] == "EXPERIENCE_SUBSTITUTION"

    # Unverified experience (missing verified key) must NOT grant substitution credit.
    bach_with_unverified_exp = {
        "facts": [
            {"kind": "education", "text": "BS in CS", "user_approved": True, "verified": True},
            {"kind": "experience", "text": "10 years leading platform teams", "user_approved": True},
        ]
    }
    edu_no_sub = next(
        d for d in evaluate_match_components(
            {"attributes": {"education_requirement": "MASTERS_OR_EQUIVALENT"}},
            bach_with_unverified_exp,
        )["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu_no_sub["raw_score"] == 50.0


@pytest.mark.parametrize(
    ("degree_text", "edu_req", "expected_rank"),
    [
        ("MS in Computer Science", "MASTERS_REQUIRED", 3),
        ("M.Sc. in CS", "MASTERS_REQUIRED", 3),
        ("MA in Economics", "MASTERS_REQUIRED", 3),
        ("BS in CS", "BACHELORS_REQUIRED", 2),
        ("B.Sc. in CS", "BACHELORS_REQUIRED", 2),
        ("B.Eng", "BACHELORS_REQUIRED", 2),
        ("B.Tech", "BACHELORS_REQUIRED", 2),
        ("Doctor of Philosophy", "PHD_REQUIRED", 4),
    ],
)
def test_education_recognizes_common_degree_notations(degree_text, edu_req, expected_rank):
    profile = {
        "facts": [{"kind": "education", "text": degree_text, "user_approved": True, "verified": True}],
    }
    edu = next(
        d for d in evaluate_match_components({"attributes": {"education_requirement": edu_req}}, profile)["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu["raw_score"] == 100.0
    assert edu["provenance"]["candidate_rank"] == expected_rank


@pytest.mark.parametrize(
    "degree_text",
    [
        "Bachelor of Science (expected 2026)",
        "Master of Science in progress",
        "Pursuing B.S. in Computer Science",
        "PhD candidate for 2027",
    ],
)
def test_education_rejects_in_progress_and_expected_degrees(degree_text):
    profile = {
        "facts": [{"kind": "education", "text": degree_text, "user_approved": True, "verified": True}],
    }
    edu = next(
        d for d in evaluate_match_components({"attributes": {"education_requirement": "BACHELORS_REQUIRED"}}, profile)["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu["raw_score"] == 20.0


def test_education_state_abbreviation_and_required_mastery_do_not_false_match():
    state_profile = {
        "facts": [{"kind": "education", "text": "Massachusetts Institute of Technology, Cambridge, MA", "user_approved": True, "verified": True}],
    }
    edu_state = next(
        d for d in evaluate_match_components({"attributes": {"education_requirement": "MASTERS_REQUIRED"}}, state_profile)["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu_state["raw_score"] == 40.0

    mastery_edu = next(
        d for d in evaluate_match_components(
            {"attributes": {"education_requirement": "MASTERY_REQUIRED"}},
            {"facts": [{"kind": "education", "text": "Associate of Science", "user_approved": True, "verified": True}]},
        )["dimensions"]
        if d["dimension"] == "education"
    )
    # "MASTERY" must not be parsed as required_rank=3 (MASTER).
    assert mastery_edu["provenance"]["required_rank"] is None


@pytest.mark.parametrize(
    "degree_text",
    [
        "No college degree",
        "Did not complete degree",
        "Dropped out of bachelor's program",
        "Bachelor of Science, not conferred",
        "Withdrew from master's program",
    ],
)
def test_education_rejects_negated_and_non_conferred_degree_statements(degree_text):
    profile = {
        "facts": [{"kind": "education", "text": degree_text, "user_approved": True, "verified": True}],
    }
    edu = next(
        d for d in evaluate_match_components({"attributes": {"education_requirement": "BACHELORS_REQUIRED"}}, profile)["dimensions"]
        if d["dimension"] == "education"
    )
    assert edu["raw_score"] == 20.0


def test_education_completed_degree_with_expected_responsibility_and_punctuated_requirements():
    profile = {
        "facts": [{"kind": "education", "text": "BS in CS; expected to lead projects", "user_approved": True, "verified": True}],
    }
    for edu_req, expected_rank in (("B.S.", 2), ("BS/BA", 2), ("M.S.", 3), ("Ph.D.", 4)):
        edu = next(
            d for d in evaluate_match_components({"attributes": {"education_requirement": edu_req}}, profile)["dimensions"]
            if d["dimension"] == "education"
        )
        assert edu["provenance"]["required_rank"] == expected_rank
        if expected_rank == 2:
            assert edu["raw_score"] == 100.0
        else:
            assert edu["raw_score"] == 50.0


def test_experience_ignores_implausible_required_years_outlier():
    outlier_job = {
        "attributes": {"experience_requirements": [{"minimum_years": 500, "requirement_strength": "REQUIRED"}]},
    }
    exp = next(
        d for d in evaluate_match_components(outlier_job, PROFILE)["dimensions"]
        if d["dimension"] == "experience"
    )
    assert exp["provenance"]["source"] == "APPROVED_EXPERIENCE_FACTS"
    assert "required_years" not in exp["provenance"]


def test_verification_required_for_title_cert_and_explicit_education_values():
    # Missing verified key must NOT verify title or certification facts.
    missing_ver_profile = {
        "facts": [
            {"kind": "title", "text": "Staff Engineer", "user_approved": True},
            {"kind": "certification", "text": "CKA", "user_approved": True},
            {"kind": "education", "text": "Bachelor of Science in CS", "user_approved": True, "verified": None},
        ]
    }
    job = {
        "title": "Staff Engineer",
        "attributes": {
            "certifications": [{"name": "CKA", "strength": "REQUIRED"}],
            "education_requirement": "BACHELORS_REQUIRED",
        },
    }
    dims = {d["dimension"]: d for d in evaluate_match_components(job, missing_ver_profile)["dimensions"]}
    assert dims["title_similarity"]["status"] == "UNKNOWN"
    assert dims["certifications"]["raw_score"] == 0.0
    assert dims["education"]["raw_score"] == 40.0

    # Omitted verified key on education retains documented legacy exception with provenance disclosure.
    legacy_edu_profile = {
        "facts": [{"kind": "education", "text": "Bachelor of Science in CS", "user_approved": True}],
    }
    legacy_edu = next(
        d for d in evaluate_match_components(
            {"attributes": {"education_requirement": "BACHELORS_REQUIRED"}},
            legacy_edu_profile,
        )["dimensions"]
        if d["dimension"] == "education"
    )
    assert legacy_edu["raw_score"] == 100.0
    assert legacy_edu["provenance"]["verification_omitted"] is True


def test_salary_period_unknown_and_non_annual_comparisons():
    mismatch_cases = [
        ({"salary_min": 40, "salary_max": 50, "salary_period": "HOUR"}, {"salary_min": 120000}),
        ({"salary_min": 8000, "salary_max": 10000, "salary_period": "MONTH"}, {"salary_min": 120000}),
        ({"salary_min": 8000, "salary_max": 10000, "salary_period": "MONTH"}, {"salary_min": 120000, "salary_period": "YEAR"}),
        ({"salary_min": 40, "salary_max": 50}, {"salary_min": 120000, "salary_period": "YEAR"}),
        ({"salary_min": -50000, "salary_max": 150000}, {"salary_min": 120000}),
        ({"salary_min": "180000", "salary_max": "120000"}, {"salary_min": 120000}),
    ]
    for attrs, prefs in mismatch_cases:
        sal = next(
            d for d in evaluate_match_components({"attributes": attrs}, {"preferences": prefs})["dimensions"]
            if d["dimension"] == "salary"
        )
        assert sal["status"] == "UNKNOWN", f"Expected UNKNOWN for {attrs} vs {prefs}, got {sal}"

    hourly_ok = next(
        d for d in evaluate_match_components(
            {"attributes": {"salary_min": 60, "salary_max": 75, "salary_period": "HOURLY"}},
            {"preferences": {"salary_min": 55, "salary_period": "HOUR"}},
        )["dimensions"]
        if d["dimension"] == "salary"
    )
    assert hourly_ok["status"] == "KNOWN"
    assert hourly_ok["raw_score"] == 100.0

    monthly_ok = next(
        d for d in evaluate_match_components(
            {"attributes": {"salary_min": 8000, "salary_max": 10000, "salary_period": "MONTH"}},
            {"preferences": {"salary_min": 9000, "salary_period": "MONTHLY"}},
        )["dimensions"]
        if d["dimension"] == "salary"
    )
    assert monthly_ok["status"] == "KNOWN"
    assert monthly_ok["raw_score"] == 80.0

    # Both periods omitted, clearly incompatible hourly vs annual magnitude -> UNKNOWN.
    both_unknown_mismatch = next(
        d for d in evaluate_match_components(
            {"attributes": {"salary_min": 40, "salary_max": 50}},
            {"preferences": {"salary_min": 120000}},
        )["dimensions"]
        if d["dimension"] == "salary"
    )
    assert both_unknown_mismatch["status"] == "UNKNOWN"
    assert both_unknown_mismatch["provenance"]["reason"] == "PERIOD_MISMATCH"

    # Both periods omitted and same hourly magnitude -> comparable.
    both_unknown_hourly = next(
        d for d in evaluate_match_components(
            {"attributes": {"salary_min": 40, "salary_max": 50}},
            {"preferences": {"salary_min": 45}},
        )["dimensions"]
        if d["dimension"] == "salary"
    )
    assert both_unknown_hourly["status"] == "KNOWN"
    assert both_unknown_hourly["raw_score"] == 80.0
