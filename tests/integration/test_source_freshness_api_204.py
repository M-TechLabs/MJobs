"""MJ-REQ-203 durable first-seen metrics through ordinary Jobs API readback."""
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.company_feed import import_company_feed_jobs
from tests.integration.test_spine import PROFILE


@contextmanager
def _open_store(url):
    store = Store(url)
    try:
        yield store
    finally:
        store.engine.dispose()


def _import_at(store, source, item, observed_at):
    with patch("services.discovery.company_feed.now", return_value=observed_at):
        return import_company_feed_jobs(
            store,
            company_id=source["company_id"],
            source_id=source["id"],
            provider=source["provider"],
            tenant=source["tenant"],
            endpoint=source["endpoint"],
            strategy="RSS",
            items=[item],
            profile_id=PROFILE["id"],
            fetch_available=True,
        )


def _assert_freshness(record, *, anywhere, first_party, by_source):
    expected = {
        "first_seen_anywhere": anywhere,
        "first_seen_first_party": first_party,
        "first_seen_by_source": by_source,
    }
    for field, value in expected.items():
        assert record[field] == value, field
        assert record["attributes"][field] == value, field


def test_source_freshness_metrics_survive_reopen_and_normal_jobs_api_readback(tmp_path):
    db_url = f"sqlite:///{(tmp_path / 'source-freshness.db').as_posix()}"
    anywhere_at = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).isoformat()
    domain_verified_at = datetime(2026, 12, 1, 12, 2, tzinfo=timezone.utc)
    aggregator_repeat_at = datetime(2026, 12, 1, 12, 5, tzinfo=timezone.utc).isoformat()
    first_party_at = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc).isoformat()
    item = {
        "guid": "stable-role-1",
        "title": "Platform Engineer",
        "description": "Python and SQL engineering role.",
        "location": "Remote - United States",
        "link": "https://employer.example/jobs/platform-1",
    }

    with _open_store(db_url) as store:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(PROFILE)
        with store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company", "name": "Synthetic Employer", "domain": "",
            })

        aggregator = upsert_company_job_source(
            store, company_id="company", provider="feed", tenant_identifier="board",
            feed_url="https://indeed.com/synthetic.xml", collection_strategy="RSS",
        )
        assert _import_at(store, aggregator, item, anywhere_at) == 1
        job, = store.jobs(PROFILE["id"])
        job_id = job["id"]
        assert job["first_seen_first_party"] is None

        # Verify the domain between sightings. A later aggregator capture must
        # not inherit authority from the unrelated employer domain.
        with patch("services.company_discovery.domains.datetime") as domain_clock:
            domain_clock.now.return_value = domain_verified_at
            verified_domain = record_company_domain(
                store, "company", "employer.example", "FIRST_PARTY_JOB_LINK",
                ["Synthetic independently verified employer origin"],
            )
        domain_verified_at_text = domain_verified_at.isoformat()
        assert verified_domain["last_verified_at"] == domain_verified_at_text
        assert _import_at(store, aggregator, item, aggregator_repeat_at) == 1
        employer = upsert_company_job_source(
            store, company_id="company", provider="rss", tenant_identifier="employer",
            feed_url="https://employer.example/jobs.xml", collection_strategy="RSS",
        )
        assert _import_at(store, employer, item, first_party_at) == 1

    source_times = {aggregator["id"]: anywhere_at, employer["id"]: first_party_at}
    with _open_store(db_url) as reopened:
        persisted, = [row for row in reopened.jobs(PROFILE["id"]) if row["id"] == job_id]
        _assert_freshness(
            persisted, anywhere=anywhere_at, first_party=first_party_at, by_source=source_times,
        )
        with reopened.engine.connect() as connection:
            captures = list(connection.execute(
                select(m.posting_value_candidates.c.company_source_id,
                       m.posting_value_candidates.c.observed_at,
                       m.posting_value_candidates.c.first_party_observed)
                .select_from(m.posting_value_candidates.join(
                    m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id))
                .where(m.postings.c.job_id == job_id)
                .order_by(m.posting_value_candidates.c.observed_at,
                          m.posting_value_candidates.c.id)
            ).mappings())
        assert [(row["company_source_id"], row["observed_at"], row["first_party_observed"])
                for row in captures] == [
                    (aggregator["id"], anywhere_at, False),
                    (aggregator["id"], aggregator_repeat_at, False),
                    (employer["id"], first_party_at, True),
                ]

        with TestClient(create_app(
                reopened, "http://127.0.0.1:1", tmp_path, operation_mode="FIXTURE")) as client:
            listed = client.get("/jobs", params={"profile_id": PROFILE["id"], "sort": "title"})
            assert listed.status_code == 200
            listed_job, = [row for row in listed.json()["jobs"] if row["id"] == job_id]
            _assert_freshness(
                listed_job, anywhere=anywhere_at, first_party=first_party_at, by_source=source_times,
            )

            detail = client.get(f"/jobs/{job_id}", params={"profile_id": PROFILE["id"]})
            assert detail.status_code == 200
            _assert_freshness(
                detail.json(), anywhere=anywhere_at,
                first_party=first_party_at, by_source=source_times,
            )
