"""Future source-adapter admission and connected multi-source collection evidence."""
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.contract import (
    CollectionStrategy,
    SearchBatch,
    SourceCapabilities,
    SourceCapability,
    SourceCompany,
    SourceItem,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import SourceAdapterRegistry
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation


EXTENSION_DECLARATION = SourceCapabilities(
    CollectionStrategy.PUBLIC_JSON,
    frozenset({SourceCapability.DISCOVERY}),
)


def make_store(tmp_path, *, mode="FIXTURE"):
    store = Store(f"sqlite:///{(tmp_path / 'future-admission.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode(mode)
    return store


def extension_adapter(tenant, items=None, declaration=EXTENSION_DECLARATION):
    items = items if items is not None else [{
        "id": "9301", "title": "Platform Engineer",
        "company": "Extension Employer",
        "url": "https://fixture.invalid/jobs/9301",
    }]
    state = {"health": "NOT_CHECKED", "searches": 0}

    class Adapter:
        def capabilities(self):
            return declaration

        def health(self):
            return state["health"]

        def search(self):
            state["searches"] += 1
            state["health"] = "HEALTHY"
            return SearchBatch(
                "https://fixture.invalid/jobs",
                tuple(
                    SourceItem(
                        dict(item),
                        SourceCompany(
                            ("fixture_extension", item["company"].casefold()),
                            item["company"], "https://fixture.invalid",
                        ),
                    )
                    for item in items
                ),
                complete_inventory=False,
            )

        def fetch(self, job_id):
            raise NotImplementedError

        def normalize(self, raw):
            return {
                "requisition": raw["id"],
                "title": raw["title"],
                "description": "Build data services.",
                "location": "Remote",
                "remote_type": "REMOTE",
                "skills": [],
                "application_url": raw["url"],
                "attributes": {
                    "provider": "fixture_extension",
                    "tenant": tenant,
                    "native_posting_id": raw["id"],
                },
            }

    return Adapter(), state


@pytest.mark.parametrize("declaration", [
    None,
    {"strategy": "API", "features": []},
    SourceCapabilities("API", frozenset()),
    SourceCapabilities(CollectionStrategy.API, {"DISCOVERY"}),
    SourceCapabilities(CollectionStrategy.API, frozenset({"DISCOVERY"})),
    SourceCapabilities(CollectionStrategy.DISABLED, frozenset()),
    SourceCapabilities(
        CollectionStrategy.API,
        frozenset({SourceCapability.DISCOVERY, SourceCapability.DIRECT_APPLICATION}),
    ),
    SourceCapabilities(
        CollectionStrategy.API,
        frozenset({SourceCapability.DISCOVERY, SourceCapability.APPLICATION_STATUS}),
    ),
])
def test_configure_source_rejects_malformed_or_unsupported_capabilities(
        tmp_path, declaration):
    store = make_store(tmp_path)
    try:
        class BadAdapter:
            def capabilities(self):
                return declaration

        registry = SourceAdapterRegistry([
            ("fixture_caps", lambda _source, **_kwargs: BadAdapter()),
        ])
        with pytest.raises(ValueError, match="^SOURCE_CAPABILITIES_INVALID$"):
            configure_source(store, "fixture", provider="fixture_caps", registry=registry)
        assert store.count("job_sources") == 0
    finally:
        store.engine.dispose()


def test_capability_callback_failure_is_fixed_and_does_not_leak_text(tmp_path):
    store = make_store(tmp_path)
    try:
        class RaisingAdapter:
            def capabilities(self):
                raise RuntimeError("private-token=CANARY")

        registry = SourceAdapterRegistry([
            ("fixture_raising", lambda _source, **_kwargs: RaisingAdapter()),
        ])
        with pytest.raises(ValueError) as raised:
            configure_source(store, "fixture", provider="fixture_raising", registry=registry)
        assert str(raised.value) == "SOURCE_CAPABILITIES_INVALID"
        assert "CANARY" not in str(raised.value)
        assert raised.value.__cause__ is None
        assert store.count("job_sources") == 0
    finally:
        store.engine.dispose()


def test_api_admission_is_explicit_and_fail_closed_for_extensions(tmp_path):
    store = make_store(tmp_path)
    calls = []
    adapter, _state = extension_adapter("fixture")

    class BadAdapter:
        def capabilities(self):
            return None

    def factory(source, **_kwargs):
        calls.append(dict(source))
        return adapter

    registry = SourceAdapterRegistry(
        [
            ("fixture_extension", factory),
            ("fixture_badcaps", lambda _source, **_kwargs: BadAdapter()),
            ("fixture_disabled", factory),
        ],
        disabled=("fixture_disabled",),
    )
    try:
        with TestClient(create_app(
                store, "http://127.0.0.1:1", tmp_path,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
                source_registry=registry)) as client:
            created = client.put("/sources", json={
                "provider": "fixture_extension", "tenant": "fixture",
            })
            assert created.status_code == 200, created.text
            rows = client.get("/sources").json()["sources"]
            assert len(rows) == 1
            assert rows[0]["provider"] == "fixture_extension"
            assert rows[0]["strategy"] == "PUBLIC_JSON"
            assert rows[0]["capabilities"] == EXTENSION_DECLARATION.as_dict()
            assert rows[0]["capabilities"]["direct_application"] is False
            assert rows[0]["capabilities"]["application_status"] is False

            for payload in (
                {"provider": "missing_provider", "tenant": "fixture"},
                {"provider": "fixture_disabled", "tenant": "fixture"},
                {"provider": "fixture_badcaps", "tenant": "fixture"},
            ):
                response = client.put("/sources", json=payload)
                assert response.status_code == 422, response.text
            assert store.count("job_sources") == 1
        assert len(calls) == 1
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("declaration,strategy", [
    (
        SourceCapabilities(
            CollectionStrategy.API,
            frozenset({SourceCapability.DISCOVERY, SourceCapability.DIRECT_APPLICATION}),
        ),
        "API",
    ),
    (SourceCapabilities(CollectionStrategy.DISABLED, frozenset()), "DISABLED"),
])
def test_legacy_forbidden_or_disabled_declaration_is_rejected_before_fetch(
        tmp_path, declaration, strategy):
    store = make_store(tmp_path)
    calls = []
    try:
        current = {"declaration": EXTENSION_DECLARATION}

        class Adapter:
            def capabilities(self):
                return current["declaration"]

            def search(self):
                calls.append("search")
                raise AssertionError("must not fetch after rejected declaration")

        registry = SourceAdapterRegistry([
            ("fixture_legacy", lambda _source, **_kwargs: Adapter()),
        ])
        source_id = configure_source(
            store, "fixture", provider="fixture_legacy", registry=registry,
        )
        current["declaration"] = declaration
        with store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == source_id,
            ).values(
                strategy=strategy,
                capabilities=declaration.as_dict(),
            ))
        with pytest.raises(SourceError, match="^SOURCE_CHANGED$"):
            collect_source(store, source_id, None, refresh_matches=False, registry=registry)
        assert calls == []
        assert store.count("canonical_jobs") == 0
    finally:
        store.engine.dispose()


