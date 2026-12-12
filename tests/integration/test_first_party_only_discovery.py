"""MJ-REQ-073 downstream discovery from already identified synthetic feeds."""
from contextlib import contextmanager

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.company_feed import import_company_feed_jobs
from services.discovery.search_profiles import get_search_profile, save_search_profile
from tests.integration.test_spine import PROFILE


@contextmanager
def _open_store(url):
    store = Store(url)
    try:
        yield store
    finally:
        store.engine.dispose()


def _import(store, source, items):
    return import_company_feed_jobs(
        store, company_id=source["company_id"], source_id=source["id"],
        provider=source["provider"], tenant=source["tenant"], endpoint=source["endpoint"],
        strategy="RSS", items=items, profile_id=PROFILE["id"],
    )


def _role(key, title, status="ACTIVE"):
    return {
        "guid": f"req-{key}", "title": title, "status": status,
        "link": f"https://employer.example/jobs/{key}",
        "description": "Python and SQL required.", "location": "Remote",
    }


def test_employer_only_jobs_survive_reopen_and_repeat_without_duplicating_aggregator_job(tmp_path):
    url = f"sqlite:///{(tmp_path / 'discovery.db').as_posix()}"
    inventory = [
        _role("A", "Platform Engineer"),
        _role("B", "Data Engineer"),
        _role("C", "Software Engineer"),
        _role("D", "Network Engineer", "CLOSED"),
        _role("E", "Business Analyst"),
    ]
    with _open_store(url) as store:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(PROFILE)
        save_search_profile(store, {
            "id": "engineering", "profile_id": PROFILE["id"], "name": "Engineering",
            "include_titles": ["Engineer"],
        })
        with store.engine.begin() as connection:
            upsert(connection, m.companies, {"id": "company", "name": "Synthetic Employer", "domain": ""})

        # The board host is only a source-authority label. No URL is fetched.
        board = upsert_company_job_source(
            store, company_id="company", provider="feed", tenant_identifier="board",
            feed_url="https://indeed.com/synthetic.xml", collection_strategy="RSS",
        )
        listing = [dict(inventory[0], guid="listing-999")]
        assert _import(store, board, listing) == 1
        original, = store.jobs(PROFILE["id"])
        assert original["title"] == "Platform Engineer"
        assert original["attributes"]["source_resolution"]["authority"] == "AGGREGATOR"
        assert original["first_seen_first_party"] is None

        record_company_domain(store, "company", "employer.example", "FIRST_PARTY_JOB_LINK",
                              ["Independent synthetic evidence"])
        employer = upsert_company_job_source(
            store, company_id="company", provider="rss", tenant_identifier="employer",
            feed_url="https://employer.example/jobs.xml", collection_strategy="RSS",
        )
        assert _import(store, employer, inventory) == 5

    def verify_inventory(store):
        assert store.count("canonical_jobs") == 5
        assert store.count("job_postings") == 6
        jobs = {job["title"]: job for job in store.jobs(PROFILE["id"])}
        assert jobs["Platform Engineer"]["id"] == original["id"]
        assert jobs["Network Engineer"]["status"] == "CLOSED"
        assert jobs["Business Analyst"]["status"] == "ACTIVE"
        criteria = get_search_profile(store, "engineering")["criteria"]
        eligible = store.jobs(PROFILE["id"], search_criteria=criteria, exclude_closed=True)
        assert sorted(job["title"] for job in eligible) == [
            "Data Engineer", "Platform Engineer", "Software Engineer",
        ]
        for job in eligible:
            assert job["status"] == "ACTIVE"
            assert job["match_score"] > 0
            assert job["first_seen_first_party"]
            sources = {employer["id"]}
            if job["id"] == original["id"]:
                sources.add(board["id"])
            assert set(job["first_seen_by_source"]) == sources
            assert job["posting_count"] == len(sources)

        return {title: job["id"] for title, job in jobs.items()}

    with _open_store(url) as store:
        first_ids = verify_inventory(store)
        assert _import(store, board, listing) == 1
        assert _import(store, employer, inventory) == 5

    with _open_store(url) as store:
        assert verify_inventory(store) == first_ids
