from services.career_profile.resume_impact_analysis import analyze_resume_impact


def fact(fact_id, text, source, *, kind="accomplishment", verified=True,
         user_approved=True, confidence=95):
    return {
        "fact_id": fact_id,
        "id": fact_id,
        "kind": kind,
        "text": text,
        "source": source,
        "verified": verified,
        "user_approved": user_approved,
        "confidence": confidence,
    }


def profile(*facts):
    return {"id": "profile-fixture", "version": "profile-v1", "facts": list(facts)}


def job(job_id="job-fixture"):
    return {"id": job_id, "title": "Systems Engineer", "skills": ["Linux"],
            "description": "Synthetic job description."}


def test_links_source_supported_metrics_and_keeps_original_text():
    source = "Quarterly service report: 4% reopen rate across 40 sites."
    text = "Reduced the reopen rate to 4% across 40 sites."
    result = analyze_resume_impact(profile(fact("fact-1", text, source)), job())

    finding = result["findings"][0]
    assert result["read_only"] is True
    assert finding["source_fact_text"] == text
    assert finding["evidence_source_fact_id"] == "fact-1"
    assert [(item["value"], item["evidence_status"]) for item in finding["metrics"]] == [
        ("4%", "SOURCE_MATCH"), ("40 sites", "SOURCE_MATCH"),
    ]
    assert all(item["prompt"] is None for item in finding["metrics"])
    assert all(item["evidence_fact_id"] == "fact-1" for item in finding["metrics"])
    assert finding["assessments"]["impact"] == "EVIDENCE_LINKED"


def test_unsupported_metric_requests_existing_evidence_without_generating_a_number():
    text = "Cut incident backlog by 35%."
    result = analyze_resume_impact(profile(fact("fact-2", text, "Operations notebook, 2022.")), job())

    finding = result["findings"][0]
    assert finding["metrics"] == [{
        "value": "35%",
        "evidence_status": "NEEDS_EVIDENCE",
        "evidence_fact_id": None,
        "prompt": "Confirm this number against its source or attach supporting evidence. No number was inferred.",
    }]
    assert finding["assessments"]["impact"] == "NEEDS_EVIDENCE"
    assert "35%" not in " ".join(finding["prompts"])
    assert finding["source_fact_text"] == text


def test_flags_general_wording_and_long_bullets_without_rewriting_them():
    text = "Helped with server administration across several teams while coordinating routine requests and maintaining systems during a period of ongoing service changes and support needs across multiple departments, including application support, account reviews, network updates, hardware replacement and incident follow-up."
    finding = analyze_resume_impact(profile(fact("fact-3", text, "Role notes.")), job())["findings"][0]

    assert finding["assessments"]["specificity"] == "REVIEW_GENERAL_WORDING"
    assert finding["assessments"]["impact"] == "NO_OUTCOME_MEASURE_FOUND"
    assert finding["assessments"]["readability"] == "REVIEW_LONG_BULLET"
    assert any("personally performed" in prompt for prompt in finding["prompts"])
    assert any("only an outcome" in prompt for prompt in finding["prompts"])
    assert finding["source_fact_text"] == text


def test_ignores_unapproved_facts_and_does_not_treat_years_as_impact_metrics():
    result = analyze_resume_impact(profile(
        fact("pending", "Reduced errors by 80%.", "Pending manager review.", user_approved=False),
        fact("dated", "Managed projects from 2020-2022.", "Work history."),
    ), job())

    assert result["skipped_unapproved_fact_count"] == 1
    assert [item["source_fact_id"] for item in result["findings"]] == ["dated"]
    assert result["findings"][0]["metrics"] == []


def test_finding_identity_is_bound_to_profile_job_and_source_revision():
    item = fact("fact-4", "Improved response time by 18%.", "Service log: 18%.")
    first = analyze_resume_impact(profile(item), job())
    same = analyze_resume_impact(profile(item), job())
    other_job = analyze_resume_impact(profile(item), job("job-other"))
    changed = analyze_resume_impact(profile(fact("fact-4", "Improved response time by 22%.", "Service log: 22%.")), job())

    assert first["findings"][0]["finding_id"] == same["findings"][0]["finding_id"]
    assert first["findings"][0]["finding_id"] != other_job["findings"][0]["finding_id"]
    assert first["findings"][0]["finding_id"] != changed["findings"][0]["finding_id"]


def test_metric_evidence_match_does_not_accept_a_larger_number_substring():
    finding = analyze_resume_impact(profile(fact(
        "fact-5", "Reduced error rate by 4%.", "Incident report: error rate fell by 14%."
    )), job())["findings"][0]

    assert finding["metrics"] == [{
        "value": "4%",
        "evidence_status": "NEEDS_EVIDENCE",
        "evidence_fact_id": None,
        "prompt": "Confirm this number against its source or attach supporting evidence. No number was inferred.",
    }]