REMOTIVE_PAYLOAD = {
    "job-count": 1,
    "jobs": [{
        "id": 9101,
        "url": "https://remotive.com/remote-jobs/software-dev/platform-engineer-9101",
        "title": "Platform Engineer",
        "company_name": "Remotive Employer",
        "category": "Software Development",
        "tags": ["python"],
        "job_type": "full_time",
        "publication_date": "2026-12-20T12:00:00Z",
        "candidate_required_location": "Worldwide",
        "description": "<p>Build Python services.</p>",
    }],
}
REMOTEOK_PAYLOAD = [
    {"legal": "synthetic fixture"},
    {
        "id": "9201",
        "slug": "platform-engineer-remoteok-9201",
        "epoch": 1791205202,
        "date": "2026-12-20T12:00:00+00:00",
        "company": "RemoteOK Employer",
        "position": "Platform Engineer",
        "tags": ["python"],
        "description": "<p>Build Python services.</p>",
        "location": "Worldwide",
        "url": "https://remoteok.com/remote-jobs/platform-engineer-remoteok-9201",
        "apply_url": "https://remoteok.com/remote-jobs/platform-engineer-remoteok-9201",
    },
]
WWR_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>We Work Remotely</title>
  <item>
    <title>WWR Employer: Platform Engineer</title>
    <region>Anywhere in the World</region>
    <skills>Python</skills>
    <category>Full-Stack Programming</category>
    <type>Full-Time</type>
    <description>&lt;p&gt;Build Python services.&lt;/p&gt;</description>
    <pubDate>Sun, 20 Dec 2026 12:00:00 +0000</pubDate>
    <guid>https://weworkremotely.com/remote-jobs/wwr-employer-platform-engineer</guid>
    <link>https://weworkremotely.com/remote-jobs/wwr-employer-platform-engineer</link>
  </item>
