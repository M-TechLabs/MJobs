"""MJ-REQ-070 (#71): exact endpoint documentation provenance and readback.

All employer, feed, documentation and job pages are synthetic offline fixtures.
No provider, employer or external documentation request is made.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import insert, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.domains import record_company_domain
from services.company_discovery.endpoints import (
    machine_readable_job_endpoints,
    verify_documented_feed,
)
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.monitoring import _valid_feed_declaration_receipt
from services.company_discovery.sources import list_company_source_view
from tests.integration.test_mj_req_018_strategy_precedence import (
    _OfflinePublicClient,
    _fixture_store,
    _forbid_browser,
)
from tests.integration.test_spine import PROFILE


ORIGIN = "https://employer.example"
HOMEPAGE = f"{ORIGIN}/"
CAREERS = f"{ORIGIN}/careers"
FEED_URL = f"{ORIGIN}/jobs.json"
JOB_URL = f"{ORIGIN}/jobs/admitted-1"
DOCS_URL = "https://docs.github.com/en/rest/company/feed-reference"
FEED_BODY = json.dumps({
    "version": "https://jsonfeed.org/version/1.1",
    "items": [{
        "id": "admitted-1",
        "title": "Platform Engineer",
        "url": JOB_URL,
        "content_text": "Build Python services.",
    }],
})


def _declared_feed():
    return machine_readable_job_endpoints(
        CAREERS,
        '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        f'<link rel="documentation" href="{DOCS_URL}">',
        include_provenance=True,
    )[0]


@pytest.mark.parametrize("documentation_body", [
    f'<a href="{FEED_URL}.attacker.example/feed">Feed</a>',
    f'<a href="{FEED_URL}/more">Feed</a>',
    f'<a href="{FEED_URL}?redirect=https://attacker.example/">Feed</a>',
    f'<a href="{FEED_URL}#other">Feed</a>',
    f'<p>See https://employer.example/jobs.json-other for details.</p>',
    f'<p>x{FEED_URL}</p>',
], ids=["suffix-host", "suffix-path", "suffix-query", "suffix-fragment",
        "hyphen-suffix", "scheme-prefix"])
def test_documentation_proof_rejects_a_longer_url_that_only_starts_with_the_feed(
    documentation_body,
):
    result = verify_documented_feed(
        _declared_feed(),
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=documentation_body,
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is False
    assert result["reasons"] == ["EXTERNAL_DOCUMENTATION_UNVERIFIED"]
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["precedence_order"] == 4
    assert result["declaration"]["endpoint_documentation_verified"] is False
    assert result["declaration"]["same_origin_declaration_verified"] is True
    assert result["declaration"]["external_documentation_verified"] is False
    assert result["declaration"]["verification"]["status"] == "COMPANY_DECLARED"


@pytest.mark.parametrize("documentation_body", [
    f'<a href="{FEED_URL}">Feed</a>',
    f'<p>Public endpoint: {FEED_URL}.</p>',
    f'<code>{FEED_URL}</code>',
], ids=["exact-link", "sentence-punctuation", "code-text"])
def test_documentation_proof_accepts_the_exact_endpoint_reference(documentation_body):
    result = verify_documented_feed(
        _declared_feed(),
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=documentation_body,
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is True
    assert result["reasons"] == []
    assert result["precedence_tier"] == "DOCUMENTED_PUBLIC_FEED"
    assert result["precedence_order"] == 2
    assert result["declaration"]["endpoint_documentation_verified"] is True
    assert result["declaration"]["external_documentation_verified"] is True
    assert result["declaration"]["verification"] == {
        "status": "VERIFIED",
        "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
        "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
        "precedence_order": 2,
        "observed_media_type": "JSON_FEED",
        "observed_format": "JSON_FEED",
        "external_documentation_url": DOCS_URL,
        "external_documentation_basis": "EXACT_ENDPOINT_REFERENCE",
        "external_documentation_redirect_chain": [DOCS_URL, DOCS_URL],
        "reasons": [],
    }


@pytest.mark.parametrize("punctuation", [".", ",", ";"])
def test_documentation_proof_keeps_link_attribute_identity_exact(punctuation):
    result = verify_documented_feed(
        _declared_feed(),
        body=FEED_BODY,
        response_media_type="application/feed+json",
        final_url=FEED_URL,
        external_documentation_body=(
            f'<a href="{FEED_URL}{punctuation}">Feed</a>'),
        external_documentation_url=DOCS_URL,
    )
    assert result["verified"] is False
    assert result["reasons"] == ["EXTERNAL_DOCUMENTATION_UNVERIFIED"]
    assert result["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
    assert result["declaration"]["endpoint_documentation_verified"] is False
    assert result["declaration"]["external_documentation_verified"] is False
    assert result["declaration"]["verification"]["status"] == "COMPANY_DECLARED"


def _documented_pages(*, media_type="application/feed+json"):
    return {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            f'<link rel="alternate" type="{media_type}" title="Jobs feed" href="/jobs.json">'
            f'<link rel="documentation" href="{DOCS_URL}">'
            "<h1>Employer Example Careers</h1>"
        ),
        FEED_URL: FEED_BODY,
        JOB_URL: (
            '<script type="application/ld+json">' + json.dumps({
                "@context": "https://schema.org",
                "@type": "JobPosting",
                "identifier": {"@type": "PropertyValue", "value": "admitted-1"},
                "title": "Platform Engineer",
                "url": JOB_URL,
                "hiringOrganization": {
                    "@type": "Organization", "name": "Employer Example",
                    "url": HOMEPAGE,
                },
                "potentialAction": {
                    "@type": "ApplyAction", "target": f"{ORIGIN}/apply/admitted-1",
                },
            }) + "</script>"
        ),
    }


def _discover_documented_feed(tmp_path, monkeypatch, documentation_body, name):
    _forbid_browser(monkeypatch)
    fetched_docs = []

    def fetch_documentation(url, _check):
        fetched_docs.append(url)
        return SimpleNamespace(url=url, text=documentation_body)

    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        fetch_documentation,
    )
    client = _OfflinePublicClient(
        _documented_pages(),
        media_types={FEED_URL: "application/feed+json; charset=utf-8"},
    )
    store = _fixture_store(tmp_path, name, mode="PERSONAL")
    database_url = str(store.engine.url)
    company_id = identity("company", "employer-example")
    try:
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id, name="Employer Example", domain="employer.example",
            ))
        record_company_domain(
            store, company_id, "employer.example", "VERIFIED_EXISTING_DOMAIN",
            ["synthetic:verified-domain"],
        )
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "json_feed"
        assert result["endpoint"] == FEED_URL
        assert result["jobs_imported"] == 1
        assert fetched_docs == [DOCS_URL]
        assert client.requests[:3] == [HOMEPAGE, CAREERS, FEED_URL]
        assert all(request.startswith(ORIGIN) for request in client.requests)
    finally:
        store.engine.dispose()
    return database_url, company_id


def test_verified_documentation_provenance_is_read_back_from_discovery_receipt(
    tmp_path, monkeypatch,
):
    database_url, company_id = _discover_documented_feed(
        tmp_path,
        monkeypatch,
        f'<html><a href="{FEED_URL}">Employer public JSON feed</a></html>',
        "documented-readback-verified.db",
    )
    reopened = Store(database_url)
    try:
        source, = list_company_source_view(
            reopened, PROFILE["id"], company_id=company_id,
        )
        assert (source["provider"], source["tenant"], source["collection_strategy"]) == (
            "json_feed", company_id, "PUBLIC_JSON",
        )
        assert (source["career_url"], source["status"]) == (CAREERS, "ENABLED")
        discovery, = [
            event["details"] for event in source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        assert discovery["discovery_method"] == "SAME_ORIGIN_MACHINE_READABLE_FEED"
        assert (discovery["endpoint"], discovery["careers_url"]) == (FEED_URL, CAREERS)
        assert discovery["feed_declaration"] == {
            "page_url": CAREERS,
            "media_type": "application/feed+json",
            "basis": "EXPLICIT_JSON_FEED",
            "endpoint_documentation_verified": True,
            "same_origin_declaration_verified": True,
            "external_documentation_verified": True,
            "external_documentation_url": DOCS_URL,
            "verification": {
                "status": "VERIFIED",
                "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
                "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                "precedence_order": 2,
                "observed_media_type": "JSON_FEED",
                "observed_format": "JSON_FEED",
                "external_documentation_url": DOCS_URL,
                "external_documentation_basis": "EXACT_ENDPOINT_REFERENCE",
                "external_documentation_redirect_chain": [DOCS_URL, DOCS_URL],
                "reasons": [],
            },
        }
        assert _valid_feed_declaration_receipt(
            discovery["feed_declaration"]) is True
        app = create_app(
            reopened, "http://127.0.0.1:8090", tmp_path,
            operation_mode="PERSONAL",
        )
        with TestClient(app) as client:
            response = client.get(
                "/company-sources/view", params={"profile_id": PROFILE["id"]},
            )
            assert response.status_code == 200, response.text
            api_source, = response.json()["company_sources"]
        api_discovery, = [
            event["details"] for event in api_source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        assert api_discovery["feed_declaration"] == discovery["feed_declaration"]
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize(
    ("case_name", "documentation_body"),
    [
        ("unrelated-page", f'<html>Employer Example careers: {CAREERS}</html>'),
        ("longer-url-prefix",
         f'<html><a href="{FEED_URL}.attacker.example/feed">Lookalike feed</a></html>'),
    ],
    ids=["unrelated-page", "longer-url-prefix"],
)
def test_documentation_downgrade_is_read_back_without_verified_claim(
    tmp_path, monkeypatch, case_name, documentation_body,
):
    database_url, company_id = _discover_documented_feed(
        tmp_path,
        monkeypatch,
        documentation_body,
        f"documented-readback-downgraded-{case_name}.db",
    )
    reopened = Store(database_url)
    try:
        source, = list_company_source_view(
            reopened, PROFILE["id"], company_id=company_id,
        )
        discovery, = [
            event["details"] for event in source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        declaration = discovery["feed_declaration"]
        assert declaration["endpoint_documentation_verified"] is False
        assert declaration["same_origin_declaration_verified"] is True
        assert declaration["external_documentation_verified"] is False
        assert declaration["external_documentation_url"] == DOCS_URL
        assert declaration["verification"] == {
            "status": "COMPANY_DECLARED",
            "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "observed_media_type": "JSON_FEED",
            "observed_format": "JSON_FEED",
            "reasons": ["EXTERNAL_DOCUMENTATION_UNVERIFIED"],
        }
        assert _valid_feed_declaration_receipt(declaration) is True
    finally:
        reopened.engine.dispose()


def test_tampered_or_unreviewed_documentation_receipt_is_omitted_from_readback(
    tmp_path, monkeypatch,
):
    database_url, company_id = _discover_documented_feed(
        tmp_path,
        monkeypatch,
        f'<html><a href="{FEED_URL}">Employer public JSON feed</a></html>',
        "documented-readback-tampered.db",
    )
    reopened = Store(database_url)
    try:
        with reopened.engine.begin() as connection:
            audit_rows = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).mappings().all()
            audit = next(row for row in audit_rows
                         if row["payload"].get("endpoint") == FEED_URL)
            tampered = json.loads(json.dumps(audit["payload"]))
            tampered["feed_declaration"]["verification"][
                "external_documentation_url"] = (
                    "https://docs.github.com/en/rest/feed?token=PRIVATE")
            connection.execute(update(m.audit).where(
                m.audit.c.id == audit["id"],
            ).values(payload=tampered))
        source, = list_company_source_view(
            reopened, PROFILE["id"], company_id=company_id,
        )
        discovery, = [
            event["details"] for event in source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        assert "feed_declaration" not in discovery
        assert "PRIVATE" not in str(source)
    finally:
        reopened.engine.dispose()


def test_legacy_feed_declaration_receipt_is_omitted_from_readback(
    tmp_path, monkeypatch,
):
    database_url, company_id = _discover_documented_feed(
        tmp_path,
        monkeypatch,
        f'<html><a href="{FEED_URL}">Employer public JSON feed</a></html>',
        "documented-readback-legacy.db",
    )
    legacy = {
        "page_url": CAREERS,
        "media_type": "application/feed+json",
        "basis": "EXPLICIT_JSON_FEED",
        "endpoint_documentation_verified": True,
        "verification": {
            "status": "VERIFIED",
            "basis": "SAME_ORIGIN_DECLARATION_AND_OBSERVED_FORMAT",
            "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
            "precedence_order": 2,
            "observed_media_type": "JSON_FEED",
            "observed_format": "JSON_FEED",
            "reasons": [],
        },
    }
    assert _valid_feed_declaration_receipt(legacy) is True
    reopened = Store(database_url)
    try:
        with reopened.engine.begin() as connection:
            audit_rows = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).mappings().all()
            audit = next(row for row in audit_rows
                         if row["payload"].get("endpoint") == FEED_URL)
            payload = json.loads(json.dumps(audit["payload"]))
            payload["feed_declaration"] = legacy
            connection.execute(update(m.audit).where(
                m.audit.c.id == audit["id"],
            ).values(payload=payload))
        source, = list_company_source_view(
            reopened, PROFILE["id"], company_id=company_id,
        )
        discovery, = [
            event["details"] for event in source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        assert "feed_declaration" not in discovery
        assert discovery["endpoint"] == FEED_URL
    finally:
        reopened.engine.dispose()
