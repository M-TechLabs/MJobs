"""MJ-REQ-070 (#71): isolated synthetic valid/invalid feeds for supported formats.

Every page, feed and documentation reference is synthetic. No network,
browser, provider or worker process is used.
"""
from __future__ import annotations

import json

import pytest

from services.company_discovery.endpoints import (
    documented_feed_admission,
    machine_readable_job_endpoints,
    parse_public_job_feed,
    verify_documented_feed,
)


ORIGIN = "https://employer.example"
CAREERS = f"{ORIGIN}/careers"
FEED_URL = f"{ORIGIN}/jobs.json"
RSS_URL = f"{ORIGIN}/jobs.rss"
DOCS_URL = "https://developers.greenhouse.io/job-board.html"


def _json_feed(item):
    return json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [item],
    })


def _declared(media_type, href="/jobs.json"):
    return machine_readable_job_endpoints(
        CAREERS,
        f'<link rel="alternate" type="{media_type}" href="{href}">'
        f'<link rel="documentation" href="{DOCS_URL}">',
        include_provenance=True,
    )[0]


def _verification_kwargs(feed):
    return {
        "body": _json_feed({
            "id": "fixture-1",
            "title": "Platform Engineer",
            "url": f"{ORIGIN}/jobs/fixture-1",
        }),
        "response_media_type": "application/feed+json",
        "final_url": feed["url"],
        "external_documentation_body": f'<a href="{feed["url"]}">Feed</a>',
        "external_documentation_url": DOCS_URL,
    }


@pytest.mark.parametrize(
    "item",
    [
        {"title": 123, "url": f"{ORIGIN}/jobs/1"},
        {"title": {"value": "Engineer"}, "url": f"{ORIGIN}/jobs/1"},
        {"title": "Engineer", "url": [f"{ORIGIN}/jobs/1"]},
        {"title": "Engineer", "url": 123},
        {"title": "Engineer", "url": "", "external_url": 123},
        {"title": "   ", "url": f"{ORIGIN}/jobs/1"},
        {"title": "Engineer"},
    ],
    ids=[
        "numeric-title",
        "object-title",
        "array-url",
        "numeric-url",
        "numeric-external-url",
        "blank-title",
        "missing-destination",
    ],
)
def test_json_feed_rejects_invalid_item_field_types(item):
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(_json_feed(item), "PUBLIC_JSON")


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_json_feed_rejects_non_finite_constants(token):
    body = (
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer","url":"https://employer.example/jobs/1",'
        f'"extra":{token}' + "}]}"
    )
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(body, "PUBLIC_JSON")


@pytest.mark.parametrize(
    "value",
    ["1e999", "-1e999", "1e309", "[1e999]", '{"nested": -1e999}'],
)
def test_json_feed_rejects_overflowing_non_finite_numbers(value):
    body = (
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer","url":"https://employer.example/jobs/1",'
        f'"extra":{value}' + "}]}"
    )
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(body, "PUBLIC_JSON")


@pytest.mark.parametrize(
    "nested",
    [
        "[" * 5000 + "]" * 5000,
        '{"a":' * 200 + "1" + "}" * 200,
    ],
    ids=["deep-array", "deep-object"],
)
def test_json_feed_excessive_nesting_fails_closed_as_invalid(nested):
    body = (
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer","url":"https://employer.example/jobs/1",'
        f'"extra":{nested}' + "}]}"
    )
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(body, "PUBLIC_JSON")


@pytest.mark.parametrize(
    "body",
    [
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer\\ud800","url":"https://employer.example/jobs/1"}]}',
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer","url":"https://employer.example/jobs/1",'
        '"extra":"\\udfff"}]}',
    ],
    ids=["surrogate-in-title", "surrogate-in-extra"],
)
def test_json_feed_rejects_lone_surrogate_strings(body):
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(body, "PUBLIC_JSON")


def test_json_feed_accepts_valid_external_url_and_unchanged_items():
    item = {
        "id": "fixture-external",
        "title": "Platform Engineer",
        "external_url": f"{ORIGIN}/jobs/external",
    }
    assert parse_public_job_feed(_json_feed(item), "PUBLIC_JSON") == [item]


@pytest.mark.parametrize(
    "item_xml",
    [
        "<title>A</title><title>B</title>"
        "<link>https://employer.example/jobs/1</link>",
        "<title>A</title><link>https://employer.example/jobs/1</link>"
        "<link>https://employer.example/jobs/2</link>",
        "<title>A</title><guid>one</guid><guid>two</guid>"
        "<link>https://employer.example/jobs/1</link>",
    ],
    ids=["duplicate-title", "duplicate-link", "duplicate-guid"],
)
def test_rss_rejects_ambiguous_duplicate_scalar_fields(item_xml):
    body = f"<rss><channel><item>{item_xml}</item></channel></rss>"
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(body, "RSS")


def test_rss_ignores_atom_namespaced_link_instead_of_overriding_job_link():
    body = (
        "<rss><channel><item><title>Engineer</title>"
        "<link>https://employer.example/jobs/1</link>"
        '<atom:link xmlns:atom="http://www.w3.org/2005/Atom" '
        'rel="self" href="https://employer.example/feed"/>'
        "</item></channel></rss>"
    )
    assert parse_public_job_feed(body, "RSS")[0]["link"] == (
        "https://employer.example/jobs/1"
    )

    only_atom_link = (
        "<rss><channel><item><title>Engineer</title>"
        '<atom:link xmlns:atom="http://www.w3.org/2005/Atom" '
        'rel="self" href="https://employer.example/feed"/>'
        "</item></channel></rss>"
    )
    with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
        parse_public_job_feed(only_atom_link, "RSS")


