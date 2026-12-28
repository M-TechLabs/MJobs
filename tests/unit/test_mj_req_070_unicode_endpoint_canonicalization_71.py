"""MJ-REQ-070 (#71): Unicode endpoint canonicalization and malformed percent refusal.

All pages, feeds and documentation references are synthetic. No network,
browser, provider or worker process is used.
"""
from __future__ import annotations

import copy
import json

import pytest

from services.company_discovery.endpoints import (
    _canonical_documentation_url,
    _canonical_http_url,
    _external_documentation_url_reason,
    documented_feed_admission,
    machine_readable_job_endpoints,
    verify_documented_feed,
)
from services.company_discovery.monitoring import _valid_feed_declaration_receipt
from services.company_discovery.sources import _view_feed_declaration


ORIGIN = "https://employer.example"
CAREERS = f"{ORIGIN}/careers"
FEED_URL = f"{ORIGIN}/jobs.json"
RSS_URL = f"{ORIGIN}/jobs.rss"
DOCS_URL = "https://developers.greenhouse.io/job-board.html"
FEED_BODY = json.dumps({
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


def _feeds(html):
    return machine_readable_job_endpoints(
        CAREERS,
        html,
        include_provenance=True,
    )


def _documented_feed(docs, *, include_rss=False):
    links = (
        '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        + (
            '<link rel="alternate" type="application/rss+xml" href="/jobs.rss">'
            if include_rss else ""
        )
    )
    if docs is not None:
        links += f'<link rel="documentation" href="{docs}">'
    return _feeds(links)


def test_canonical_equivalent_documentation_links_establish_json_precedence():
    feeds = _feeds(
        '<link rel="alternate" type="application/rss+xml" href="/jobs.rss">'
        '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        '<link rel="documentation" '
        'href="HTTPS://Developers.Greenhouse.IO/job-board.html">'
        '<link rel="documentation" '
        'href="https://developers.greenhouse.io:443/job-board.html">'
    )
    assert [(feed["url"], feed["strategy"]) for feed in feeds] == [
        (FEED_URL, "PUBLIC_JSON"),
        (RSS_URL, "RSS"),
    ]
    assert all(
        feed["declaration"]["external_documentation_url"] == DOCS_URL
        for feed in feeds
    )
    result = verify_documented_feed(
        feeds[0],
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=f'<a href="{FEED_URL}">Public feed</a>',
        external_documentation_url=feeds[0]["declaration"][
            "external_documentation_url"],
    )
    assert result["verified"] is True
    assert result["precedence_tier"] == "DOCUMENTED_PUBLIC_FEED"
    assert result["precedence_order"] == 2
    declaration = result["declaration"]
    assert declaration["external_documentation_url"] == DOCS_URL
    assert declaration["verification"][
        "external_documentation_redirect_chain"] == [DOCS_URL, DOCS_URL]
    assert _valid_feed_declaration_receipt(declaration) is True


def test_canonical_equivalent_feed_endpoints_dedupe_and_support_documentation_proof():
    page_url = "HTTPS://EMPLOYER.EXAMPLE:443/careers"
    feeds = machine_readable_job_endpoints(
        page_url,
        '<link rel="alternate" type="application/feed+json" '
        'href="HTTPS://EMPLOYER.EXAMPLE:443/jobs.json">'
        '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        '<link rel="documentation" '
        'href="HTTPS://Developers.Greenhouse.IO.:443/job-board.html">',
        include_provenance=True,
    )
    assert [(feed["url"], feed["strategy"]) for feed in feeds] == [
        (FEED_URL, "PUBLIC_JSON"),
    ]
    assert feeds[0]["declaration"]["page_url"] == CAREERS
    assert feeds[0]["declaration"]["external_documentation_url"] == DOCS_URL
    result = verify_documented_feed(
        feeds[0],
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=f'<a href="{FEED_URL}">Public feed</a>',
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is True
    assert result["precedence_tier"] == "DOCUMENTED_PUBLIC_FEED"
    assert result["precedence_order"] == 2
    assert result["declaration"]["page_url"] == CAREERS
    assert result["declaration"]["external_documentation_url"] == DOCS_URL
    assert _valid_feed_declaration_receipt(result["declaration"]) is True


def test_verify_documented_feed_canonicalizes_endpoint_and_page_without_changing_path():
    feeds = _documented_feed(DOCS_URL, include_rss=True)
    noncanonical = json.loads(json.dumps(feeds[0]))
    noncanonical["url"] = "HTTPS://EMPLOYER.EXAMPLE:443/jobs.json"
    noncanonical["declaration"]["page_url"] = (
        "HTTPS://EMPLOYER.EXAMPLE:443/careers"
    )
    result = verify_documented_feed(
        noncanonical,
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=(
            '<a href="HTTPS://EMPLOYER.EXAMPLE:443/jobs.json">Public feed</a>'
        ),
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is True
    assert result["declaration"]["page_url"] == CAREERS
    assert result["declaration"]["external_documentation_url"] == DOCS_URL
    assert _valid_feed_declaration_receipt(result["declaration"]) is True


def test_documented_feed_admission_projects_canonical_feed_endpoint_identity():
    feeds = _documented_feed(DOCS_URL, include_rss=True)
    noncanonical = json.loads(json.dumps(feeds[0]))
    noncanonical["url"] = (
        "HTTPS://EMPLOYER.EXAMPLE.:443/jobs.json?role=all#feed"
    )
    noncanonical["declaration"]["page_url"] = (
        "HTTPS://EMPLOYER.EXAMPLE:443/careers"
    )
    result = documented_feed_admission(
        noncanonical,
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url="https://employer.example/jobs.json?role=all#feed",
        external_documentation_body=(
            '<a href="https://employer.example/jobs.json?role=all#feed">'
            "Public feed</a>"
        ),
        external_documentation_url=DOCS_URL,
    )
    assert result["documented"] is True
    assert result["precedence_order"] == 2
    assert result["feed"]["url"] == (
        "https://employer.example/jobs.json?role=all#feed"
    )
    assert result["feed"]["declaration"]["page_url"] == CAREERS
    assert result["feed"]["declaration"]["external_documentation_url"] == DOCS_URL
    assert noncanonical["url"] == (
        "HTTPS://EMPLOYER.EXAMPLE.:443/jobs.json?role=all#feed"
    )
    assert _valid_feed_declaration_receipt(
        result["feed"]["declaration"]) is True


def test_unicode_iri_paths_canonicalize_to_one_percent_encoded_identity():
    unicode_origin = "https://b\u00fccher.example"
    punycode_origin = "https://xn--bcher-kva.example"
    canonical = (
        f"{punycode_origin}/jobs/%C3%BCber.json"
        "?q=gr%C3%BC%C3%9Fe&role=all#abschnitt"
    )
    assert _canonical_http_url(
        "HTTPS://B\u00dcCHER.EXAMPLE:443/jobs/\u00fcber.json"
        "?q=gr\u00fc\u00dfe&role=all#abschnitt"
    ) == canonical
    assert _canonical_http_url(
        f"{unicode_origin}/jobs/%c3%bcber.json"
        "?q=gr%c3%bc%c3%9fe&role=all#abschnitt"
    ) == canonical
    assert _canonical_http_url(canonical) == canonical
    assert _canonical_http_url(
        f"{unicode_origin}/jobs%2F\u00fcber.json"
    ) == f"{punycode_origin}/jobs%2F%C3%BCber.json"
    assert _canonical_http_url(
        f"{unicode_origin}/jobs%2F\u00fcber.json"
    ) != _canonical_http_url(f"{unicode_origin}/jobs/\u00fcber.json")
    assert _canonical_http_url(
        f"{unicode_origin}/jobs%25%2f.json"
    ) == f"{punycode_origin}/jobs%25%2F.json"
    assert _canonical_http_url(
        "https://employer.example/\ud800"
    ) is None


@pytest.mark.parametrize(
    ("documentation_body", "expected_verified"),
    [
        (
            "<p>Endpoint: "
            "https://employer.example/jobs/%C3%BCber.json.</p>",
            True,
        ),
        (
            "<p>Endpoint: "
            "https://employer.example/jobs/\u00fcber.json.</p>",
            True,
        ),
        (
            "<p>Endpoint: "
            "https://employer.example/jobs/%c3%bcber.json.</p>",
            True,
        ),
        (
            '<a href="https://employer.example/jobs/%C3%BCber.json">'
            "Public feed</a>",
            True,
        ),
        (
            '<a href="https://employer.example/jobs/\u00fcber.json">'
            "Public feed</a>",
            True,
        ),
        (
            "<p>Endpoint: "
            "https://employer.example/jobs/%C3%BCber.json?more=1.</p>",
            False,
        ),
        (
            "<p>Endpoint: "
            "https://employer.example/jobs/%C3%BCber.json#other.</p>",
            False,
        ),
        (
            "<p>Endpoint: "
            "https://employer.example/jobs%2F%C3%BCber.json.</p>",
            False,
        ),
        (
            "<p>xhttps://employer.example/jobs/%C3%BCber.json</p>",
            False,
        ),
    ],
    ids=[
        "percent-encoded-prose",
        "literal-unicode-prose",
        "lowercase-percent-prose",
        "percent-encoded-link",
        "literal-unicode-link",
        "query-differs",
        "fragment-differs",
        "reserved-escape-differs",
        "prefixed-token",
    ],
)
def test_documentation_proof_canonicalizes_unicode_path_endpoint_text(
    documentation_body, expected_verified,
):
    feed_body = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [{
            "id": "fixture-unicode-path-1",
            "title": "Platform Engineer",
            "url": f"{ORIGIN}/jobs/fixture-unicode-path-1",
            "content_text": "Build Python services.",
        }],
    })
    feeds = machine_readable_job_endpoints(
        CAREERS,
        '<link rel="alternate" type="application/feed+json" '
        'href="/jobs/\u00fcber.json">'
        '<link rel="alternate" type="application/feed+json" '
        'href="/jobs/%C3%BCber.json">'
        f'<link rel="documentation" href="{DOCS_URL}">',
        include_provenance=True,
    )
    expected_endpoint = f"{ORIGIN}/jobs/%C3%BCber.json"
    assert [(feed["url"], feed["strategy"]) for feed in feeds] == [
        (expected_endpoint, "PUBLIC_JSON"),
    ]
    result = verify_documented_feed(
        feeds[0],
        body=feed_body,
        response_media_type="application/feed+json",
        final_url=expected_endpoint,
        external_documentation_body=documentation_body,
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is expected_verified
    assert result["declaration"]["external_documentation_verified"] is (
        expected_verified
    )
    if expected_verified:
        assert result["precedence_tier"] == "DOCUMENTED_PUBLIC_FEED"
        assert result["reasons"] == []
    else:
        assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
        assert result["reasons"] == ["EXTERNAL_DOCUMENTATION_UNVERIFIED"]
    declaration = result["declaration"]
    assert declaration["page_url"] == CAREERS
    assert _valid_feed_declaration_receipt(declaration) is True
    assert _view_feed_declaration(declaration) == declaration


def test_valid_utf8_and_encoded_reserved_delimiters_remain_unchanged():
    unicode_origin = "https://b\u00fccher.example"
    punycode_origin = "https://xn--bcher-kva.example"
    assert _canonical_http_url(
        f"{unicode_origin}/jobs/%c3%bcber%2f.json?q=%3f#frag%23"
    ) == f"{punycode_origin}/jobs/%C3%BCber%2F.json?q=%3F#frag%23"
    feeds = machine_readable_job_endpoints(
        CAREERS,
        '<link rel="alternate" type="application/feed+json" '
        'href="/jobs/%2F%C3%BCber.json">'
        f'<link rel="documentation" href="{DOCS_URL}">',
        include_provenance=True,
    )
    assert [(feed["url"], feed["strategy"]) for feed in feeds] == [
        (f"{ORIGIN}/jobs/%2F%C3%BCber.json", "PUBLIC_JSON"),
    ]
    encoded = verify_documented_feed(
        feeds[0],
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=f"{ORIGIN}/jobs/%2F%C3%BCber.json",
        external_documentation_body=(
            "<p>Endpoint: "
            "https://employer.example/jobs/%2f%c3%bcber.json.</p>"
        ),
        external_documentation_url=DOCS_URL,
    )
    assert encoded["verified"] is True
    assert encoded["precedence_tier"] == "DOCUMENTED_PUBLIC_FEED"
    decoded = verify_documented_feed(
        feeds[0],
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=f"{ORIGIN}/jobs/%2F%C3%BCber.json",
        external_documentation_body=(
            "<p>Endpoint: https://employer.example/jobs/\u00fcber.json.</p>"
        ),
        external_documentation_url=DOCS_URL,
    )
    assert decoded["verified"] is False
    assert decoded["reasons"] == ["EXTERNAL_DOCUMENTATION_UNVERIFIED"]


@pytest.mark.parametrize(
    "malformed_path",
    [
        "/jobs/%GG.json",
        "/jobs/trailing%",
        "/jobs/%G0.json",
        "/jobs/%0.json",
        "/jobs/%2",
        "/jobs/abc%GG/def",
    ],
    ids=[
        "percent-GG",
        "trailing-percent",
        "percent-G0",
        "short-escape",
        "truncated-hex",
        "embedded-GG",
    ],
)
def test_malformed_percent_endpoint_path_is_rejected_before_proof(
    malformed_path,
):
    malformed_url = f"{ORIGIN}{malformed_path}"
    assert _canonical_http_url(malformed_url) is None
    assert machine_readable_job_endpoints(
        CAREERS,
        '<link rel="alternate" type="application/feed+json" '
        f'href="{malformed_path}">'
        f'<link rel="documentation" href="{DOCS_URL}">',
        include_provenance=True,
    ) == []
    feed = {
        "url": malformed_url,
        "strategy": "PUBLIC_JSON",
        "declaration": {
            "page_url": CAREERS,
            "media_type": "application/feed+json",
            "basis": "EXPLICIT_JSON_FEED",
            "endpoint_documentation_verified": False,
            "external_documentation_url": DOCS_URL,
        },
    }
    result = verify_documented_feed(
        feed,
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=malformed_url,
        external_documentation_body=f"<p>Endpoint: {malformed_url}.</p>",
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is False
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert "EXTERNAL_DOCUMENTATION_UNVERIFIED" in result["reasons"]
    assert result["declaration"]["endpoint_documentation_verified"] is False
    assert result["declaration"]["external_documentation_verified"] is False
    admitted = documented_feed_admission(
        feed,
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=malformed_url,
        external_documentation_body=f"<p>Endpoint: {malformed_url}.</p>",
        external_documentation_url=DOCS_URL,
    )
    assert admitted["documented"] is False
    assert admitted["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"


@pytest.mark.parametrize(
    ("malformed_url", "label"),
    [
        (f"{FEED_URL}%GG", "path-percent-GG"),
        (f"{FEED_URL}%", "path-trailing-percent"),
        (f"{FEED_URL}?q=%GG", "query-percent-GG"),
        (f"{FEED_URL}?q=ok%", "query-trailing-percent"),
        (f"{FEED_URL}#frag%GG", "fragment-percent-GG"),
        (f"{FEED_URL}#frag%", "fragment-trailing-percent"),
        ("https://employer%GG.example/jobs.json", "host-percent-GG"),
        ("https://employer.example%/jobs.json", "host-trailing-percent"),
    ],
)
def test_malformed_percent_any_url_component_is_rejected(
    malformed_url, label,
):
    assert _canonical_http_url(malformed_url) is None
    assert _external_documentation_url_reason(malformed_url) is not None
    feed = _documented_feed(DOCS_URL)[0]
    if label.startswith("path-") or label.startswith("query-") or label.startswith("fragment-"):
        proof_body = f"<p>Endpoint: {malformed_url}.</p>"
    else:
        proof_body = (
            f"<p>Endpoint: {malformed_url}.</p>"
        )
    result = verify_documented_feed(
        feed,
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=proof_body,
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is False
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["reasons"] == ["EXTERNAL_DOCUMENTATION_UNVERIFIED"]


@pytest.mark.parametrize(
    "malformed_docs",
    [
        "https://developers.greenhouse.io/job-board.html%GG",
        "https://developers.greenhouse.io/job-board.html%",
        "https://developers.greenhouse.io/job-board%GG.html",
    ],
    ids=["percent-GG", "trailing-percent", "embedded-GG"],
)
def test_malformed_percent_documentation_url_is_rejected(
    malformed_docs,
):
    assert _canonical_documentation_url(malformed_docs) is None
    assert _external_documentation_url_reason(malformed_docs) == (
        "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"
    )
    feed = copy.deepcopy(_documented_feed(DOCS_URL)[0])
    feed["declaration"]["external_documentation_url"] = malformed_docs
    result = verify_documented_feed(
        feed,
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=f'<a href="{FEED_URL}">Feed</a>',
        external_documentation_url=malformed_docs,
    )
    assert result["verified"] is False
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["declaration"]["external_documentation_url"] is None
    assert result["declaration"]["external_documentation_verified"] is False
    assert result["reasons"] == ["EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"]
    assert _valid_feed_declaration_receipt(result["declaration"]) is True


@pytest.mark.parametrize(
    "malformed_page",
    [
        f"{CAREERS}%GG",
        f"{CAREERS}%",
        f"{CAREERS}%2",
    ],
    ids=["percent-GG", "trailing-percent", "truncated-hex"],
)
def test_malformed_percent_page_url_marks_declaration_invalid(
    malformed_page,
):
    feed = copy.deepcopy(_documented_feed(DOCS_URL)[0])
    feed["declaration"]["page_url"] = malformed_page
    result = verify_documented_feed(
        feed,
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=f'<a href="{FEED_URL}">Feed</a>',
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is False
    assert "DECLARATION_PAGE_INVALID" in result["reasons"]
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["declaration"]["endpoint_documentation_verified"] is False
    assert _valid_feed_declaration_receipt(result["declaration"]) is True


@pytest.mark.parametrize(
    "documentation_body",
    [
        f"<p>Endpoint: {FEED_URL}%GG.</p>",
        f"<p>Endpoint: {FEED_URL}%.</p>",
        f"<p>Endpoint: {ORIGIN}/jobs%GG.json.</p>",
        f"<p>Endpoint: {ORIGIN}/jobs/trailing%.</p>",
        f'<a href="{FEED_URL}%GG">Feed</a>',
        f'<a href="{FEED_URL}%">Feed</a>',
    ],
    ids=[
        "prose-path-GG",
        "prose-trailing-percent",
        "prose-different-GG",
        "prose-different-trailing",
        "link-GG",
        "link-trailing-percent",
    ],
)
def test_malformed_percent_proof_token_does_not_verify(
    documentation_body,
):
    result = verify_documented_feed(
        _documented_feed(DOCS_URL)[0],
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=documentation_body,
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is False
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["reasons"] == ["EXTERNAL_DOCUMENTATION_UNVERIFIED"]
    assert result["declaration"]["endpoint_documentation_verified"] is False
    assert result["declaration"]["external_documentation_verified"] is False
