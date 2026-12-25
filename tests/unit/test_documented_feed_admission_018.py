"""MJ-REQ-018 (#19): documented-feed verification and admission with synthetic fixtures."""
from __future__ import annotations

from copy import deepcopy
import json

import pytest

from services.company_discovery.endpoints import (
    documented_feed_admission,
    machine_readable_job_endpoints,
    verify_documented_feed,
)
from services.company_discovery.monitoring import _valid_feed_declaration_receipt
from services.discovery.sources.contract import (
    CollectionStrategy,
    collection_precedence_order,
    collection_precedence_tier,
)


ORIGIN = "https://employer.example"
CAREERS = f"{ORIGIN}/careers"
DOCUMENTATION_URL = "https://developers.greenhouse.io/job-board.html"
JSON_FEED_BODY = json.dumps({
    "version": "https://jsonfeed.org/version/1.1",
    "items": [{
        "id": "fixture-1",
        "title": "Platform Engineer",
        "url": f"{ORIGIN}/jobs/fixture-1",
        "content_text": "Build Python services.",
    }],
})
RSS_BODY = (
    "<rss version='2.0'><channel><item>"
    "<title>Platform Engineer</title>"
    f"<link>{ORIGIN}/jobs/fixture-rss</link>"
    "</item></channel></rss>"
)
ATOM_BODY = (
    "<feed xmlns='http://www.w3.org/2005/Atom'><entry>"
    "<title>Platform Engineer</title>"
    f"<link rel='alternate' href='{ORIGIN}/jobs/fixture-atom'/>"
    "</entry></feed>"
)


def declared(media_type, href="/jobs"):
    return machine_readable_job_endpoints(
        CAREERS,
        f'<link rel="alternate" type="{media_type}" title="Documented Jobs" href="{href}">'
        f'<link rel="documentation" href="{DOCUMENTATION_URL}">',
        include_provenance=True,
    )[0]


def verify_documented(feed, **kwargs):
    endpoint = feed.get("url", f"{ORIGIN}/jobs")
    kwargs.setdefault(
        "external_documentation_body",
        f'<html><a href="{endpoint}">Employer public job feed</a></html>',
    )
    kwargs.setdefault("external_documentation_url", DOCUMENTATION_URL)
    return verify_documented_feed(feed, **kwargs)


@pytest.mark.parametrize(
    ("media_type", "response_type", "body", "observed_media", "observed_format"),
    [
        ("application/feed+json", "application/feed+json; charset=utf-8",
         JSON_FEED_BODY, "JSON_FEED", "JSON_FEED"),
        ("application/feed+json", "application/json",
         JSON_FEED_BODY, "JSON", "JSON_FEED"),
        ("application/json", "application/json",
         JSON_FEED_BODY, "JSON", "JSON_FEED"),
        ("application/rss+xml", "application/rss+xml",
         RSS_BODY, "RSS", "RSS"),
        ("application/rss+xml", "application/xml; charset=utf-8",
         RSS_BODY, "XML", "RSS"),
        ("application/atom+xml", "application/atom+xml; charset=utf-8",
         ATOM_BODY, "ATOM", "ATOM"),
        ("application/atom+xml", "text/xml",
         ATOM_BODY, "XML", "ATOM"),
    ],
)
def test_declared_feed_admitted_only_when_same_origin_response_matches(
    media_type, response_type, body, observed_media, observed_format
):
    feed = declared(media_type)
    result = verify_documented(
        feed, body=body, response_media_type=response_type, final_url=feed["url"])

    assert result["verified"] is True
    assert result["reasons"] == []
    assert result["precedence_tier"] == "DOCUMENTED_PUBLIC_FEED"
    assert result["precedence_order"] == 2
    assert result["observed_media_type"] == observed_media
    assert result["observed_format"] == observed_format
    assert result["declaration"]["endpoint_documentation_verified"] is True
    assert result["declaration"]["verification"]["status"] == "VERIFIED"
    assert result["declaration"]["verification"]["basis"] == (
        "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT")
    assert result["declaration"]["verification"]["observed_format"] == observed_format
    assert result["declaration"]["page_url"] == CAREERS
    assert result["declaration"]["media_type"] == media_type


