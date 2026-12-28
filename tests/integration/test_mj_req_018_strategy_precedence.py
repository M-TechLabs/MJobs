"""MJ-REQ-018 (#19): source collection strategy precedence and no-browser proof.

Exercises normal ``collect_source`` and ``discover_company_source`` paths using
only temporary SQLite stores, strict offline mock transports, and fail-closed
browser construction guards.
"""
from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx
import pytest
from sqlalchemy import delete, insert, select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity
import services.company_discovery.flywheel as flywheel_module
from services.company_discovery.domains import record_company_domain
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import HTTPStatusError, PublicCompanyClient
from services.company_discovery.sources import (
    list_company_job_sources,
    upsert_company_job_source,
)
from services.discovery.sources.collect import (
    SourceCollectionContractError,
    collect_source,
    configure_source,
)
from services.discovery.sources.contract import (
    CollectionStrategy,
    SourceCapabilities,
    SourceCapability,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.strategy_decision import decide_source_collection
from tests.integration.test_greenhouse import RAW as GREENHOUSE_RAW
from tests.integration.test_spine import PROFILE
from tests.unit.test_company_ats_provider_contracts import SYNTHETIC_ATS_CASES
from tests.unit.test_source_adapter_contract_sustain_223 import FIXTURES
from tests.unit.test_lever_source import posting as LEVER_RAW
from workers.dispatch import enqueue_operation


def _fixture_store(tmp_path, name: str, *, mode: str = "FIXTURE") -> Store:
    store = Store(f"sqlite:///{(tmp_path / name).as_posix()}")
    store.migrate()
    store.bind_workspace_mode(mode)
    store.save_profile(PROFILE)
    return store


def _forbid_browser(monkeypatch):
    def _fail(*_args, **_kwargs):
        raise AssertionError("BrowserCollection must not be constructed for clean structured endpoints")

    monkeypatch.setattr("services.discovery.sources.browser.BrowserCollection", _fail)
    monkeypatch.setattr("services.discovery.sources.registry._browser_factory", _fail)
    monkeypatch.setattr("services.discovery.sources.browser_runtime.bounded_playwright", _fail)
    monkeypatch.setattr("services.applications.form_ocr.recognize_source_image", _fail)


def _structured_transport(provider: str, *, tenant: str = "example") -> httpx.MockTransport:
    def _respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.scheme == "https"
        if provider == "greenhouse":
            row = deepcopy(GREENHOUSE_RAW)
            row.update(
                id=1801,
                title="Platform Engineer",
                absolute_url=f"https://boards.greenhouse.io/{tenant}/jobs/1801",
            )
            return httpx.Response(200, json={"jobs": [row]})
        if provider == "wwr":
            root = ElementTree.Element("rss", version="2.0")
            channel = ElementTree.SubElement(root, "channel")
            item = ElementTree.fromstring(FIXTURES["wwr"]["rss"]).find("./channel/item")
            assert item is not None
            item.find("description").text = "<p>Build Python services with SQL.</p>"
            for tag in ("guid", "link"):
                item.find(tag).text = "https://weworkremotely.com/remote-jobs/example-python-engineer-1801"
            channel.append(item)
            return httpx.Response(
                200,
                content=ElementTree.tostring(root),
                headers={"content-type": "application/rss+xml"},
            )
        if provider == "remotive":
            row = deepcopy(FIXTURES["remotive"]["raw"])
            row.update(
                id=1801,
                url="https://remotive.com/remote-jobs/software-dev/python-engineer-1801",
                description="<p>Build Python services with SQL.</p>",
            )
            return httpx.Response(200, json={"jobs": [row]})
        raise AssertionError(f"unexpected provider {provider!r}")

    return httpx.MockTransport(_respond)


@pytest.mark.parametrize(
    ("provider", "tenant", "expected_strategy"),
    [
        ("greenhouse", "example", CollectionStrategy.API),
        ("wwr", "default", CollectionStrategy.FEED),
        ("remotive", "default", CollectionStrategy.PUBLIC_JSON),
    ],
)
def test_structured_collection_path_completes_without_browser_construction(
    tmp_path, monkeypatch, provider, tenant, expected_strategy
):
    _forbid_browser(monkeypatch)
    store = _fixture_store(tmp_path, f"collect-{provider}.db")
    try:
        source_id = configure_source(store, tenant, provider=provider)
        result = collect_source(
            store,
            source_id,
            "fixture",
            refresh_matches=False,
            transport=_structured_transport(provider),
        )
        assert (result["jobs_seen"], result["rejected"]) == (1, 0)
        assert store.count("canonical_jobs") == 1
        assert store.count("job_postings") == 1
        with store.engine.connect() as connection:
            policy = connection.execute(
                select(m.job_sources).where(m.job_sources.c.id == source_id)
            ).mappings().one()
            observation = connection.execute(
                select(m.source_quality_observations)
            ).mappings().one()
        assert policy["strategy"] == expected_strategy.value
        assert policy["health_status"] == "HEALTHY"
        assert observation["available"] is True
        assert observation["accepted"] == 1
    finally:
        store.engine.dispose()


def test_browser_strategy_requires_browser_contract_unlike_structured_endpoints(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({"example": "https://employer.example"}),
    )
    store = _fixture_store(tmp_path, "collect-browser-contract.db")
    try:
        source_id = configure_source(store, "example", provider="browser")
        with pytest.raises(SourceCollectionContractError) as raised:
            collect_source(store, source_id, "fixture", refresh_matches=False)
        assert raised.value.stop_reason == "PAGE_BUDGET_REQUIRED"
        assert store.count("job_postings") == 0
    finally:
        store.engine.dispose()


class _OfflinePublicClient(PublicCompanyClient):
    fixture_only = False
    bounded_redirects = True

    def __init__(self, pages: dict[str, str], statuses: dict[str, int] | None = None,
                 media_types: dict[str, str] | None = None):
        self.pages = pages
        self.statuses = dict(statuses or {})
        self.media_types = dict(media_types or {})
        self.requests: list[str] = []

    def allowed(self, url: str) -> bool:
        parsed = urlsplit(url)
        return (parsed.scheme, parsed.netloc) == ("https", "employer.example")

    def get(self, url: str):
        self.requests.append(url)
        if url in self.statuses:
            raise HTTPStatusError(self.statuses[url], final_url=url)
        if url not in self.pages:
            raise HTTPStatusError(404, final_url=url)
        headers = ({"content-type": self.media_types[url]}
                   if url in self.media_types else None)
        return SimpleNamespace(url=url, text=self.pages[url], headers=headers)


def _seed_discovery_request(
    store, *, company_id, source, origin, profile_id=PROFILE["id"],
    profile_version=None, request_company_id=None,
):
    request_id = identity("company-discovery-request", company_id, source["id"])
    timestamp = "2026-12-12T00:00:00Z"
    if profile_version is None:
        profile_version = store.profile(profile_id)["version"]
    request_company_id = request_company_id or company_id
    job_id = identity("seed-job", request_id)
    posting_id = identity("seed-posting", request_id)
    snapshot_id = identity("seed-posting-snapshot", request_id)
    observation_id = identity("seed-observation", request_id)
    candidate_id = identity("seed-candidate", request_id)
    with store.engine.begin() as connection:
        connection.execute(insert(m.jobs).values(
            id=job_id,
            company_id=company_id,
            requisition="seed-role",
            title="Seed Role",
            description="Synthetic request fixture role.",
            skills=[],
            location="Remote",
            remote_type="REMOTE",
            attributes={
                "source_resolution": {"selected_candidate_id": candidate_id},
            },
        ))
        connection.execute(insert(m.postings).values(
            id=posting_id,
            job_id=job_id,
            source=source["provider"],
            source_job_id="seed-role",
            source_url=source["endpoint"],
            application_url=f"{origin}/jobs/seed-role",
            raw={},
            fetched_at=timestamp,
        ))
        connection.execute(insert(m.posting_snapshots).values(
            id=snapshot_id,
            posting_id=posting_id,
            raw={},
            sha256="a" * 64,
            retrieved_at=timestamp,
        ))
        connection.execute(insert(m.source_quality_observations).values(
            id=observation_id,
            company_source_id=source["id"],
            source_endpoint=source["endpoint"],
            observed_at=timestamp,
            succeeded=True,
            available=True,
        ))
        connection.execute(insert(m.posting_value_candidates).values(
            id=candidate_id,
            posting_id=posting_id,
            posting_snapshot_id=snapshot_id,
            company_source_id=source["id"],
            quality_observation_id=observation_id,
            observed_at=timestamp,
            normalized={
                "attributes": {"source_endpoint": source["endpoint"]},
            },
            application_url=f"{origin}/jobs/seed-role",
        ))
        connection.execute(insert(m.company_discovery_requests).values(
            id=request_id,
            company_id=request_company_id,
            company_source_id=source["id"],
            candidate_id=candidate_id,
            trigger_job_id=job_id,
            profile_id=profile_id,
            profile_version=profile_version,
            reasons=["HIGH_MATCH_JOB"],
            highest_match_score=95,
            created_at=timestamp,
            last_seen_at=timestamp,
            state="QUEUED",
            revision=2,
            selected_website=f"{origin}/",
            authorization="USER_CONFIRMED_DOMAIN",
            domain_evidence=[],
            source_snapshot={
                key: source[key]
                for key in ("company_id", "provider", "tenant", "endpoint",
                            "collector_source_id")
            },
            operation_id=None,
        ))
    return request_id


def _record_migration_approval(
    store, old_id, new_id, *, timestamp, profile_id=None,
    profile_version=None,
):
    with store.engine.begin() as connection:
        connection.execute(insert(m.audit).values(
            id=identity("migration-approval", old_id, new_id, timestamp),
            entity_id=old_id,
            action="COMPANY_SOURCE_MIGRATION_APPROVED",
            payload={
                "company_source_id": old_id,
                "replacement_source_id": new_id,
                "profile_id": profile_id,
                "profile_version": profile_version,
                "approved_at": timestamp,
            },
            timestamp=timestamp,
        ))


@pytest.mark.parametrize("feed_page", [
    "same-page", "homepage", "earlier-career-page", "no-qualifying-board",
])
def test_discovery_prefers_official_ats_api_over_advertised_feeds_without_browser(
    tmp_path, monkeypatch, feed_page
):
    _forbid_browser(monkeypatch)
    store = _fixture_store(tmp_path, "discover-api-precedence.db", mode="PERSONAL")
    origin = "https://employer.example"
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        homepage, careers, earlier_careers = f"{origin}/", f"{origin}/careers", f"{origin}/jobs"
        feeds = (
            '<link rel="alternate" type="application/feed+json" title="Jobs" href="/jobs.json">'
            '<link rel="alternate" type="application/rss+xml" title="Jobs" href="/jobs.xml">'
        )
        pages = {
            homepage: '<a href="/careers">Careers</a>',
            careers: '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex"></script>',
            # Serve a valid competing endpoint so a priority regression enrolls
            # the wrong source rather than passing because the feed is unavailable.
            f"{origin}/jobs.json": json.dumps({
                "version": "https://jsonfeed.org/version/1.1",
                "items": [{"id": "feed-1", "title": "Feed Engineer",
                           "url": f"{origin}/posting/1", "content_text": "Python role"}],
            }),
            f"{origin}/posting/1": "<h1>Feed Engineer</h1>",
        }
        expected_requests = [homepage, careers]
        if feed_page == "same-page":
            pages[careers] += feeds
        elif feed_page == "homepage":
            pages[homepage] += feeds
        elif feed_page in {"earlier-career-page", "no-qualifying-board"}:
            pages[homepage] = '<a href="/jobs">Jobs</a>' + pages[homepage]
            pages[earlier_careers] = feeds
            expected_requests.insert(1, earlier_careers)
        statuses = {}
        if feed_page == "no-qualifying-board":
            statuses[careers] = 404
            expected_requests.extend([
                f"{origin}/jobs.xml", f"{origin}/jobs.json", f"{origin}/posting/1",
            ])
        client = _OfflinePublicClient(pages, statuses=statuses)
        real_collect = collect_source

        def _offline_collect(s, sid, pid, pv=None, *, check=None, transport=None, **kwargs):
            return real_collect(
                s,
                sid,
                pid,
                pv,
                check=check,
                transport=transport or _structured_transport("greenhouse", tenant="employerex"),
                **kwargs,
            )

        monkeypatch.setattr("services.discovery.sources.collect.collect_source", _offline_collect)
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client,
            profile_id=PROFILE["id"],
        )
        provider, strategy = (("json_feed", "PUBLIC_JSON") if feed_page == "no-qualifying-board"
                              else ("greenhouse", "API"))
        sources = list_company_job_sources(store, result["company"]["company_id"])
        assert len(sources) == 1
        assert result["provider"] == sources[0]["provider"] == provider
        assert sources[0]["collection_strategy"] == strategy
        assert store.count("job_postings") == 1
        assert client.requests == expected_requests
    finally:
        store.engine.dispose()


