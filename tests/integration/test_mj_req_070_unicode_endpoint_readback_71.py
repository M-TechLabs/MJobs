"""MJ-REQ-070 (#71): Unicode path endpoint proof and evidence readback.

All employer, feed, documentation and job pages are synthetic offline fixtures.
No external site, provider, browser or worker process is contacted.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import insert

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.domains import record_company_domain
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
FEED_URL = f"{ORIGIN}/jobs/%C3%BCber.json"
JOB_URL = f"{ORIGIN}/jobs/unicode-path-1"
DOCS_URL = "https://developers.greenhouse.io/job-board.html"
FEED_BODY = json.dumps({
    "version": "https://jsonfeed.org/version/1.1",
    "items": [{
        "id": "unicode-path-1",
        "title": "Platform Engineer",
        "url": JOB_URL,
        "content_text": "Build Python services.",
    }],
})
JOB_PAGE = (
    "<html><body><h1>Platform Engineer</h1>"
    "<p>Build Python services.</p></body></html>"
)


def test_ordinary_discovery_verifies_unicode_path_feed_and_reads_back(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    fetched_docs = []

    def fetch_documentation(url, _check):
        fetched_docs.append(url)
        return SimpleNamespace(
            url=url,
            text=(
                "<p>Public feed endpoint: "
                f"{FEED_URL}\u3002</p>"
            ),
        )

    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        fetch_documentation,
    )
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" '
            'title="Jobs feed" href="/jobs/\u00fcber.json">'
            f'<link rel="documentation" href="{DOCS_URL}">'
            "<h1>Employer Example Careers</h1>"
        ),
        FEED_URL: FEED_BODY,
        JOB_URL: JOB_PAGE,
    }
    client = _OfflinePublicClient(
        pages,
        media_types={FEED_URL: "application/feed+json; charset=utf-8"},
    )
    store = _fixture_store(
        tmp_path, "unicode-endpoint-readback.db", mode="PERSONAL",
    )
    database_url = str(store.engine.url)
    company_id = identity("company", "employer-example")
    try:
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
            ["synthetic:unicode-path-domain"],
        )
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "json_feed"
        assert result["endpoint"] == FEED_URL
        assert result["careers_url"] == CAREERS
        assert result["jobs_imported"] == 1
        assert fetched_docs == [DOCS_URL]
        assert client.requests[:3] == [HOMEPAGE, CAREERS, FEED_URL]
        assert all(request.startswith(ORIGIN + "/") for request in client.requests)
    finally:
        store.engine.dispose()

    reopened = Store(database_url)
    try:
        source, = list_company_source_view(
            reopened, PROFILE["id"], company_id=company_id,
        )
        assert (source["provider"], source["tenant"], source["collection_strategy"]) == (
            "json_feed", company_id, "PUBLIC_JSON",
        )
        assert (source["career_url"], source["status"]) == (CAREERS, "ENABLED")
        assert source["jobs_found"] == 1
        discovery, = [
            event["details"] for event in source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        assert discovery["endpoint"] == FEED_URL
        declaration = discovery["feed_declaration"]
        assert declaration["page_url"] == CAREERS
        assert declaration["external_documentation_url"] == DOCS_URL
        assert declaration["endpoint_documentation_verified"] is True
        assert declaration["same_origin_declaration_verified"] is True
        assert declaration["external_documentation_verified"] is True
        assert declaration["verification"]["status"] == "VERIFIED"
        assert declaration["verification"]["precedence_tier"] == (
            "DOCUMENTED_PUBLIC_FEED"
        )
        assert declaration["verification"]["precedence_order"] == 2
        assert declaration["verification"][
            "external_documentation_redirect_chain"] == [DOCS_URL, DOCS_URL]
        assert _valid_feed_declaration_receipt(declaration) is True

        app = create_app(
            reopened, "http://127.0.0.1:8090", tmp_path,
            operation_mode="PERSONAL",
        )
        with TestClient(app) as api_client:
            response = api_client.get(
                "/company-sources/view", params={"profile_id": PROFILE["id"]},
            )
            assert response.status_code == 200, response.text
            api_source, = response.json()["company_sources"]
        api_discovery, = [
            event["details"] for event in api_source["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        ]
        assert api_discovery["endpoint"] == FEED_URL
        assert api_discovery["feed_declaration"] == declaration
    finally:
        reopened.engine.dispose()
