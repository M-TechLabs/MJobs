import pytest

from services.company_discovery.endpoints import parse_public_job_feed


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