def test_ordinary_discovery_reconciles_saved_browser_fallback_for_official_api(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({"employer-example": origin}),
    )
    fallback = {
        "available": True,
        "tenant": "employer-example",
        "origin": origin,
        "reason": "BROWSER_ORIGIN_CONFIGURED",
    }
    previous = decide_source_collection([], browser_fallback=fallback)
    assert previous["selected_from"] == "BROWSER_FALLBACK"
    store = _fixture_store(tmp_path, "discover-api-reconciliation.db", mode="PERSONAL")
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(s, sid, pid, pv=None, *, check=None, transport=None, **kwargs):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr("services.discovery.sources.collect.collect_source", _offline_collect)
        calls = []
        real_reconcile = flywheel_module.reconcile_source_collection

        def _spy_reconcile(previous_decision, candidates=(), *, browser_fallback=None):
            calls.append(previous_decision)
            return real_reconcile(
                previous_decision, candidates, browser_fallback=browser_fallback,
            )

        monkeypatch.setattr(
            flywheel_module, "reconcile_source_collection", _spy_reconcile,
        )
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client,
            profile_id=PROFILE["id"],
            previous_decision=previous,
        )
        assert calls == [previous]
        assert result["provider"] == "greenhouse"
        assert result["endpoint"] == (
            "https://boards-api.greenhouse.io/v1/boards/employerex/jobs"
        )
        sources = list_company_job_sources(store, result["company"]["company_id"])
        assert [(row["provider"], row["collection_strategy"]) for row in sources] == [
            ("greenhouse", "API"),
        ]
        decision = result["strategy_decision"]
        assert decision["selected"] == {
            "strategy": "API",
            "precedence_tier": "DOCUMENTED_OFFICIAL_API",
            "precedence_order": 1,
            "documented": True,
        }
        assert decision["selected_from"] == "CANDIDATE"
        assert decision["browser_fallback"] == {
            "configured": True,
            "eligible": False,
            "selected": False,
            "reason": "STRUCTURED_ENDPOINT_PRESENT",
        }
        reconciliation = result["strategy_reconciliation"]
        assert reconciliation["previous_selected_from"] == "BROWSER_FALLBACK"
        assert reconciliation["previous_selected"]["strategy"] == "BROWSER"
        assert reconciliation["routing_preserved"] is False
        assert reconciliation["obsolete_fallback_metadata_cleared"] is True
        assert reconciliation["cleanup_reason"] == "DOCUMENTED_OFFICIAL_API_SELECTED"
        assert reconciliation["malformed_candidates_unselected"] is False
    finally:
        store.engine.dispose()


