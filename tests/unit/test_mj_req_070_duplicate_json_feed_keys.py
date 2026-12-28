import pytest

from services.company_discovery.endpoints import (
    documented_feed_admission,
    machine_readable_job_endpoints,
    parse_public_job_feed,
    verify_documented_feed,
)


def test_ambiguous_duplicate_job_destination_is_rejected():
    body = ('{"version":"https://jsonfeed.org/version/1.1","items":['
            '{"title":"Engineer","url":"https://example.com/first",'
            '"url":"https://example.com/second"}]}')
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(body, "PUBLIC_JSON")


def test_unambiguous_feed_remains_supported():
    body = ('{"version":"https://jsonfeed.org/version/1.1","items":['
            '{"title":"Engineer","url":"https://example.com/job"}]}')
    assert parse_public_job_feed(body, "PUBLIC_JSON")[0]["url"] == "https://example.com/job"


@pytest.mark.parametrize("body", [
    '{"version":"https://jsonfeed.org/version/1.1","items":[],"items":[]}',
    '{"version":"https://jsonfeed.org/version/1.1","items":['
    '{"title":"Engineer","url":"https://example.com/job",'
    '"_extra":{"id":1,"id":2}}]}',
])
def test_duplicate_keys_at_any_depth_are_rejected(body):
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(body, "PUBLIC_JSON")


def test_duplicate_keys_with_identical_values_are_still_rejected():
    body = ('{"version":"https://jsonfeed.org/version/1.1","items":['
            '{"title":"Engineer","url":"https://example.com/job",'
            '"url":"https://example.com/job"}]}')
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(body, "PUBLIC_JSON")


def test_duplicate_key_feed_cannot_be_admitted_as_documented_public_feed():
    origin = "https://employer.example"
    documentation_url = "https://developers.greenhouse.io/job-board.html"
    feed = machine_readable_job_endpoints(
        origin + "/careers",
        '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        f'<link rel="documentation" href="{documentation_url}">',
        include_provenance=True,
    )[0]
    body = ('{"version":"https://jsonfeed.org/version/1.1","items":['
            '{"title":"Engineer","url":"https://employer.example/jobs/first",'
            '"url":"https://employer.example/jobs/second"}]}')
    kwargs = {
        "body": body,
        "response_media_type": "application/feed+json",
        "final_url": feed["url"],
        "external_documentation_body": (
            f'<a href="{feed["url"]}">Employer public feed</a>'),
        "external_documentation_url": documentation_url,
    }
    result = verify_documented_feed(feed, **kwargs)
    assert result["verified"] is False
    assert result["reasons"] == ["FEED_FORMAT_MISMATCH"]
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["precedence_order"] == 4
    admission = documented_feed_admission(feed, **kwargs)
    assert admission["documented"] is False
    assert admission["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert admission["precedence_order"] == 4