@pytest.mark.parametrize(
    ("media_type", "response_type", "body", "expected_reason", "tier", "order"),
    [
        ("application/feed+json", "text/html; charset=utf-8", JSON_FEED_BODY,
         "RESPONSE_MEDIA_TYPE_MISMATCH", "PUBLIC_STRUCTURED_JSON", 4),
        ("application/feed+json", None, JSON_FEED_BODY,
         "RESPONSE_MEDIA_TYPE_MISSING", "PUBLIC_STRUCTURED_JSON", 4),
        ("application/rss+xml", "application/rss+xml", ATOM_BODY,
         "FEED_FORMAT_MISMATCH", "RSS_ATOM", 3),
        ("application/atom+xml", "application/atom+xml", RSS_BODY,
         "FEED_FORMAT_MISMATCH", "RSS_ATOM", 3),
        ("application/json", "application/json", '{"jobs": []}',
         "FEED_FORMAT_MISMATCH", "PUBLIC_STRUCTURED_JSON", 4),
        ("application/rss+xml", "application/rss+xml",
         "<html><body>not a feed</body></html>",
         "FEED_FORMAT_MISMATCH", "RSS_ATOM", 3),
    ],
)
def test_unverified_declaration_falls_back_to_lower_machine_readable_tier(
    media_type, response_type, body, expected_reason, tier, order
):
    feed = declared(media_type)
    result = verify_documented(
        feed, body=body, response_media_type=response_type, final_url=feed["url"])

    assert result["verified"] is False
    assert expected_reason in result["reasons"]
    assert result["precedence_tier"] == tier
    assert result["precedence_order"] == order
    assert result["declaration"]["endpoint_documentation_verified"] is False
    assert result["declaration"]["verification"]["status"] == "UNVERIFIED"

    admission = documented_feed_admission(
        feed, body=body, response_media_type=response_type, final_url=feed["url"],
        external_documentation_body=(
            f'<a href="{feed["url"]}">Employer public feed</a>'),
        external_documentation_url=DOCUMENTATION_URL)
    assert admission["documented"] is False
    assert admission["precedence_tier"] == tier
    assert admission["feed"]["declaration"]["verification"]["reasons"] == result["reasons"]


@pytest.mark.parametrize(
    ("change", "expected_reason"),
    [
        (lambda declaration, feed: declaration.update(
            page_url="https://other.example/careers"), "DECLARATION_ORIGIN_MISMATCH"),
        (lambda declaration, feed: declaration.update(
            media_type="text/html"), "DECLARATION_MEDIA_TYPE_INVALID"),
        (lambda declaration, feed: declaration.update(
            basis="GENERIC_JSON"), "DECLARATION_BASIS_MISMATCH"),
        (lambda declaration, feed: declaration.update(
            endpoint_documentation_verified="yes"), "DECLARATION_INVALID"),
        (lambda declaration, feed: feed.update(
            url="https://other.example/jobs"), "DECLARATION_ORIGIN_MISMATCH"),
    ],
)
def test_tampered_declaration_is_never_admitted_as_documented(change, expected_reason):
    feed = declared("application/feed+json")
    change(feed["declaration"], feed)
    result = verify_documented(
        feed, body=JSON_FEED_BODY,
        response_media_type="application/feed+json", final_url=None)
    assert result["verified"] is False
    assert expected_reason in result["reasons"]
    assert result["declaration"]["endpoint_documentation_verified"] is False


def test_declaration_strategy_mismatch_is_unverified():
    feed = declared("application/feed+json")
    mismatched = {**feed, "strategy": "RSS"}
    result = verify_documented(
        mismatched, body=JSON_FEED_BODY,
        response_media_type="application/feed+json", final_url=None)
    assert result["verified"] is False
    assert "DECLARATION_STRATEGY_MISMATCH" in result["reasons"]
    assert result["precedence_tier"] == "RSS_ATOM"


def test_same_origin_declaration_only_is_a_distinct_weaker_status():
    feed = machine_readable_job_endpoints(
        CAREERS,
        '<link rel="alternate" type="application/feed+json" href="/jobs">',
        include_provenance=True,
    )[0]
    result = verify_documented_feed(
        feed, body=JSON_FEED_BODY, response_media_type="application/feed+json",
        final_url=feed["url"],
    )
    assert result["verified"] is False
    assert result["declaration"]["same_origin_declaration_verified"] is True
    assert result["declaration"]["endpoint_documentation_verified"] is False
    assert result["declaration"]["verification"]["status"] == "COMPANY_DECLARED"
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["precedence_order"] == 4
    assert result["reasons"] == ["EXTERNAL_DOCUMENTATION_UNVERIFIED"]