</channel></rss>
""".encode()


def transport_for(provider, payloads=None):
    bodies = payloads if payloads is not None else {
        "remotive": REMOTIVE_PAYLOAD,
        "remoteok": REMOTEOK_PAYLOAD,
        "wwr": WWR_RSS,
    }

    def respond(request):
        assert request.method == "GET"
        body = bodies[provider]
        if provider == "wwr":
            return httpx.Response(
                200, content=body,
                headers={"content-type": "application/rss+xml"},
            )
        return httpx.Response(200, json=body)

    return httpx.MockTransport(respond)


def job_rows(store):
    with store.engine.connect() as connection:
        return [dict(row) for row in connection.execute(
            select(m.jobs).order_by(m.jobs.c.id),
        ).mappings()]


def test_connected_multi_source_collection_and_restart_preserves_all_providers(tmp_path):
    directory = tmp_path / "multi"
    directory.mkdir()
    database_url = f"sqlite:///{(directory / 'multi.db').as_posix()}"
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    extension, extension_state = extension_adapter("fixture")
    registry = SourceAdapterRegistry([
        ("fixture_extension", lambda _source, **_kwargs: extension),
    ])
    try:
        sources = {
            "remotive": configure_source(
                store, "default", provider="remotive", registry=registry,
            ),
            "remoteok": configure_source(
                store, "default", provider="remoteok", registry=registry,
            ),
            "wwr": configure_source(
                store, "default", provider="wwr", registry=registry,
            ),
            "fixture_extension": configure_source(
                store, "fixture", provider="fixture_extension", registry=registry,
            ),
        }
        for provider, source_id in sources.items():
            result = collect_source(
                store, source_id, None, refresh_matches=False, registry=registry,
                transport=transport_for(provider) if provider != "fixture_extension" else None,
            )
            assert result["jobs_seen"] == 1, (provider, result)
            assert result["rejected"] == 0, (provider, result)
        assert extension_state["searches"] == 1

        jobs = job_rows(store)
        assert len(jobs) == 4
        assert {job["title"] for job in jobs} == {"Platform Engineer"}
        assert {job["attributes"]["provider"] for job in jobs} == set(sources)
        assert store.count("job_postings") == 4
        assert store.count("applications") == 0
        assert store.count("application_attempts") == 0
    finally:
        store.engine.dispose()

    reopened = Store(database_url)
    reopened.bind_workspace_mode("FIXTURE")
    try:
        assert len(job_rows(reopened)) == 4
        assert {job["attributes"]["provider"] for job in job_rows(reopened)} == set(sources)
        with TestClient(create_app(
                reopened, "http://127.0.0.1:1", directory,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
                source_registry=registry)) as client:
            response = client.get("/sources")
            assert response.status_code == 200, response.text
            rows = {row["provider"]: row for row in response.json()["sources"]}
            assert set(rows) == set(sources)
            assert rows["fixture_extension"]["capabilities"] == (
                EXTENSION_DECLARATION.as_dict()
            )
            assert rows["remotive"]["strategy"] == "PUBLIC_JSON"
            assert rows["remoteok"]["strategy"] == "PUBLIC_JSON"
            assert rows["wwr"]["strategy"] == "FEED"

        with reopened.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == sources["remotive"],
            ).values(last_attempt=None, backoff_until=None))
        expanded = {
            **REMOTIVE_PAYLOAD,
            "job-count": 2,
            "jobs": [
                *REMOTIVE_PAYLOAD["jobs"],
                {
                    **REMOTIVE_PAYLOAD["jobs"][0],
                    "id": 9102,
                    "url": "https://remotive.com/remote-jobs/software-dev/site-reliability-engineer-9102",
                    "title": "Site Reliability Engineer",
                },
            ],
        }
        refreshed = collect_source(
            reopened, sources["remotive"], None, refresh_matches=False,
            registry=registry,
            transport=transport_for("remotive", {"remotive": expanded}),
        )
        assert refreshed["jobs_seen"] == 2, refreshed
        assert reopened.count("canonical_jobs") == 5
    finally:
        reopened.engine.dispose()

    restarted = Store(database_url)
    restarted.bind_workspace_mode("FIXTURE")
    try:
        jobs = job_rows(restarted)
        assert len(jobs) == 5
        assert {job["title"] for job in jobs} == {
            "Platform Engineer", "Site Reliability Engineer",
        }
        assert {job["attributes"]["provider"] for job in jobs} == set(sources)
        assert restarted.count("job_postings") == 5
        assert restarted.count("applications") == 0
    finally:
        restarted.engine.dispose()


def test_extension_adapter_collects_through_the_worker_registry_snapshot(
        tmp_path, monkeypatch):
    store = make_store(tmp_path, mode="PERSONAL")
    store.save_profile(dict(PROFILE))
    extension, state = extension_adapter("fixture")
    registry = SourceAdapterRegistry([
        ("fixture_extension", lambda _source, **_kwargs: extension),
    ])
    try:
        source_id = configure_source(
            store, "fixture", provider="fixture_extension", registry=registry,
        )
        operation_id = enqueue_operation(
            store, "DISCOVER", "fixture",
            {"source_id": source_id, "profile_ids": ["fixture"]},
        )
        monkeypatch.setenv("MJOBS_DATABASE_URL", store.url)
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "PERSONAL")
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path / "outputs"))
        result = execute_operation(operation_id, source_registry=registry)
        assert result["status"] == "COMPLETED", result
        assert state["searches"] == 1
        assert store.count("canonical_jobs") == 1
        with store.engine.connect() as connection:
            source = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id,
            )).mappings().one()
        assert source["health_status"] == "HEALTHY"
    finally:
        store.engine.dispose()
