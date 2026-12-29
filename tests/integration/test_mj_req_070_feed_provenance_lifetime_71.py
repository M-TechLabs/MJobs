"""MJ-REQ-070 (#71): declared-feed provenance lifetime and cross-domain refusal.

All employer, feed and job pages are synthetic offline fixtures. Normal
(non-fixture) discovery uses one offline public client and a temporary SQLite
store; no external site, browser, or worker process is contacted.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import insert, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.domains import record_company_domain
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.monitoring import _valid_feed_declaration_receipt
from services.company_discovery.public_client import PublicFetchError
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
CROSS_DOMAIN_FEED = "https://feeds.other.example/jobs.json"
LOOKALIKE_FEED = "https://employer.example.attacker.example/jobs.json"
FEED_BODY = json.dumps({
    "version": "https://jsonfeed.org/version/1.1",
    "items": [{
        "id": "admitted-1",
        "title": "Platform Engineer",
        "url": JOB_URL,
        "content_text": "Build Python services.",
    }],
})
JOB_PAGE = (
    '<script type="application/ld+json">' + json.dumps({
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "identifier": {"@type": "PropertyValue", "value": "admitted-1"},
        "title": "Platform Engineer",
        "url": JOB_URL,
        "hiringOrganization": {
            "@type": "Organization",
            "name": "Employer Example",
            "url": HOMEPAGE,
        },
        "potentialAction": {
            "@type": "ApplyAction",
            "target": f"{ORIGIN}/apply/admitted-1",
        },
    }) + "</script>"
)


def _verified_company_store(tmp_path, name):
    store = _fixture_store(tmp_path, name, mode="PERSONAL")
    company_id = identity("company", "employer-example")
    with store.engine.begin() as connection:
        connection.execute(insert(m.companies).values(
            id=company_id,
            name="Employer Example",
            domain="employer.example",
        ))
    record_company_domain(
        store,
        company_id,
        "employer.example",
        "VERIFIED_EXISTING_DOMAIN",
        ["synthetic:verified-domain"],
    )
    return store, company_id


def _unexpected_documentation_spy():
    fetched = []

    def fetch_documentation(url, _check):
        fetched.append(url)
        return SimpleNamespace(
            url=url,
            text="<html>unexpected documentation fetch</html>",
        )

    return fetched, fetch_documentation


def test_company_declared_feed_provenance_survives_reopen_and_api_readback(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    fetched_documentation, fetch_documentation = _unexpected_documentation_spy()
    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        fetch_documentation,
    )
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" '
            'title="Jobs feed" href="/jobs.json">'
            "<h1>Employer Example Careers</h1>"
        ),
        FEED_URL: FEED_BODY,
        JOB_URL: JOB_PAGE,
    }
    client = _OfflinePublicClient(
        pages,
        media_types={
            HOMEPAGE: "text/html; charset=utf-8",
            CAREERS: "text/html; charset=utf-8",
            FEED_URL: "application/feed+json; charset=utf-8",
            JOB_URL: "text/html; charset=utf-8",
        },
    )
    store, company_id = _verified_company_store(
        tmp_path, "declared-feed-provenance.db",
    )
    database_url = str(store.engine.url)
    try:
        result = discover_company_source(
            store,
            {
                "company_name": "Employer Example",
                "company_website": HOMEPAGE,
            },
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "json_feed"
        assert result["endpoint"] == FEED_URL
        assert result["jobs_imported"] == 1
        assert result["company"]["company_id"] == company_id
        assert client.requests[:3] == [HOMEPAGE, CAREERS, FEED_URL]
        assert all(url.startswith(ORIGIN + "/") for url in client.requests)
        assert fetched_documentation == []
    finally:
        store.engine.dispose()

    expected_declaration = {
        "page_url": CAREERS,
        "media_type": "application/feed+json",
        "basis": "EXPLICIT_JSON_FEED",
        "endpoint_documentation_verified": False,
        "same_origin_declaration_verified": True,
        "external_documentation_verified": False,
        "external_documentation_url": None,
        "verification": {
            "status": "COMPANY_DECLARED",
            "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "observed_media_type": "JSON_FEED",
            "observed_format": "JSON_FEED",
            "reasons": ["EXTERNAL_DOCUMENTATION_UNVERIFIED"],
        },
    }
    assert _valid_feed_declaration_receipt(expected_declaration) is True

    reopened = Store(database_url)
    try:
        with reopened.engine.connect() as connection:
            source_row = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == company_id,
            )).mappings().one())
            audit_row = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).mappings().one()
        assert source_row["provider"] == "json_feed"
        assert source_row["collection_strategy"] == "PUBLIC_JSON"
        assert source_row["endpoint"] == FEED_URL
        assert source_row["public_api_url"] == FEED_URL
        assert source_row["feed_url"] is None
        assert audit_row["payload"]["discovery_method"] == (
            "SAME_ORIGIN_MACHINE_READABLE_FEED"
        )
        assert audit_row["payload"]["endpoint"] == FEED_URL
        assert audit_row["payload"]["feed_declaration"] == expected_declaration

        source, = list_company_source_view(
            reopened, PROFILE["id"], company_id=company_id,
        )
        assert (
            source["provider"],
            source["tenant"],
            source["collection_strategy"],
        ) == ("json_feed", company_id, "PUBLIC_JSON")
        assert (
            source["career_url"],
            source["status"],
            source["jobs_found"],
        ) == (CAREERS, "ENABLED", 1)
        discovery, = [
            event["details"] for event in source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        assert discovery["endpoint"] == FEED_URL
        assert discovery["feed_declaration"] == expected_declaration
        assert _valid_feed_declaration_receipt(
            discovery["feed_declaration"],
        ) is True

        app = create_app(
            reopened,
            "http://127.0.0.1:8090",
            tmp_path,
            operation_mode="PERSONAL",
        )
        with TestClient(app) as api:
            response = api.get(
                "/company-sources/view",
                params={"profile_id": PROFILE["id"]},
            )
            assert response.status_code == 200, response.text
            api_source, = response.json()["company_sources"]
        api_discovery, = [
            event["details"] for event in api_source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        assert api_discovery["feed_declaration"] == expected_declaration
        assert _valid_feed_declaration_receipt(
            api_discovery["feed_declaration"],
        ) is True
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize(
    "cross_domain_feed",
    [CROSS_DOMAIN_FEED, LOOKALIKE_FEED],
    ids=["other-host", "lookalike-host"],
)
def test_cross_domain_machine_readable_feed_is_refused_without_source_or_jobs(
    tmp_path, monkeypatch, cross_domain_feed,
):
    _forbid_browser(monkeypatch)
    fetched_documentation, fetch_documentation = _unexpected_documentation_spy()
    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        fetch_documentation,
    )
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" '
            f'title="Jobs feed" href="{cross_domain_feed}">'
            "<h1>Employer Example Careers</h1>"
        ),
    }
    client = _OfflinePublicClient(
        pages,
        media_types={
            HOMEPAGE: "text/html; charset=utf-8",
            CAREERS: "text/html; charset=utf-8",
        },
    )
    store, company_id = _verified_company_store(
        tmp_path, "cross-domain-feed-refusal.db",
    )
    try:
        with pytest.raises(PublicFetchError) as raised:
            discover_company_source(
                store,
                {
                    "company_name": "Employer Example",
                    "company_website": HOMEPAGE,
                },
                client,
                profile_id=PROFILE["id"],
            )
        assert raised.value.code == "COMPANY_ATS_REVIEW_REQUIRED"
        assert client.requests[:2] == [HOMEPAGE, CAREERS]
        assert cross_domain_feed not in client.requests
        assert all(url.startswith(ORIGIN + "/") for url in client.requests)
        assert fetched_documentation == []
        assert store.count("company_job_sources") == 0
        assert store.count("canonical_jobs") == 0
        with store.engine.connect() as connection:
            actions = list(connection.execute(select(m.audit.c.action).where(
                m.audit.c.action.in_((
                    "COMPANY_SOURCE_DISCOVERED",
                    "COMPANY_SOURCE_ENROLLED",
                )),
            )).scalars())
        assert actions == []
    finally:
        store.engine.dispose()