@pytest.mark.parametrize(
    ("documentation_url", "expected_reason"),
    [
        ("https://employer.wixsite.com/careers", "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"),
        ("https://support.wixsite.com/employer/help", "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"),
        ("https://employer.wix.com/careers", "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"),
        ("https://employer.github.io/jobs", "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"),
        ("https://boards.greenhouse.io/employer/jobs", "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"),
        ("https://developers.greenhouse.io.attacker.example/jobs",
         "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"),
        ("https://docs-greenhouse.io/jobs", "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"),
        ("https://developers.greenhouse.io.evil.example/jobs",
         "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"),
        ("https://learn.microsoft.com/en-us/answers/123",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://learn.microsoft.com/en-us/community/thread",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://learn.microsoft.com/en-us/profile/alex",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://learn.microsoft.com/en-us/forums/topic",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com/en/answers/question",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com/en/community/post",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com/en/restful/not-rest",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com/en/rest/../answers/question",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com/en/rest/%2e%2e/answers/question",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com/en/rest/%252e%252e/answers/question",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com/EN/rest/company/feed",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com//en/rest/company/feed",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com/en/rest/company/feed?next=/answers",
         "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"),
        ("https://docs.github.com:8443/en/rest/company/feed",
         "EXTERNAL_DOCUMENTATION_PORT_INVALID"),
    ],
)
def test_company_pages_lookalikes_and_unreviewed_paths_are_company_declared(
    documentation_url, expected_reason,
):
    feed = machine_readable_job_endpoints(
        CAREERS,
        '<link rel="alternate" type="application/feed+json" href="/jobs">'
        f'<link rel="documentation" href="{documentation_url}">',
        include_provenance=True,
    )[0]
    feed["declaration"]["external_documentation_url"] = documentation_url
    result = verify_documented_feed(
        feed,
        body=JSON_FEED_BODY,
        response_media_type="application/feed+json",
        final_url=feed["url"],
        external_documentation_body=(
            f'<a href="{feed["url"]}">Employer public feed</a>'),
        external_documentation_url=documentation_url,
    )
    assert result["verified"] is False
    assert expected_reason in result["reasons"]
    assert result["declaration"]["external_documentation_verified"] is False
    assert result["declaration"]["verification"]["status"] == "COMPANY_DECLARED"
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"


def test_allowlisted_documentation_may_redirect_only_between_allowlisted_https_hosts():
    feed = declared("application/feed+json")
    final_url = "https://docs.github.com/en/rest/company/feed-reference"
    result = verify_documented_feed(
        feed,
        body=JSON_FEED_BODY,
        response_media_type="application/feed+json",
        final_url=feed["url"],
        external_documentation_body=f'<a href="{feed["url"]}">Feed</a>',
        external_documentation_url=final_url,
        external_documentation_redirect_chain=[DOCUMENTATION_URL],
    )
    assert result["verified"] is True
    assert result["declaration"]["verification"]["external_documentation_redirect_chain"] == [
        DOCUMENTATION_URL, DOCUMENTATION_URL, final_url,
    ]
    assert _valid_feed_declaration_receipt(result["declaration"]) is True


def test_redirect_off_list_or_http_declared_host_cannot_be_outside_proof():
    feed = declared("application/feed+json")
    redirected_url = "https://company.github.io/feed-docs"
    feed["declaration"]["external_documentation_url"] = (
        "https://docs.github.com/en/rest/company/feed-docs")
    result = verify_documented_feed(
        feed,
        body=JSON_FEED_BODY,
        response_media_type="application/feed+json",
        final_url=feed["url"],
        external_documentation_body=f'<a href="{feed["url"]}">Feed</a>',
        external_documentation_url=redirected_url,
        external_documentation_redirect_chain=["https://docs.github.com/en/rest/company/feed-docs"],
    )
    assert result["verified"] is False
    assert "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED" in result["reasons"]
    assert result["declaration"]["verification"]["status"] == "COMPANY_DECLARED"

    feed["declaration"]["external_documentation_url"] = DOCUMENTATION_URL
    final_allowlisted_url = "https://docs.github.com/en/rest/company/feed-docs"
    intermediate_offlist = verify_documented_feed(
        feed,
        body=JSON_FEED_BODY,
        response_media_type="application/feed+json",
        final_url=feed["url"],
        external_documentation_body=f'<a href="{feed["url"]}">Feed</a>',
        external_documentation_url=final_allowlisted_url,
        external_documentation_redirect_chain=["https://docs.github.com/en-us/answers/redirect"],
    )
    assert "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED" in intermediate_offlist["reasons"]
    assert intermediate_offlist["declaration"]["verification"]["status"] == "COMPANY_DECLARED"

    feed["declaration"]["external_documentation_url"] = (
        "http://developers.greenhouse.io/job-board.html")
    http_result = verify_documented_feed(
        feed,
        body=JSON_FEED_BODY,
        response_media_type="application/feed+json",
        final_url=feed["url"],
        external_documentation_body=f'<a href="{feed["url"]}">Feed</a>',
        external_documentation_url=DOCUMENTATION_URL,
    )
    assert "EXTERNAL_DOCUMENTATION_HTTPS_REQUIRED" in http_result["reasons"]
    assert http_result["declaration"]["verification"]["status"] == "COMPANY_DECLARED"


