from unittest.mock import patch

from tools import application_live_readonly_probe as probe


def test_probe_rejects_non_public_or_ambiguous_url_without_network_access():
    for url in (
        "http://boards.greenhouse.io/acme/jobs/123",
        "https://user:pass@boards.greenhouse.io/acme/jobs/123",
        "https://boards.greenhouse.io/acme/jobs/123?token=secret",
        "https://boards.greenhouse.io/acme/jobs/123#application",
    ):
        with patch.object(probe, "_read_robots") as robots:
            result = probe.probe_url(url)
        assert result["detection"] == "REJECTED_URL"
        assert result["analysis"]["reason"] == "PUBLIC_CLEAN_HTTPS_URL_REQUIRED"
        robots.assert_not_called()


def test_probe_detects_provider_without_returning_form_or_applicant_data():
    detected = probe._detect("https://boards.greenhouse.io/acme/jobs/123")
    assert detected is not None
    provider, _adapter, normalized = detected
    assert provider == "greenhouse"
    assert normalized["url"] == "https://boards.greenhouse.io/acme/jobs/123"
    assert probe.NOT_PROVEN_BY_READ_ONLY[0] == "required_fields_are_complete_for_this_applicant"
    assert probe.NOT_PROVEN_BY_READ_ONLY[-1] == "submission_was_accepted_or_completed"


def test_probe_fails_closed_when_robots_is_unavailable():
    with patch.object(probe, "_read_robots", side_effect=ValueError("ROBOTS_UNAVAILABLE")):
        result = probe.probe_url("https://boards.greenhouse.io/acme/jobs/123")
    assert result["detection"] == "PASS"
    assert result["analysis"]["reason"] == "ROBOTS_UNAVAILABLE"
    assert result["validation"]["status"] == "NOT_RUN"


def test_result_marks_detected_provider_mismatch_as_not_run():
    fake_result = {
        "requested_url": "https://boards.greenhouse.io/acme/jobs/123",
        "detected_provider": "greenhouse",
        "detection": "PASS",
        "analysis": {"status": "PASS", "reason": None, "field_count": 1},
        "validation": {"status": "PASS", "reason": None},
        "submission": "NOT_ATTEMPTED",
        "criteria_not_proven_by_read_only_probe": list(probe.NOT_PROVEN_BY_READ_ONLY),
        "requires_submission_to_prove": ["submission_was_accepted_or_completed"],
    }
    with patch.object(probe, "probe_url", return_value=fake_result):
        result = probe.run_probe({"lever": "https://boards.greenhouse.io/acme/jobs/123"})
    row = result["results"][0]
    assert row["detection"] == "PROVIDER_MISMATCH"
    assert row["analysis"]["status"] == "NOT_RUN"
    assert row["validation"]["status"] == "NOT_RUN"


def test_browser_request_policy_allows_only_same_host_get_or_head():
    assert probe._public_read_request_allowed(
        "GET", "https://boards.greenhouse.io/assets/form.css", "boards.greenhouse.io")
    assert probe._public_read_request_allowed(
        "HEAD", "https://boards.greenhouse.io/acme/jobs/123", "boards.greenhouse.io")
    assert not probe._public_read_request_allowed(
        "POST", "https://boards.greenhouse.io/acme/jobs/123", "boards.greenhouse.io")
    assert not probe._public_read_request_allowed(
        "GET", "https://cdn.example.org/form.css", "boards.greenhouse.io")
    assert not probe._public_read_request_allowed(
        "GET", "http://boards.greenhouse.io/acme/jobs/123", "boards.greenhouse.io")
