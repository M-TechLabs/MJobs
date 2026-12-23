"""Synthetic verified-company fixture for cover-letter tests.

Binds a fixture job to a company-feed source whose career host sits under a
verified company domain, which is the only proof that unlocks letter generation.
"""
from sqlalchemy import select, update

from packages.persistence import models as m
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source

SYNTHETIC_DOMAIN = "fixture-company.example"


def verify_job_company(store, job, *, tenant="verified-letter-fixture"):
    career_url = f"https://careers.{SYNTHETIC_DOMAIN}/jobs"
    feed_url = f"https://careers.{SYNTHETIC_DOMAIN}/jobs.xml"
    source = upsert_company_job_source(
        store, company_id=job["company_id"], provider="rss",
        tenant_identifier=tenant, career_url=career_url,
        feed_url=feed_url, collection_strategy="RSS", confidence=0.90,
    )
    record_company_domain(
        store, job["company_id"], SYNTHETIC_DOMAIN,
        "VERIFIED_EXISTING_DOMAIN", ["synthetic local letter fixture"],
        confirmed_company_name=job["company"],
    )
    with store.engine.begin() as connection:
        connection.execute(update(m.postings).where(m.postings.c.job_id == job["id"]).values(
            source="company-feed:" + source["id"], source_url=feed_url))
    return source


def unverify_job_company(store, job):
    """Detach the posting from any company-feed proof, leaving it source-listed."""
    with store.engine.begin() as connection:
        connection.execute(update(m.postings).where(m.postings.c.job_id == job["id"]).values(
            source="fixture-source-listed"))
