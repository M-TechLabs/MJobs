"""Production-path regression coverage for MJ-REQ-115 / issue 116."""
from services.matching.components import evaluate_match_components
from services.matching.engine import score_job_match
from services.matching.explainable_breakdown import generate_job_match_explanation
from services.matching.requirement_strength import (
    classify_strength_from_clause,
    extract_qualification_items,
)


def test_negated_required_clause_does_not_override_preference():
    assert classify_strength_from_clause("Python is not required, but preferred") == "PREFERRED"
    assert classify_strength_from_clause("Python is no longer mandatory") == "UNKNOWN"
    assert classify_strength_from_clause("Python is not required; nice to have") == "NICE_TO_HAVE"


def test_repeated_skill_mentions_reconcile_conservatively():
    def strength(text, skills=("Python",)):
        job = {"skills": list(skills), "description": text, "attributes": {}}
        return {item["name"]: item["strength"] for item in extract_qualification_items(job, {})}

    assert strength("Python is not required. Python is preferred.")["Python"] == "PREFERRED"
    assert strength("Python is preferred! Python is not required?")["Python"] == "PREFERRED"
    assert strength("Python is required for some teams. Python is not required for this role.")["Python"] == "UNKNOWN"
    assert strength("Python is preferred; Python is required.")["Python"] == "UNKNOWN"
    assert strength("Python is required. Kubernetes is preferred.", ("Python", "Kubernetes")) == {
        "Python": "REQUIRED", "Kubernetes": "PREFERRED"
    }
    assert strength("Python is essential.")["Python"] == "REQUIRED"


def test_required_preferred_unknown_and_mixed_skills_reach_scoring_and_explanation():
    job = {
        "id": "qualification-priority",
        "title": "Engineer",
        "skills": ["Python", "Kubernetes", "Terraform", "Rust"],
        "description": "Python is required. Kubernetes preferred. Terraform is not required, but preferred. Rust.",
        "attributes": {"required_skills": ["Python"], "preferred_skills": ["Kubernetes", "Terraform"]},
    }
    profile = {"facts": [
        {"kind": "skill", "text": "Python", "user_approved": True, "verified": True},
    ], "preferences": {"negative_keywords": ["on-call 24/7"]}}

    extracted = {item["name"]: item for item in extract_qualification_items(job, profile)}
    assert extracted["Python"]["strength"] == "REQUIRED"
    assert extracted["Python"]["candidate_status"] == "COVERED"
    assert extracted["Kubernetes"]["strength"] == "PREFERRED"
    assert extracted["Kubernetes"]["candidate_status"] == "MISSING"
    assert extracted["Terraform"]["strength"] == "PREFERRED"
    assert extracted["Rust"]["strength"] == "UNKNOWN"

    scored = score_job_match(job, profile)
    dims = {row["dimension"]: row for row in scored["breakdown"]["dimensions"]}
    required, preferred = dims["required_skills"], dims["preferred_skills"]
    assert required["raw_score"] == 100.0
    assert preferred["raw_score"] == 0.0
    assert preferred["weight"] < required["weight"]
    assert preferred["provenance"]["matched_skills"] == []
    assert preferred["provenance"]["missing_skills"] == ["Kubernetes", "Terraform"]
    assert dims["negative_requirements"]["status"] == "KNOWN"
    assert not scored["negative_signals_triggered"]

    explanation = generate_job_match_explanation(job, profile)
    assert any(factor["factor_type"] == "preferred_skill_missing" and "Kubernetes preferred" in factor["description"]
               for factor in explanation["negative_factors"])


def test_unclassified_skills_remain_unknown_in_production_score():
    result = evaluate_match_components(
        {"description": "Rust powers our internal tools."},
        {"facts": []},
    )
    required = next(row for row in result["dimensions"] if row["dimension"] == "required_skills")
    assert required["status"] == "UNKNOWN"
    assert required["raw_score"] is None