def test_worker_reopen_recovers_prior_selection_from_operation_metadata(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({"employer-example": origin}),
    )
    store = _fixture_store(
        tmp_path, "discover-restart-readback.db", mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        prior = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="browser",
            tenant_identifier="employer-example",
            career_url=f"{origin}/careers",
            search_url=f"{origin}/careers",
            collection_strategy="BROWSER",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        snapshot = {
            "company_id": company_id,
            "provider": "browser",
            "tenant": "employer-example",
            "endpoint": prior["endpoint"],
            "career_url": prior["career_url"],
            "collection_strategy": "BROWSER",
            "collector_source_id": prior["collector_source_id"],
        }
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "KNOWN_SOURCE_BROKEN",
                "profile_id": PROFILE["id"],
                "monitoring_source_id": prior["id"],
                "monitoring_snapshot": snapshot,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(s, sid, pid, pv=None, *, check=None, transport=None, **kwargs):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr("services.discovery.sources.collect.collect_source", _offline_collect)
        result = discover_company_source(
            reopened,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        decision = result["strategy_decision"]
        assert decision["selected"] == {
            "strategy": "API",
            "precedence_tier": "DOCUMENTED_OFFICIAL_API",
            "precedence_order": 1,
            "documented": True,
        }
        reconciliation = result["strategy_reconciliation"]
        assert reconciliation["previous_selected"]["strategy"] == "BROWSER"
        assert reconciliation["previous_selected_from"] == "CANDIDATE"
        assert reconciliation["previous_selection_superseded"] is True
        assert reconciliation["superseding_selection"] == decision["selected"]
        assert reconciliation["obsolete_fallback_metadata_cleared"] is True
        assert reconciliation["cleanup_reason"] == "DOCUMENTED_OFFICIAL_API_SELECTED"
        assert reconciliation["malformed_candidates_unselected"] is False
        sources = list_company_job_sources(reopened, company_id)
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources
        )
    finally:
        reopened.engine.dispose()


def test_worker_reopen_rejects_outdated_source_metadata_for_live_source(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({"employer-example": origin}),
    )
    store = _fixture_store(
        tmp_path, "discover-restart-outdated.db", mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        stale = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="browser",
            tenant_identifier="employer-example",
            career_url=f"{origin}/careers",
            search_url=f"{origin}/careers",
            collection_strategy="BROWSER",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        stale_snapshot = {
            "company_id": company_id,
            "provider": "browser",
            "tenant": "employer-example",
            "endpoint": stale["endpoint"],
            "career_url": stale["career_url"],
            "collection_strategy": "BROWSER",
            "collector_source_id": stale["collector_source_id"],
        }
        with store.engine.begin() as connection:
            connection.execute(delete(m.company_sources).where(
                m.company_sources.c.id == stale["id"],
            ))
        live = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            public_api_url=f"{origin}/jobs.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "KNOWN_SOURCE_BROKEN",
                "profile_id": PROFILE["id"],
                "monitoring_source_id": live["id"],
                "monitoring_snapshot": stale_snapshot,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(s, sid, pid, pv=None, *, check=None, transport=None, **kwargs):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr("services.discovery.sources.collect.collect_source", _offline_collect)
        result = discover_company_source(
            reopened,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        assert "strategy_reconciliation" not in result
        assert "strategy_decision" not in result
        sources = {
            row["id"]: row for row in list_company_job_sources(reopened, company_id)
        }
        assert live["id"] in sources
        assert sources[live["id"]]["collection_strategy"] == "PUBLIC_JSON"
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources.values()
        )
    finally:
        reopened.engine.dispose()


def test_worker_reopen_prefers_request_route_over_stale_monitoring_snapshot(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, "discover-request-monitoring-disagree.db", mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        stale_snapshot = {
            "company_id": company_id,
            "provider": "browser",
            "tenant": "employer-example",
            "endpoint": f"{origin}/careers",
            "career_url": f"{origin}/careers",
            "collection_strategy": "BROWSER",
            "collector_source_id": None,
        }
        live = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            public_api_url=f"{origin}/jobs.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=live, origin=origin,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "KNOWN_SOURCE_BROKEN",
                "profile_id": PROFILE["id"],
                "monitoring_source_id": live["id"],
                "monitoring_snapshot": stale_snapshot,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()

    pages = {
        f"{origin}/": '<a href="/careers">Careers</a>',
        f"{origin}/careers": (
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
            "</script>"
        ),
    }

    def run_discovery(*, reset_cooldown=False):
        reopened = Store(url)
        reopened.bind_workspace_mode("PERSONAL")
        try:
            if reset_cooldown:
                with reopened.engine.begin() as connection:
                    connection.execute(
                        update(m.job_sources).values(last_attempt=None),
                    )
            real_collect = collect_source

            def _offline_collect(
                s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
            ):
                return real_collect(
                    s, sid, pid, pv,
                    check=check,
                    transport=transport or _structured_transport(
                        "greenhouse", tenant="employerex",
                    ),
                    **kwargs,
                )

            monkeypatch.setattr(
                "services.discovery.sources.collect.collect_source",
                _offline_collect,
            )
            result = discover_company_source(
                reopened,
                {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                _OfflinePublicClient(pages),
                profile_id=PROFILE["id"],
                operation_id=operation_id,
            )
            sources = {
                row["id"]: row
                for row in list_company_job_sources(reopened, company_id)
            }
            return result, sources
        finally:
            reopened.engine.dispose()

    result, sources = run_discovery()
    assert result["provider"] == "greenhouse"
    decision = result["strategy_decision"]
    assert decision["selected"] == {
        "strategy": "API",
        "precedence_tier": "DOCUMENTED_OFFICIAL_API",
        "precedence_order": 1,
        "documented": True,
    }
    reconciliation = result["strategy_reconciliation"]
    assert reconciliation["previous_selected"] == {
        "strategy": "PUBLIC_JSON",
        "precedence_tier": "PUBLIC_STRUCTURED_JSON",
        "precedence_order": 4,
        "documented": False,
    }
    assert reconciliation["previous_selected_from"] == "CANDIDATE"
    assert reconciliation["previous_selection_superseded"] is True
    assert reconciliation["superseding_selection"] == decision["selected"]
    assert reconciliation["obsolete_fallback_metadata_cleared"] is False
    assert reconciliation["cleanup_reason"] is None
    assert reconciliation["malformed_candidates_unselected"] is False
    assert live["id"] in sources
    assert sources[live["id"]]["collection_strategy"] == "PUBLIC_JSON"
    assert sources[live["id"]]["enabled"] is True
    assert any(
        row["provider"] == "greenhouse"
        and row["collection_strategy"] == "API"
        for row in sources.values()
    )

    replay_result, replay_sources = run_discovery(reset_cooldown=True)
    assert replay_result["provider"] == "greenhouse"
    assert replay_result["strategy_reconciliation"] == reconciliation
    assert set(replay_sources) == set(sources)
    assert replay_sources[live["id"]]["collection_strategy"] == "PUBLIC_JSON"


@pytest.mark.parametrize("obsolete_state", ["disabled", "deleted"])
def test_worker_reopen_uses_approved_replacement_when_snapshots_disagree(
    tmp_path, monkeypatch, obsolete_state,
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, f"discover-approved-replacement-{obsolete_state}.db",
        mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        obsolete = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            feed_url=f"{origin}/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        obsolete_snapshot = {
            "company_id": company_id,
            "provider": "rss",
            "tenant": company_id,
            "endpoint": obsolete["endpoint"],
            "career_url": obsolete["career_url"],
            "collection_strategy": "RSS",
            "collector_source_id": obsolete["collector_source_id"],
        }
        replacement = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            public_api_url=f"{origin}/jobs-v2.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        with store.engine.begin() as connection:
            if obsolete_state == "disabled":
                connection.execute(
                    m.company_sources.update().where(
                        m.company_sources.c.id == obsolete["id"],
                    ).values(enabled=False),
                )
            else:
                connection.execute(delete(m.company_sources).where(
                    m.company_sources.c.id == obsolete["id"],
                ))
            connection.execute(insert(m.audit).values(
                id=identity("migration-approval", obsolete["id"], replacement["id"]),
                entity_id=obsolete["id"],
                action="COMPANY_SOURCE_MIGRATION_APPROVED",
                payload={
                    "company_source_id": obsolete["id"],
                    "replacement_source_id": replacement["id"],
                    "approved_at": "2026-12-12T00:00:01Z",
                },
                timestamp="2026-12-12T00:00:01Z",
            ))
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=replacement, origin=origin,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "KNOWN_SOURCE_BROKEN",
                "profile_id": PROFILE["id"],
                "monitoring_source_id": obsolete["id"],
                "monitoring_snapshot": obsolete_snapshot,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(
            s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
        ):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr(
            "services.discovery.sources.collect.collect_source", _offline_collect,
        )
        result = discover_company_source(
            reopened,
            {
                "company_name": "Employer Example",
                "company_website": f"{origin}/",
            },
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        reconciliation = result["strategy_reconciliation"]
        assert reconciliation["previous_selected"] == {
            "strategy": "PUBLIC_JSON",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "documented": False,
        }
        assert reconciliation["previous_selected_from"] == "CANDIDATE"
        assert reconciliation["previous_selection_superseded"] is True
        assert reconciliation["superseding_selection"] == result["strategy_decision"]["selected"]
        assert reconciliation["obsolete_fallback_metadata_cleared"] is False
        assert reconciliation["cleanup_reason"] is None
        sources = {
            row["id"]: row for row in list_company_job_sources(reopened, company_id)
        }
        assert replacement["id"] in sources
        assert sources[replacement["id"]]["collection_strategy"] == "PUBLIC_JSON"
        assert sources[replacement["id"]]["enabled"] is True
        if obsolete_state == "deleted":
            assert obsolete["id"] not in sources
        else:
            assert sources[obsolete["id"]]["enabled"] is False
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources.values()
        )
    finally:
        reopened.engine.dispose()


def test_worker_reopen_follows_approved_replacement_chain_from_obsolete_request(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    monkeypatch.delenv("MJOBS_BROWSER_COLLECTION_ORIGINS", raising=False)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, "discover-approved-replacement-chain.db", mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        obsolete = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            feed_url=f"{origin}/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        intermediate = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="browser",
            tenant_identifier="employer-example",
            career_url=f"{origin}/careers",
            search_url=f"{origin}/careers",
            collection_strategy="BROWSER",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        final = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            public_api_url=f"{origin}/jobs-v2.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=obsolete, origin=origin,
        )
        with store.engine.begin() as connection:
            connection.execute(
                m.company_sources.update().where(
                    m.company_sources.c.id == obsolete["id"],
                ).values(enabled=False),
            )
        _record_migration_approval(
            store, obsolete["id"], intermediate["id"],
            timestamp="2026-12-12T00:00:01Z",
        )
        _record_migration_approval(
            store, intermediate["id"], final["id"],
            timestamp="2026-12-12T00:00:02Z",
        )
        profile_version = store.profile(PROFILE["id"])["version"]
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "HIGH_MATCH_JOB",
                "profile_id": PROFILE["id"],
                "profile_version": profile_version,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(
            s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
        ):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr(
            "services.discovery.sources.collect.collect_source", _offline_collect,
        )
        result = discover_company_source(
            reopened,
            {
                "company_name": "Employer Example",
                "company_website": f"{origin}/",
            },
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        decision = result["strategy_decision"]
        assert decision["selected"] == {
            "strategy": "API",
            "precedence_tier": "DOCUMENTED_OFFICIAL_API",
            "precedence_order": 1,
            "documented": True,
        }
        assert decision["browser_fallback"] == {
            "configured": False,
            "eligible": False,
            "selected": False,
            "reason": "STRUCTURED_ENDPOINT_PRESENT",
        }
        reconciliation = result["strategy_reconciliation"]
        assert reconciliation["previous_selected"] == {
            "strategy": "PUBLIC_JSON",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "documented": False,
        }
        assert reconciliation["previous_selected_from"] == "CANDIDATE"
        assert reconciliation["previous_selection_superseded"] is True
        assert reconciliation["superseding_selection"] == decision["selected"]
        assert reconciliation["obsolete_fallback_metadata_cleared"] is False
        assert reconciliation["cleanup_reason"] is None
        assert reconciliation["malformed_candidates_unselected"] is False
        sources = {
            row["id"]: row for row in list_company_job_sources(reopened, company_id)
        }
        assert final["id"] in sources
        assert sources[final["id"]]["collection_strategy"] == "PUBLIC_JSON"
        assert sources[final["id"]]["enabled"] is True
        assert sources[obsolete["id"]]["enabled"] is False
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources.values()
        )
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize(
    "divergent_context", ["profile", "profile_version", "company"],
)
def test_worker_reopen_isolates_competing_approved_replacement_alternatives(
    tmp_path, monkeypatch, divergent_context,
):
    _forbid_browser(monkeypatch)
    monkeypatch.delenv("MJOBS_BROWSER_COLLECTION_ORIGINS", raising=False)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, f"discover-approved-alternatives-{divergent_context}.db",
        mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        other_profile = deepcopy(PROFILE)
        other_profile["id"] = "other-profile"
        other_profile["name"] = "Other Profile"
        store.save_profile(other_profile)
        other_company = identity("company", "other-employer")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=other_company,
                name="Other Employer",
                domain="other.example",
            ))
        profile_version = store.profile(PROFILE["id"])["version"]
        other_profile_version = store.profile(other_profile["id"])["version"]
        obsolete = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            feed_url=f"{origin}/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        current = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            public_api_url=f"{origin}/jobs-v2.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        alternate_company = (
            other_company if divergent_context == "company" else company_id
        )
        alternate = upsert_company_job_source(
            store,
            company_id=alternate_company,
            provider="structured_html",
            tenant_identifier=alternate_company,
            career_url=f"{origin}/careers",
            collection_strategy="PUBLIC_HTML",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=obsolete, origin=origin,
        )
        with store.engine.begin() as connection:
            connection.execute(
                m.company_sources.update().where(
                    m.company_sources.c.id == obsolete["id"],
                ).values(enabled=False),
            )
        _record_migration_approval(
            store, obsolete["id"], current["id"],
            timestamp="2026-12-12T00:00:01Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        alternate_profile = PROFILE["id"]
        alternate_version = profile_version
        if divergent_context == "profile":
            alternate_profile = other_profile["id"]
            alternate_version = other_profile_version
        elif divergent_context == "profile_version":
            alternate_version = "0" * 64
        _record_migration_approval(
            store, obsolete["id"], alternate["id"],
            timestamp="2026-12-12T00:00:02Z",
            profile_id=alternate_profile,
            profile_version=alternate_version,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "HIGH_MATCH_JOB",
                "profile_id": PROFILE["id"],
                "profile_version": profile_version,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(
            s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
        ):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr(
            "services.discovery.sources.collect.collect_source", _offline_collect,
        )
        result = discover_company_source(
            reopened,
            {
                "company_name": "Employer Example",
                "company_website": f"{origin}/",
            },
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        decision = result["strategy_decision"]
        assert decision["selected"] == {
            "strategy": "API",
            "precedence_tier": "DOCUMENTED_OFFICIAL_API",
            "precedence_order": 1,
            "documented": True,
        }
        assert decision["browser_fallback"] == {
            "configured": False,
            "eligible": False,
            "selected": False,
            "reason": "STRUCTURED_ENDPOINT_PRESENT",
        }
        reconciliation = result["strategy_reconciliation"]
        assert reconciliation["previous_selected"] == {
            "strategy": "PUBLIC_JSON",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "documented": False,
        }
        assert reconciliation["previous_selected_from"] == "CANDIDATE"
        assert reconciliation["previous_selection_superseded"] is True
        assert reconciliation["superseding_selection"] == decision["selected"]
        assert reconciliation["obsolete_fallback_metadata_cleared"] is False
        assert reconciliation["cleanup_reason"] is None
        assert reconciliation["malformed_candidates_unselected"] is False
        sources = {
            row["id"]: row for row in list_company_job_sources(reopened, company_id)
        }
        assert current["id"] in sources
        assert sources[current["id"]]["collection_strategy"] == "PUBLIC_JSON"
        assert sources[current["id"]]["enabled"] is True
        if divergent_context != "company":
            assert alternate["id"] in sources
            assert sources[alternate["id"]]["collection_strategy"] == "PUBLIC_HTML"
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources.values()
        )
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize("divergent_context", ["profile", "company"])
def test_worker_reopen_stops_approved_chain_at_scoped_current_route(
    tmp_path, monkeypatch, divergent_context,
):
    _forbid_browser(monkeypatch)
    monkeypatch.delenv("MJOBS_BROWSER_COLLECTION_ORIGINS", raising=False)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, f"discover-approved-chain-scope-{divergent_context}.db",
        mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        other_profile = deepcopy(PROFILE)
        other_profile["id"] = "other-profile"
        other_profile["name"] = "Other Profile"
        store.save_profile(other_profile)
        other_company = identity("company", "other-employer")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=other_company,
                name="Other Employer",
                domain="other.example",
            ))
        profile_version = store.profile(PROFILE["id"])["version"]
        other_profile_version = store.profile(other_profile["id"])["version"]
        obsolete = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            feed_url=f"{origin}/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        current = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            public_api_url=f"{origin}/jobs-v2.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        later_company = (
            other_company if divergent_context == "company" else company_id
        )
        later = upsert_company_job_source(
            store,
            company_id=later_company,
            provider="structured_html",
            tenant_identifier=later_company,
            career_url=f"{origin}/careers",
            collection_strategy="PUBLIC_HTML",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=obsolete, origin=origin,
        )
        with store.engine.begin() as connection:
            connection.execute(
                m.company_sources.update().where(
                    m.company_sources.c.id == obsolete["id"],
                ).values(enabled=False),
            )
        _record_migration_approval(
            store, obsolete["id"], current["id"],
            timestamp="2026-12-12T00:00:01Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        later_profile = (
            other_profile["id"] if divergent_context == "profile"
            else PROFILE["id"]
        )
        later_version = (
            other_profile_version if divergent_context == "profile"
            else profile_version
        )
        _record_migration_approval(
            store, current["id"], later["id"],
            timestamp="2026-12-12T00:00:02Z",
            profile_id=later_profile,
            profile_version=later_version,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "HIGH_MATCH_JOB",
                "profile_id": PROFILE["id"],
                "profile_version": profile_version,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(
            s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
        ):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr(
            "services.discovery.sources.collect.collect_source", _offline_collect,
        )
        result = discover_company_source(
            reopened,
            {
                "company_name": "Employer Example",
                "company_website": f"{origin}/",
            },
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        decision = result["strategy_decision"]
        assert decision["browser_fallback"] == {
            "configured": False,
            "eligible": False,
            "selected": False,
            "reason": "STRUCTURED_ENDPOINT_PRESENT",
        }
        reconciliation = result["strategy_reconciliation"]
        assert reconciliation["previous_selected"] == {
            "strategy": "PUBLIC_JSON",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "documented": False,
        }
        assert reconciliation["previous_selected_from"] == "CANDIDATE"
        assert reconciliation["previous_selection_superseded"] is True
        assert reconciliation["obsolete_fallback_metadata_cleared"] is False
        assert reconciliation["cleanup_reason"] is None
        sources = {
            row["id"]: row for row in list_company_job_sources(reopened, company_id)
        }
        assert current["id"] in sources
        assert sources[current["id"]]["collection_strategy"] == "PUBLIC_JSON"
        assert sources[current["id"]]["enabled"] is True
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources.values()
        )
    finally:
        reopened.engine.dispose()


def test_worker_reopen_follows_repeated_approved_replacements_with_scoped_branches(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    monkeypatch.delenv("MJOBS_BROWSER_COLLECTION_ORIGINS", raising=False)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, "discover-approved-replacement-long-chain.db",
        mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        other_profile = deepcopy(PROFILE)
        other_profile["id"] = "other-profile"
        other_profile["name"] = "Other Profile"
        store.save_profile(other_profile)
        other_company = identity("company", "other-employer")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=other_company,
                name="Other Employer",
                domain="other.example",
            ))
        profile_version = store.profile(PROFILE["id"])["version"]
        other_profile_version = store.profile(other_profile["id"])["version"]
        obsolete = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            feed_url=f"{origin}/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        chain = []
        for index in range(1, 8):
            chain.append(upsert_company_job_source(
                store,
                company_id=company_id,
                provider="json_feed",
                tenant_identifier=company_id,
                career_url=f"{origin}/careers/chain-{index}",
                public_api_url=f"{origin}/jobs-chain-{index}.json",
                collection_strategy="PUBLIC_JSON",
                enabled=True,
                discovered_automatically=True,
                confidence=0.88,
            ))
        branch_profile = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="structured_html",
            tenant_identifier="profile-branch",
            career_url=f"{origin}/careers/profile-branch",
            collection_strategy="PUBLIC_HTML",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        branch_version = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="structured_html",
            tenant_identifier="version-branch",
            career_url=f"{origin}/careers/version-branch",
            collection_strategy="PUBLIC_HTML",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        branch_company = upsert_company_job_source(
            store,
            company_id=other_company,
            provider="structured_html",
            tenant_identifier="company-branch",
            career_url=f"{origin}/careers/company-branch",
            collection_strategy="PUBLIC_HTML",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        branch_terminal = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="structured_html",
            tenant_identifier="terminal-branch",
            career_url=f"{origin}/careers/terminal-branch",
            collection_strategy="PUBLIC_HTML",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=obsolete, origin=origin,
        )
        with store.engine.begin() as connection:
            connection.execute(
                m.company_sources.update().where(
                    m.company_sources.c.id == obsolete["id"],
                ).values(enabled=False),
            )
        _record_migration_approval(
            store, obsolete["id"], branch_profile["id"],
            timestamp="2026-12-12T00:00:20Z",
            profile_id=other_profile["id"],
            profile_version=other_profile_version,
        )
        _record_migration_approval(
            store, obsolete["id"], branch_version["id"],
            timestamp="2026-12-12T00:00:19Z",
            profile_id=PROFILE["id"],
            profile_version="0" * 64,
        )
        _record_migration_approval(
            store, obsolete["id"], branch_company["id"],
            timestamp="2026-12-12T00:00:18Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        _record_migration_approval(
            store, obsolete["id"], chain[0]["id"],
            timestamp="2026-12-12T00:00:10Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        for index in range(len(chain) - 1):
            _record_migration_approval(
                store, chain[index]["id"], chain[index + 1]["id"],
                timestamp=f"2026-12-12T00:00:{11 + index:02d}Z",
                profile_id=PROFILE["id"],
                profile_version=profile_version,
            )
        _record_migration_approval(
            store, chain[-1]["id"], branch_terminal["id"],
            timestamp="2026-12-12T00:00:30Z",
            profile_id=other_profile["id"],
            profile_version=other_profile_version,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "HIGH_MATCH_JOB",
                "profile_id": PROFILE["id"],
                "profile_version": profile_version,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(
            s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
        ):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr(
            "services.discovery.sources.collect.collect_source", _offline_collect,
        )
        result = discover_company_source(
            reopened,
            {
                "company_name": "Employer Example",
                "company_website": f"{origin}/",
            },
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        assert client.requests == [f"{origin}/", f"{origin}/careers"]
        decision = result["strategy_decision"]
        assert decision["browser_fallback"] == {
            "configured": False,
            "eligible": False,
            "selected": False,
            "reason": "STRUCTURED_ENDPOINT_PRESENT",
        }
        reconciliation = result["strategy_reconciliation"]
        assert reconciliation["previous_selected"] == {
            "strategy": "PUBLIC_JSON",
            "precedence_tier": "PUBLIC_STRUCTURED_JSON",
            "precedence_order": 4,
            "documented": False,
        }
        assert reconciliation["previous_selected_from"] == "CANDIDATE"
        assert reconciliation["previous_selection_superseded"] is True
        assert reconciliation["obsolete_fallback_metadata_cleared"] is False
        assert reconciliation["cleanup_reason"] is None
        sources = {
            row["id"]: row for row in list_company_job_sources(reopened, company_id)
        }
        assert chain[-1]["id"] in sources
        assert sources[chain[-1]["id"]]["collection_strategy"] == "PUBLIC_JSON"
        assert sources[chain[-1]["id"]]["enabled"] is True
        assert branch_profile["id"] in sources
        assert branch_version["id"] in sources
        assert branch_terminal["id"] in sources
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources.values()
        )
    finally:
        reopened.engine.dispose()


def test_worker_reopen_ranks_active_approved_terminals_by_structured_precedence(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    monkeypatch.delenv("MJOBS_BROWSER_COLLECTION_ORIGINS", raising=False)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, "discover-approved-terminal-precedence.db",
        mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        profile_version = store.profile(PROFILE["id"])["version"]
        obsolete = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            feed_url=f"{origin}/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        intermediate = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers/intermediate",
            public_api_url=f"{origin}/jobs-intermediate.json",
            collection_strategy="PUBLIC_JSON",
            enabled=False,
            discovered_automatically=True,
            confidence=0.88,
        )
        structured = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers/structured",
            public_api_url=f"{origin}/jobs-structured.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        browser_terminal = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="browser",
            tenant_identifier="employer-example",
            career_url=f"{origin}/careers/browser",
            search_url=f"{origin}/careers/browser",
            collection_strategy="BROWSER",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=obsolete, origin=origin,
        )
        with store.engine.begin() as connection:
            connection.execute(
                m.company_sources.update().where(
                    m.company_sources.c.id == obsolete["id"],
                ).values(enabled=False),
            )
        _record_migration_approval(
            store, obsolete["id"], intermediate["id"],
            timestamp="2026-12-12T00:00:01Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        _record_migration_approval(
            store, intermediate["id"], structured["id"],
            timestamp="2026-12-12T00:00:02Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        _record_migration_approval(
            store, intermediate["id"], browser_terminal["id"],
            timestamp="2026-12-12T00:00:03Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "HIGH_MATCH_JOB",
                "profile_id": PROFILE["id"],
                "profile_version": profile_version,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()

    def set_enabled(source_states):
        changed = Store(url)
        changed.bind_workspace_mode("PERSONAL")
        try:
            with changed.engine.begin() as connection:
                for source, enabled in source_states:
                    connection.execute(
                        m.company_sources.update().where(
                            m.company_sources.c.id == source["id"],
                        ).values(enabled=enabled),
                    )
        finally:
            changed.engine.dispose()

    def run_discovery():
        reopened = Store(url)
        reopened.bind_workspace_mode("PERSONAL")
        try:
            with reopened.engine.begin() as connection:
                connection.execute(
                    update(m.job_sources).values(last_attempt=None),
                )
            client = _OfflinePublicClient({
                f"{origin}/": '<a href="/careers">Careers</a>',
                f"{origin}/careers": (
                    '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                    "</script>"
                ),
            })
            real_collect = collect_source

            def _offline_collect(
                s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
            ):
                return real_collect(
                    s, sid, pid, pv,
                    check=check,
                    transport=transport or _structured_transport(
                        "greenhouse", tenant="employerex",
                    ),
                    **kwargs,
                )

            monkeypatch.setattr(
                "services.discovery.sources.collect.collect_source",
                _offline_collect,
            )
            result = discover_company_source(
                reopened,
                {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                client,
                profile_id=PROFILE["id"],
                operation_id=operation_id,
            )
            sources = {
                row["id"]: row
                for row in list_company_job_sources(reopened, company_id)
            }
            return result, sources, list(client.requests)
        finally:
            reopened.engine.dispose()

    structured_result, structured_sources, requests = run_discovery()
    assert structured_result["provider"] == "greenhouse"
    assert requests == [f"{origin}/", f"{origin}/careers"]
    assert structured_sources[structured["id"]]["enabled"] is True
    assert structured_sources[browser_terminal["id"]]["enabled"] is True
    structured_decision = structured_result["strategy_decision"]
    assert structured_decision["browser_fallback"] == {
        "configured": False,
        "eligible": False,
        "selected": False,
        "reason": "STRUCTURED_ENDPOINT_PRESENT",
    }
    structured_reconciliation = structured_result["strategy_reconciliation"]
    assert structured_reconciliation["previous_selected"] == {
        "strategy": "PUBLIC_JSON",
        "precedence_tier": "PUBLIC_STRUCTURED_JSON",
        "precedence_order": 4,
        "documented": False,
    }
    assert structured_reconciliation["previous_selected_from"] == "CANDIDATE"
    assert structured_reconciliation["previous_selection_superseded"] is True
    assert structured_reconciliation["obsolete_fallback_metadata_cleared"] is False
    assert structured_reconciliation["cleanup_reason"] is None

    set_enabled(((structured, False), (browser_terminal, True)))
    fallback_result, fallback_sources, fallback_requests = run_discovery()
    assert fallback_result["provider"] == "greenhouse"
    assert fallback_requests == [f"{origin}/", f"{origin}/careers"]
    assert fallback_sources[structured["id"]]["enabled"] is False
    assert fallback_sources[browser_terminal["id"]]["enabled"] is True
    fallback_decision = fallback_result["strategy_decision"]
    assert fallback_decision["browser_fallback"] == {
        "configured": False,
        "eligible": False,
        "selected": False,
        "reason": "STRUCTURED_ENDPOINT_PRESENT",
    }
    fallback_reconciliation = fallback_result["strategy_reconciliation"]
    assert fallback_reconciliation["previous_selected"] == {
        "strategy": "BROWSER",
        "precedence_tier": "BROWSER_RENDERING",
        "precedence_order": 6,
        "documented": False,
    }
    assert fallback_reconciliation["previous_selected_from"] == "CANDIDATE"
    assert fallback_reconciliation["previous_selection_superseded"] is True
    assert fallback_reconciliation["obsolete_fallback_metadata_cleared"] is True
    assert (
        fallback_reconciliation["cleanup_reason"]
        == "DOCUMENTED_OFFICIAL_API_SELECTED"
    )
    assert "browser_fallback.reason" in fallback_reconciliation["cleared_metadata_fields"]

    set_enabled(((structured, True), (browser_terminal, False)))
    restored_result, restored_sources, restored_requests = run_discovery()
    assert restored_result["provider"] == "greenhouse"
    assert restored_requests == [f"{origin}/", f"{origin}/careers"]
    assert restored_sources[structured["id"]]["enabled"] is True
    assert restored_sources[browser_terminal["id"]]["enabled"] is False
    assert restored_result["strategy_reconciliation"] == structured_reconciliation


def test_worker_reopen_skips_unsupported_approved_terminal_for_usable_feed(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    monkeypatch.delenv("MJOBS_BROWSER_COLLECTION_ORIGINS", raising=False)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, "discover-approved-terminal-unsupported.db",
        mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        profile_version = store.profile(PROFILE["id"])["version"]
        obsolete = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            feed_url=f"{origin}/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        api_terminal = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="greenhouse",
            tenant_identifier="employeerex",
            career_url=f"{origin}/careers/api",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/employeerex/jobs",
            collection_strategy="API",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        feed_terminal = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers/feed",
            public_api_url=f"{origin}/jobs-feed.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=obsolete, origin=origin,
        )
        with store.engine.begin() as connection:
            connection.execute(
                m.company_sources.update().where(
                    m.company_sources.c.id == obsolete["id"],
                ).values(enabled=False),
            )
        _record_migration_approval(
            store, obsolete["id"], api_terminal["id"],
            timestamp="2026-12-12T00:00:01Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        _record_migration_approval(
            store, obsolete["id"], feed_terminal["id"],
            timestamp="2026-12-12T00:00:02Z",
            profile_id=PROFILE["id"],
            profile_version=profile_version,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "HIGH_MATCH_JOB",
                "profile_id": PROFILE["id"],
                "profile_version": profile_version,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()

    def run_discovery():
        reopened = Store(url)
        reopened.bind_workspace_mode("PERSONAL")
        try:
            with reopened.engine.begin() as connection:
                connection.execute(
                    update(m.job_sources).values(last_attempt=None),
                )
            client = _OfflinePublicClient({
                f"{origin}/": '<a href="/careers">Careers</a>',
                f"{origin}/careers": (
                    '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                    "</script>"
                ),
            })
            real_collect = collect_source

            def _offline_collect(
                s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
            ):
                return real_collect(
                    s, sid, pid, pv,
                    check=check,
                    transport=transport or _structured_transport(
                        "greenhouse", tenant="employerex",
                    ),
                    **kwargs,
                )

            monkeypatch.setattr(
                "services.discovery.sources.collect.collect_source",
                _offline_collect,
            )
            result = discover_company_source(
                reopened,
                {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                client,
                profile_id=PROFILE["id"],
                operation_id=operation_id,
            )
            return result, list(client.requests)
        finally:
            reopened.engine.dispose()

    supported_result, requests = run_discovery()
    assert supported_result["provider"] == "greenhouse"
    assert requests == [f"{origin}/", f"{origin}/careers"]
    supported_reconciliation = supported_result["strategy_reconciliation"]
    assert supported_reconciliation["previous_selected"] == {
        "strategy": "API",
        "precedence_tier": "DOCUMENTED_OFFICIAL_API",
        "precedence_order": 1,
        "documented": True,
    }
    assert supported_reconciliation["previous_verified"] is True
    assert supported_reconciliation["routing_preserved"] is True
    assert supported_reconciliation["previous_selection_superseded"] is False

    mutated = Store(url)
    mutated.bind_workspace_mode("PERSONAL")
    try:
        with mutated.engine.begin() as connection:
            connection.execute(
                m.company_sources.update().where(
                    m.company_sources.c.id == api_terminal["id"],
                ).values(provider="unsupported"),
            )
    finally:
        mutated.engine.dispose()

    fallback_result, fallback_requests = run_discovery()
    assert fallback_result["provider"] == "greenhouse"
    assert fallback_requests == [f"{origin}/", f"{origin}/careers"]
    fallback_decision = fallback_result["strategy_decision"]
    assert fallback_decision["browser_fallback"] == {
        "configured": False,
        "eligible": False,
        "selected": False,
        "reason": "STRUCTURED_ENDPOINT_PRESENT",
    }
    fallback_reconciliation = fallback_result["strategy_reconciliation"]
    assert fallback_reconciliation["previous_selected"] == {
        "strategy": "PUBLIC_JSON",
        "precedence_tier": "PUBLIC_STRUCTURED_JSON",
        "precedence_order": 4,
        "documented": False,
    }
    assert fallback_reconciliation["previous_selected_from"] == "CANDIDATE"
    assert fallback_reconciliation["previous_verified"] is False
    assert fallback_reconciliation["routing_preserved"] is False
    assert fallback_reconciliation["previous_selection_superseded"] is True
    assert fallback_reconciliation["superseding_selection"] == fallback_decision["selected"]
    assert fallback_reconciliation["obsolete_fallback_metadata_cleared"] is False
    assert fallback_reconciliation["cleanup_reason"] is None


@pytest.mark.parametrize("mismatch", ["profile", "profile_version", "company"])
def test_worker_reopen_isolates_request_snapshot_by_profile_and_company(
    tmp_path, monkeypatch, mismatch,
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, f"discover-request-isolation-{mismatch}.db", mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        other_profile = deepcopy(PROFILE)
        other_profile["id"] = "other-profile"
        other_profile["name"] = "Other Profile"
        store.save_profile(other_profile)
        profile_version = store.profile(PROFILE["id"])["version"]
        live = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="json_feed",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            public_api_url=f"{origin}/jobs.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_profile_id = PROFILE["id"]
        request_profile_version = profile_version
        request_company_id = company_id
        if mismatch == "profile":
            request_profile_id = other_profile["id"]
            request_profile_version = store.profile(other_profile["id"])["version"]
        elif mismatch == "profile_version":
            request_profile_version = "0" * 64
        else:
            request_company_id = identity("company", "other-employer")
            with store.engine.begin() as connection:
                connection.execute(insert(m.companies).values(
                    id=request_company_id,
                    name="Other Employer",
                    domain="other.example",
                ))
        request_id = _seed_discovery_request(
            store,
            company_id=company_id,
            source=live,
            origin=origin,
            profile_id=request_profile_id,
            profile_version=request_profile_version,
            request_company_id=request_company_id,
        )
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "HIGH_MATCH_JOB",
                "profile_id": PROFILE["id"],
                "profile_version": profile_version,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(
            s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
        ):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr(
            "services.discovery.sources.collect.collect_source", _offline_collect,
        )
        result = discover_company_source(
            reopened,
            {
                "company_name": "Employer Example",
                "company_website": f"{origin}/",
            },
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        assert "strategy_decision" not in result
        assert "strategy_reconciliation" not in result
        sources = {
            row["id"]: row for row in list_company_job_sources(reopened, company_id)
        }
        assert live["id"] in sources
        assert sources[live["id"]]["collection_strategy"] == "PUBLIC_JSON"
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources.values()
        )
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize("broken_kind", ["missing", "cyclic"])
def test_worker_reopen_fails_closed_on_broken_obsolete_approval_metadata(
    tmp_path, monkeypatch, broken_kind,
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    store = _fixture_store(
        tmp_path, f"discover-broken-approval-{broken_kind}.db",
        mode="PERSONAL",
    )
    url = str(store.engine.url)
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        first = upsert_company_job_source(
            store,
            company_id=company_id,
            provider="rss",
            tenant_identifier=company_id,
            career_url=f"{origin}/careers",
            feed_url=f"{origin}/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        request_id = _seed_discovery_request(
            store, company_id=company_id, source=first, origin=origin,
        )
        if broken_kind == "missing":
            _record_migration_approval(
                store, first["id"], "missing-replacement-source",
                timestamp="2026-12-12T00:00:01Z",
            )
        else:
            second = upsert_company_job_source(
                store,
                company_id=company_id,
                provider="json_feed",
                tenant_identifier=company_id,
                career_url=f"{origin}/careers",
                public_api_url=f"{origin}/jobs-v2.json",
                collection_strategy="PUBLIC_JSON",
                enabled=True,
                discovered_automatically=True,
                confidence=0.88,
            )
            _record_migration_approval(
                store, first["id"], second["id"],
                timestamp="2026-12-12T00:00:01Z",
            )
            _record_migration_approval(
                store, second["id"], first["id"],
                timestamp="2026-12-12T00:00:02Z",
            )
        profile_version = store.profile(PROFILE["id"])["version"]
        operation_id = enqueue_operation(
            store,
            "COMPANY_DISCOVER",
            company_id,
            {
                "candidate": {
                    "company_name": "Employer Example",
                    "company_website": f"{origin}/",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "HIGH_MATCH_JOB",
                "profile_id": PROFILE["id"],
                "profile_version": profile_version,
                "discovery_request_id": request_id,
            },
        )
    finally:
        store.engine.dispose()
    reopened = Store(url)
    reopened.bind_workspace_mode("PERSONAL")
    try:
        client = _OfflinePublicClient({
            f"{origin}/": '<a href="/careers">Careers</a>',
            f"{origin}/careers": (
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex">'
                "</script>"
            ),
        })
        real_collect = collect_source

        def _offline_collect(
            s, sid, pid, pv=None, *, check=None, transport=None, **kwargs,
        ):
            return real_collect(
                s, sid, pid, pv,
                check=check,
                transport=transport or _structured_transport(
                    "greenhouse", tenant="employerex",
                ),
                **kwargs,
            )

        monkeypatch.setattr(
            "services.discovery.sources.collect.collect_source", _offline_collect,
        )
        result = discover_company_source(
            reopened,
            {
                "company_name": "Employer Example",
                "company_website": f"{origin}/",
            },
            client,
            profile_id=PROFILE["id"],
            operation_id=operation_id,
        )
        assert result["provider"] == "greenhouse"
        assert "strategy_decision" not in result
        assert "strategy_reconciliation" not in result
        sources = {
            row["id"]: row for row in list_company_job_sources(reopened, company_id)
        }
        assert first["id"] in sources
        assert any(
            row["provider"] == "greenhouse"
            and row["collection_strategy"] == "API"
            for row in sources.values()
        )
    finally:
        reopened.engine.dispose()


_ATS_ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/acme/jobs",
    "lever": "https://api.eu.lever.co/v0/postings/acme",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/acme",
    "recruitee": "https://acme.recruitee.com/api/offers",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/acme/postings",
}


@pytest.mark.parametrize(
    "provider,board_html,tenant,job_payload",
    [pytest.param(*case, id=case[0]) for case in SYNTHETIC_ATS_CASES],
)
def test_qualifying_tenant_collects_from_linked_ats_without_feed_or_browser(
    tmp_path, monkeypatch, provider, board_html, tenant, job_payload,
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    homepage, careers = f"{origin}/", f"{origin}/careers"
    client = _OfflinePublicClient({
        homepage: ('<a href="/careers">Careers</a>'
                   '<link rel="alternate" type="application/feed+json" title="Jobs" href="/jobs.json">'),
        careers: board_html,
    })
    endpoint = _ATS_ENDPOINTS[provider]
    request_url = f"{endpoint}/" if provider == "recruitee" else endpoint
    responses = {request_url: job_payload}
    if provider == "greenhouse":
        responses[endpoint.removesuffix("/jobs")] = {"name": "Acme"}
    if provider == "smartrecruiters":
        responses[f"{endpoint}/{job_payload['id']}"] = job_payload
        responses[endpoint] = {
            "limit": 50, "offset": 0, "totalFound": 1,
            "content": [{key: job_payload[key] for key in ("id", "name", "company")}],
        }
    provider_requests = []

    def respond(request):
        assert request.method == "GET"
        url = str(request.url.copy_with(query=None))
        provider_requests.append(url)
        assert url in responses
        return httpx.Response(200, json=responses[url])

    def offline_collect(*args, **kwargs):
        return collect_source(*args, **kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr("services.discovery.sources.collect.collect_source", offline_collect)
    store = _fixture_store(tmp_path, "qualifying-ats.db", mode="PERSONAL")
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id, name="Employer Example", domain="employer.example"))
        record_company_domain(
            store, company_id, "employer.example", "VERIFIED_EXISTING_DOMAIN",
            ["synthetic:verified-domain"],
        )
        result = discover_company_source(
            store, {"company_name": "Employer Example", "company_website": homepage},
            client, profile_id=PROFILE["id"],
        )
        assert result["jobs_imported"] == store.count("job_postings") == 1
        source, = list_company_job_sources(store, company_id)
        assert (source["provider"], source["tenant"], source["endpoint"]) == (provider, tenant, endpoint)
        assert source["collection_strategy"] == "API"
        assert client.requests == [homepage, careers]
        assert sorted(provider_requests) == sorted(responses)
    finally:
        store.engine.dispose()


def test_discovery_prefers_authoritative_lever_api_over_advertised_feeds_without_browser(
    tmp_path, monkeypatch
):
    """A verified Lever board API outranks same-origin JSON Feed and Atom links."""
    _forbid_browser(monkeypatch)
    store = _fixture_store(tmp_path, "discover-lever-api-precedence.db", mode="PERSONAL")
    origin = "https://employer.example"
    api_requests = []
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        client = _OfflinePublicClient({
            f"{origin}/": '<html><body><a href="/careers">Careers</a></body></html>',
            f"{origin}/careers": (
                "<html><head>"
                '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
                '<link rel="alternate" type="application/atom+xml" href="/jobs.atom">'
                "</head><body>"
                '<a href="https://jobs.lever.co/example">Open jobs</a>'
                "</body></html>"
            ),
        })

        lever_job = LEVER_RAW(1801)

        def _lever_api(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            assert request.url.scheme == "https"
            assert request.url.host == "api.lever.co"
            assert request.url.path == "/v0/postings/example"
            api_requests.append(str(request.url))
            return httpx.Response(200, json=[lever_job], request=request)

        real_collect = collect_source

        def _offline_collect(s, sid, pid, pv=None, *, check=None, transport=None, **kwargs):
            return real_collect(
                s,
                sid,
                pid,
                pv,
                check=check,
                transport=transport or httpx.MockTransport(_lever_api),
                **kwargs,
            )

        monkeypatch.setattr("services.discovery.sources.collect.collect_source", _offline_collect)
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client,
            profile_id=PROFILE["id"],
        )

        assert result["provider"] == "lever"
        assert result["tenant"] == "global:example"
        assert result["endpoint"] == "https://api.lever.co/v0/postings/example"
        sources = list_company_job_sources(store, result["company"]["company_id"])
        assert len(sources) == 1
        assert sources[0]["provider"] == "lever"
        assert sources[0]["tenant"] == "global:example"
        assert sources[0]["endpoint"] == result["endpoint"]
        assert sources[0]["collection_strategy"] == "API"
        assert store.count("job_postings") == 1
        assert api_requests == [
            "https://api.lever.co/v0/postings/example?mode=json&skip=0&limit=100"
        ]
        assert client.requests == [f"{origin}/", f"{origin}/careers"]
    finally:
        store.engine.dispose()


def test_discovery_holds_official_ats_precedence_when_api_is_denied(
    tmp_path, monkeypatch
):
    _forbid_browser(monkeypatch)
    store = _fixture_store(tmp_path, "discover-api-denied-precedence.db", mode="PERSONAL")
    origin = "https://employer.example"
    api_requests = []
    try:
        company_id = identity("company", "employer-example")
        with store.engine.begin() as connection:
            connection.execute(insert(m.companies).values(
                id=company_id,
                name="Employer Example",
                domain="employer.example",
            ))
            connection.execute(insert(m.company_domains).values(
                id=identity("company_domain", company_id, "employer.example"),
                company_id=company_id,
                domain="employer.example",
                confidence=0.99,
                verified=True,
                verification_method="VERIFIED_EXISTING_DOMAIN",
                first_seen_at="2026-12-12T00:00:00Z",
                last_verified_at="2026-12-12T00:00:00Z",
                evidence=["synthetic:verified-domain"],
            ))
        client = _OfflinePublicClient({
            f"{origin}/": '<html><body><a href="/careers">Careers</a></body></html>',
            f"{origin}/careers": (
                "<html><head>"
                '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
                "</head><body>"
                '<script src="https://boards.greenhouse.io/embed/job_board/js?for=employerex"></script>'
                "</body></html>"
            ),
        })

        def _deny_greenhouse_api(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            assert request.url.scheme == "https"
            api_requests.append(str(request.url))
            return httpx.Response(403, request=request)

        real_collect = collect_source

        def _offline_collect(s, sid, pid, pv=None, *, check=None, transport=None, **kwargs):
            return real_collect(
                s,
                sid,
                pid,
                pv,
                check=check,
                transport=transport or httpx.MockTransport(_deny_greenhouse_api),
                **kwargs,
            )

        monkeypatch.setattr("services.discovery.sources.collect.collect_source", _offline_collect)
        with pytest.raises(SourceError) as denied:
            discover_company_source(
                store,
                {"company_name": "Employer Example", "company_website": f"{origin}/"},
                client,
                profile_id=PROFILE["id"],
            )
        assert denied.value.code == "SOURCE_BLOCKED"

        sources = list_company_job_sources(store, company_id)
        assert len(sources) == 1
        assert sources[0]["provider"] == "greenhouse"
        assert sources[0]["collection_strategy"] == "API"
        assert client.requests == [f"{origin}/", f"{origin}/careers"]
        assert api_requests
        assert all(url.startswith("https://boards-api.greenhouse.io/v1/boards/employerex")
                   for url in api_requests)
        assert store.count("job_postings") == 0
    finally:
        store.engine.dispose()


def test_discovery_prefers_public_json_over_atom_and_falls_back_stably_without_browser(
    tmp_path, monkeypatch
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    documentation_url = "https://developers.greenhouse.io/job-board.html"
    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        lambda url, _check: SimpleNamespace(
            url=url,
            text=(f'<a href="{origin}/jobs.json">JSON feed</a>'
                  f'<a href="{origin}/jobs.atom">Atom feed</a>'),
        ),
    )
    careers_html = (
        "<html><head>"
        '<link rel="alternate" type="application/atom+xml" href="/jobs.atom">'
        '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        f'<link rel="documentation" href="{documentation_url}">'
        "</head><body><h1>Careers</h1></body></html>"
    )
    json_body = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [{
            "id": "json-1",
            "title": "Systems Engineer",
            "url": f"{origin}/jobs/json-1",
            "content_text": "Build resilient distributed services.",
        }],
    })
    atom_body = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<title>Employer Example Jobs</title>"
        "<entry>"
        "<id>atom-1</id>"
        "<title>Platform Engineer</title>"
        f'<link rel="alternate" href="{origin}/jobs/atom-1"/>'
        "<summary>Python and SQL infrastructure.</summary>"
        "</entry>"
        "</feed>"
    )
    pages = {
        f"{origin}/": '<html><body><a href="/careers">Careers</a></body></html>',
        f"{origin}/careers": careers_html,
        f"{origin}/jobs.json": json_body,
        f"{origin}/jobs.atom": atom_body,
    }
    media_types = {
        f"{origin}/jobs.json": "application/feed+json; charset=utf-8",
        f"{origin}/jobs.atom": "application/atom+xml; charset=utf-8",
    }

    primary_store = _fixture_store(tmp_path, "discover-json-first.db")
    try:
        primary_client = _OfflinePublicClient(pages, media_types=media_types)
        primary = discover_company_source(
            primary_store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            primary_client,
            profile_id=PROFILE["id"],
        )
        assert primary["endpoint"] == f"{origin}/jobs.json"
        sources = list_company_job_sources(primary_store, primary["company"]["company_id"])
        primary_source = next(row for row in sources if row["endpoint"] == f"{origin}/jobs.json")
        assert primary_source["collection_strategy"] == "PUBLIC_JSON"
        # The exact same-origin declaration and separate documentation proof
        # behind preference survive database reopen.
        reopened = Store(str(primary_store.engine.url))
        try:
            with reopened.engine.connect() as connection:
                audits = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                )).scalars().all()
            feed_audit = next(row for row in audits if row.get("endpoint") == f"{origin}/jobs.json")
            assert feed_audit["feed_declaration"] == {
                "page_url": f"{origin}/careers", "media_type": "application/feed+json",
                "basis": "EXPLICIT_JSON_FEED", "endpoint_documentation_verified": True,
                "same_origin_declaration_verified": True,
                "external_documentation_url": documentation_url,
                "external_documentation_verified": True,
                "verification": {
                    "status": "VERIFIED",
                    "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
                    "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                    "precedence_order": 2,
                    "observed_media_type": "JSON_FEED",
                    "observed_format": "JSON_FEED",
                    "external_documentation_url": documentation_url,
                    "external_documentation_basis": "EXACT_ENDPOINT_REFERENCE",
                    "external_documentation_redirect_chain": [documentation_url, documentation_url],
                    "reasons": [],
                },
            }
        finally:
            reopened.engine.dispose()
        assert primary_client.requests == [
            f"{origin}/",
            f"{origin}/careers",
            f"{origin}/jobs.json",
            f"{origin}/jobs/json-1",
            f"{origin}/jobs.atom",
            f"{origin}/jobs/atom-1",
        ]
    finally:
        primary_store.engine.dispose()

    fallback_store = _fixture_store(tmp_path, "discover-atom-fallback.db")
    try:
        fallback_client = _OfflinePublicClient(pages, statuses={f"{origin}/jobs.json": 404})
        fallback = discover_company_source(
            fallback_store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            fallback_client,
            profile_id=PROFILE["id"],
        )
        assert fallback["endpoint"] == f"{origin}/jobs.atom"
        fallback_sources = list_company_job_sources(fallback_store, fallback["company"]["company_id"])
        assert len(fallback_sources) == 1
        assert fallback_sources[0]["collection_strategy"] == "RSS"
        assert fallback["jobs_imported"] == 1
        assert fallback["feed_errors"] == [
            {"feed_index": 1, "strategy": "PUBLIC_JSON", "error_code": "HTTP_STATUS_ERROR"}
        ]
        assert fallback_store.count("job_postings") == 1
    finally:
        fallback_store.engine.dispose()


@pytest.mark.parametrize("title", ["", ' title="Employer Jobs Feed"'])
def test_generic_json_ranks_after_atom_without_rebinding_sources_and_can_fallback(
    tmp_path, monkeypatch, title
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    generic_url = f"{origin}/a-generic.json"
    atom_url = f"{origin}/z-atom.xml"
    generic_body = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [{
            "id": "generic-1", "title": "Systems Engineer",
            "url": f"{origin}/jobs/generic-1",
        }],
    })
    atom_body = (
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Platform Engineer</title>'
        f'<link rel="alternate" href="{origin}/jobs/atom-1"/>'
        '</entry></feed>'
    )
    html = (
        '<html><head>'
        f'<link rel="alternate" type="application/json"{title} href="/a-generic.json">'
        '<link rel="alternate" type="application/atom+xml" href="/z-atom.xml">'
        '</head><body><h1>Careers</h1></body></html>'
    )
    pages = {
        f"{origin}/": '<html><body><a href="/careers">Careers</a></body></html>',
        f"{origin}/careers": html,
        generic_url: generic_body,
        atom_url: atom_body,
    }

    store = _fixture_store(tmp_path, "generic-json-after-atom.db")
    try:
        client = _OfflinePublicClient(pages)
        # Seed a source ID from a generic JSON declaration, then confirm a
        # subsequent healthy Atom discovery does not silently rebind it.
        client.pages[f"{origin}/careers"] = (
            '<html><head><link rel="alternate" type="application/json" '
            'href="/a-generic.json"></head><body><h1>Careers</h1></body></html>'
        )
        first = discover_company_source(
            store, {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client, profile_id=PROFILE["id"],
        )
        assert first["endpoint"] == generic_url
        prior_sources = list_company_job_sources(store, first["company"]["company_id"])
        prior = next(row for row in prior_sources if row["endpoint"] == generic_url)
        prior_id = prior["id"]

        client.pages[f"{origin}/careers"] = html
        second = discover_company_source(
            store, {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client, profile_id=PROFILE["id"],
        )
        assert second["endpoint"] == atom_url
        sources = list_company_job_sources(store, second["company"]["company_id"])
        preserved = next(row for row in sources if row["id"] == prior_id)
        assert preserved["endpoint"] == generic_url
        assert preserved["collection_strategy"] == "PUBLIC_JSON"
        assert any(row["endpoint"] == atom_url and row["collection_strategy"] == "RSS"
                   for row in sources)
        second_discovery_start = len(client.requests) - 6
        second_requests = client.requests[second_discovery_start:]
        assert second_requests.index(atom_url) < second_requests.index(generic_url)
        assert f"{origin}/jobs/atom-1" in client.requests
    finally:
        store.engine.dispose()

    fallback_store = _fixture_store(tmp_path, "generic-json-fallback-after-atom-404.db")
    try:
        fallback_client = _OfflinePublicClient(
            {**pages, f"{origin}/careers": html}, statuses={atom_url: 404},
        )
        fallback = discover_company_source(
            fallback_store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            fallback_client, profile_id=PROFILE["id"],
        )
        assert fallback["endpoint"] == generic_url
        assert fallback["jobs_imported"] == 1
        assert fallback["feed_errors"] == [
            {"feed_index": 1, "strategy": "RSS", "error_code": "HTTP_STATUS_ERROR"}
        ]
        assert fallback_client.requests.index(atom_url) < fallback_client.requests.index(generic_url)
    finally:
        fallback_store.engine.dispose()