def test_missing_declaration_is_unverified_and_kept_absent():
    feed = declared("application/feed+json")
    without_declaration = {"url": feed["url"], "strategy": feed["strategy"]}
    admission = documented_feed_admission(
        without_declaration, body=JSON_FEED_BODY,
        response_media_type="application/feed+json", final_url=None)
    assert admission["documented"] is False
    assert admission["verification"]["reasons"] == ["DECLARATION_MISSING"]
    assert "declaration" not in admission["feed"]
    assert admission["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"


def test_cross_origin_final_url_is_unverified():
    feed = declared("application/rss+xml")
    result = verify_documented(
        feed, body=RSS_BODY, response_media_type="application/rss+xml",
        final_url="https://other.example/jobs.xml")
    assert result["verified"] is False
    assert "RESPONSE_FINAL_URL_MISMATCH" in result["reasons"]
    assert result["precedence_tier"] == "RSS_ATOM"


def test_client_claim_cannot_spoof_endpoint_documentation_verification():
    feed = deepcopy(declared("application/feed+json"))
    feed["declaration"]["endpoint_documentation_verified"] = True
    result = verify_documented(
        feed, body=JSON_FEED_BODY, response_media_type="text/html", final_url=feed["url"])
    assert result["verified"] is False
    assert "RESPONSE_MEDIA_TYPE_MISMATCH" in result["reasons"]
    assert result["declaration"]["endpoint_documentation_verified"] is False


def test_admission_updates_a_copy_and_discovery_never_preclaims_verification():
    feed = declared("application/feed+json")
    assert feed["declaration"]["endpoint_documentation_verified"] is False
    admission = documented_feed_admission(
        feed, body=JSON_FEED_BODY,
        response_media_type="application/feed+json; charset=utf-8",
        final_url=feed["url"],
        external_documentation_body=(
            f'<a href="{feed["url"]}">Employer public feed</a>'),
        external_documentation_url=DOCUMENTATION_URL)
    assert admission["documented"] is True
    assert admission["precedence_tier"] == "DOCUMENTED_PUBLIC_FEED"
    assert admission["precedence_order"] == 2
    assert admission["feed"]["declaration"]["endpoint_documentation_verified"] is True
    assert feed["declaration"]["endpoint_documentation_verified"] is False
    assert admission["feed"] is not feed
    assert admission["feed"]["declaration"] is not feed["declaration"]


def test_unsupported_feed_strategy_is_rejected_before_admission():
    feed = declared("application/rss+xml")
    with pytest.raises(ValueError, match="^COMPANY_JOB_FEED_STRATEGY_INVALID$"):
        verify_documented_feed(
            {**feed, "strategy": "BROWSER"}, body=RSS_BODY,
            response_media_type="application/rss+xml")
    with pytest.raises(ValueError, match="^COMPANY_JOB_FEED_DECLARATION_INVALID$"):
        verify_documented_feed([], body=RSS_BODY, response_media_type="application/rss+xml")


def test_requirement_ladder_maps_automatic_strategies_without_ocr():
    expected = {
        CollectionStrategy.API: ("DOCUMENTED_OFFICIAL_API", 1),
        CollectionStrategy.FEED: ("RSS_ATOM", 3),
        CollectionStrategy.PUBLIC_JSON: ("PUBLIC_STRUCTURED_JSON", 4),
        CollectionStrategy.PUBLIC_HTML: ("STRUCTURED_HTML", 5),
        CollectionStrategy.BROWSER: ("BROWSER_RENDERING", 6),
        CollectionStrategy.ACCESSIBILITY: ("ACCESSIBILITY_DOM", 7),
    }
    for strategy, (tier, order) in expected.items():
        assert collection_precedence_tier(strategy) == tier
        assert collection_precedence_order(tier) == order
    assert collection_precedence_order("DOCUMENTED_PUBLIC_FEED") == 2
    assert collection_precedence_order("OCR_FALLBACK") == 8
    assert all(
        collection_precedence_tier(strategy) != "OCR_FALLBACK"
        for strategy in CollectionStrategy
    )
    assert collection_precedence_tier(CollectionStrategy.MANUAL) is None
    assert collection_precedence_tier(CollectionStrategy.DISABLED) is None
    assert collection_precedence_order("UNKNOWN") is None