def test_rss_ignores_foreign_namespaced_core_extension_elements():
    body = (
        '<rss xmlns:foo="urn:example:foo"><channel><item>'
        "<foo:title>Other</foo:title><title>Engineer</title>"
        "<foo:link>https://employer.example/jobs/other</foo:link>"
        "<link>https://employer.example/jobs/1</link>"
        "<foo:guid>other</foo:guid><guid>fixture-1</guid>"
        "</item></channel></rss>"
    )
    row = parse_public_job_feed(body, "RSS")[0]
    assert row["title"] == "Engineer"
    assert row["link"] == "https://employer.example/jobs/1"
    assert row["guid"] == "fixture-1"


def test_atom_ignores_foreign_namespaced_core_extension_elements():
    body = (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/"><entry>'
        "<dc:title>Other</dc:title><title>Engineer</title>"
        '<dc:link href="https://employer.example/jobs/other"/>'
        '<link rel="alternate" href="https://employer.example/jobs/1"/>'
        "<dc:id>other</dc:id><id>fixture-atom</id>"
        "</entry></feed>"
    )
    row = parse_public_job_feed(body, "RSS")[0]
    assert row["title"] == "Engineer"
    assert row["link"] == "https://employer.example/jobs/1"
    assert row["id"] == "fixture-atom"


def test_atom_rejects_duplicate_title_and_id():
    for fields in (
        "<title>A</title><title>B</title>"
        '<link rel="alternate" href="https://employer.example/jobs/1"/>',
        "<title>A</title><id>one</id><id>two</id>"
        '<link rel="alternate" href="https://employer.example/jobs/1"/>',
    ):
        body = (
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
            + fields + "</entry></feed>"
        )
        with pytest.raises(ValueError, match="COMPANY_JOB_FEED_INVALID"):
            parse_public_job_feed(body, "RSS")


def test_atom_accepts_valid_alternate_alongside_self_and_enclosure_links():
    body = (
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
        "<title>Engineer</title><id>fixture-atom</id>"
        '<link rel="self" href="https://employer.example/feed.atom"/>'
        '<link rel="enclosure" href="https://employer.example/files/role.pdf"/>'
        '<link rel="alternate" type="text/html" '
        'href="https://employer.example/jobs/atom-1"/>'
        "</entry></feed>"
    )
    assert parse_public_job_feed(body, "RSS")[0]["link"] == (
        "https://employer.example/jobs/atom-1"
    )


@pytest.mark.parametrize(
    "final_url",
    [
        f"{FEED_URL}%GG",
        f"{FEED_URL}%",
        f"{ORIGIN}/jobs/%2",
    ],
    ids=["percent-GG", "trailing-percent", "truncated-hex"],
)
def test_documented_feed_rejects_malformed_final_url(final_url):
    feed = _declared("application/feed+json")
    kwargs = _verification_kwargs(feed)
    kwargs["final_url"] = final_url
    result = verify_documented_feed(feed, **kwargs)
    assert result["verified"] is False
    assert result["reasons"] == ["RESPONSE_FINAL_URL_MISMATCH"]
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["precedence_order"] == 4

    admission = documented_feed_admission(feed, **kwargs)
    assert admission["documented"] is False
    assert admission["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert admission["precedence_order"] == 4


def test_documented_feed_accepts_canonical_equivalent_final_url():
    feed = _declared("application/feed+json")
    kwargs = _verification_kwargs(feed)
    kwargs["final_url"] = "HTTPS://EMPLOYER.EXAMPLE:443/jobs.json"
    result = verify_documented_feed(feed, **kwargs)
    assert result["verified"] is True
    assert result["precedence_tier"] == "DOCUMENTED_PUBLIC_FEED"
    assert result["precedence_order"] == 2


def test_invalid_json_feed_cannot_be_admitted_as_documented():
    feed = _declared("application/feed+json")
    kwargs = _verification_kwargs(feed)
    kwargs["body"] = _json_feed({
        "title": 123,
        "url": f"{ORIGIN}/jobs/invalid",
    })
    result = verify_documented_feed(feed, **kwargs)
    assert result["verified"] is False
    assert result["reasons"] == ["FEED_FORMAT_MISMATCH"]
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    admission = documented_feed_admission(feed, **kwargs)
    assert admission["documented"] is False
    assert admission["precedence_order"] == 4


def test_invalid_rss_feed_cannot_be_admitted_as_documented():
    feed = _declared("application/rss+xml", href="/jobs.rss")
    body = (
        "<rss><channel><item><title>A</title>"
        "<link>https://employer.example/jobs/1</link>"
        "<link>https://employer.example/jobs/2</link>"
        "</item></channel></rss>"
    )
    result = verify_documented_feed(
        feed,
        body=body,
        response_media_type="application/rss+xml",
        final_url=RSS_URL,
        external_documentation_body=f'<a href="{RSS_URL}">Feed</a>',
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is False
    assert result["reasons"] == ["FEED_FORMAT_MISMATCH"]
    assert result["precedence_tier"] == "RSS_ATOM"
    assert result["precedence_order"] == 3
