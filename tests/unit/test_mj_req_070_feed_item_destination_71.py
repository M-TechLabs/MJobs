"""MJ-REQ-070 (#71): malformed feed-item destinations fail closed per row."""
from __future__ import annotations

import pytest

from services.discovery.feed_items import describe_feed_item


ENDPOINT = "https://employer.example/jobs.json"
RSS_ENDPOINT = "https://employer.example/jobs.rss"


@pytest.mark.parametrize(
    "destination",
    [
        "http://[::1",
        "https://[broken/jobs/1",
        "https://employer.example/jobs/%GG",
        "https://employer.example/jobs/%",
        "https://employer.example/jobs/%2",
        "https://employer.example/jobs/1\nSet-Cookie: x",
        "https://employer.example/jobs/1\x00",
        "https://employer.example/jobs/1\ud800",
    ],
    ids=[
        "invalid-ipv6-bracket",
        "truncated-ipv6-bracket",
        "percent-GG",
        "trailing-percent",
        "truncated-percent",
        "newline",
        "nul",
        "lone-surrogate",
    ],
)
def test_json_and_rss_malformed_destinations_are_skipped(destination):
    assert describe_feed_item(
        {"title": "Engineer", "url": destination}, "PUBLIC_JSON", ENDPOINT,
    ) is None
    assert describe_feed_item(
        {"title": "Engineer", "link": destination}, "RSS", RSS_ENDPOINT,
    ) is None


def test_valid_relative_and_percent_encoded_destinations_remain_supported():
    relative = describe_feed_item(
        {"title": "Engineer", "link": "/jobs/caf%C3%A9"}, "RSS", RSS_ENDPOINT,
    )
    assert relative is not None
    assert relative.application_url == "https://employer.example/jobs/caf%C3%A9"

    external = describe_feed_item(
        {
            "title": "Engineer",
            "url": "",
            "external_url": "https://employer.example/jobs/external-1",
        },
        "PUBLIC_JSON",
        ENDPOINT,
    )
    assert external is not None
    assert external.application_url == "https://employer.example/jobs/external-1"


@pytest.mark.parametrize(
    "primary",
    [
        "   ",
        "http://[::1",
        "https://employer.example/jobs/%GG",
        "javascript:alert(1)",
        "https://employer.example/jobs/" + "x" * 2000,
    ],
    ids=["blank", "invalid-ipv6", "malformed-percent", "unsupported-scheme", "too-long"],
)
def test_json_feed_uses_valid_external_url_when_primary_destination_is_unusable(
    primary,
):
    item = describe_feed_item(
        {
            "title": "Engineer",
            "url": primary,
            "external_url": "https://employer.example/jobs/external-fallback",
        },
        "PUBLIC_JSON",
        ENDPOINT,
    )
    assert item is not None
    assert item.application_url == "https://employer.example/jobs/external-fallback"


def test_json_feed_prefers_valid_primary_destination_and_skips_when_both_fail():
    preferred = describe_feed_item(
        {
            "title": "Engineer",
            "url": "https://employer.example/jobs/primary",
            "external_url": "https://employer.example/jobs/external-fallback",
        },
        "PUBLIC_JSON",
        ENDPOINT,
    )
    assert preferred is not None
    assert preferred.application_url == "https://employer.example/jobs/primary"

    assert describe_feed_item(
        {
            "title": "Engineer",
            "url": "http://[::1",
            "external_url": "https://employer.example/jobs/%GG",
        },
        "PUBLIC_JSON",
        ENDPOINT,
    ) is None
