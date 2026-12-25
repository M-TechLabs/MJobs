"""Synthetic verified-company fixture for cover-letter tests.

Binds a fixture job to a company-feed source whose career host sits under a
verified company domain, which is the only proof that unlocks letter generation.
"""
import hashlib

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.company_discovery.domains import (
    record_company_domain,
    record_company_name_confirmation,
)
from services.company_discovery.sources import upsert_company_job_source

SYNTHETIC_DOMAIN = "fixture-company.example"


def verify_job_company(store, job, *, tenant="verified-letter-fixture", domain=SYNTHETIC_DOMAIN,
                       reuse_existing=False):
    career_url = f"https://careers.{domain}/jobs"
    feed_url = f"https://careers.{domain}/jobs.xml"
    existing_source = None
    if reuse_existing:
        with store.engine.connect() as connection:
            existing_source = connection.execute(select(m.company_sources.c.id).where(
                m.company_sources.c.company_id == job["company_id"]).order_by(
                m.company_sources.c.id).limit(1)).scalar_one_or_none()
    if existing_source is not None:
        source = {"id": existing_source}
        with store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == existing_source).values(career_url=career_url))
    else:
        source = upsert_company_job_source(
            store, company_id=job["company_id"], provider="rss",
            tenant_identifier=tenant, career_url=career_url,
            feed_url=feed_url, collection_strategy="RSS", confidence=0.90,
        )
    record_company_domain(
        store, job["company_id"], domain,
        "VERIFIED_EXISTING_DOMAIN", ["synthetic local letter fixture"],
        confirmed_company_name=job["company"],
    )
    with store.engine.connect() as connection:
        profile_ids = set(connection.execute(select(m.matches.c.profile_id).where(
            m.matches.c.job_id == job["id"])).scalars())
        profile_ids.update(connection.execute(select(m.applications.c.profile_id).where(
            m.applications.c.job_id == job["id"])).scalars())
        if not profile_ids:
            all_profiles = set(connection.execute(select(m.profiles.c.id)).scalars())
            if len(all_profiles) == 1:
                profile_ids = all_profiles
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        for profile_id in sorted(profile_ids):
            record_company_name_confirmation(
                connection, profile_id, job["company_id"], job["company"],
                job["id"], now(),
            )
    with store.engine.begin() as connection:
        posting_exists = connection.execute(select(m.postings.c.id).where(
            m.postings.c.job_id == job["id"])).first() is not None
        if posting_exists:
            connection.execute(update(m.postings).where(m.postings.c.job_id == job["id"]).values(
                source="company-feed:" + source["id"], source_url=feed_url))
        else:
            connection.execute(m.postings.insert().values(
                id=identity("verified-letter-posting", job["id"]),
                job_id=job["id"], source="company-feed:" + source["id"],
                source_job_id=str(job.get("requisition") or job["id"]),
                source_url=feed_url, application_url=career_url,
                raw={}, fetched_at=now(),
            ))
    return source


def unverify_job_company(store, job):
    """Remove the profile confirmations and company-feed proof for the job."""
    with store.engine.begin() as connection:
        connection.execute(update(m.postings).where(m.postings.c.job_id == job["id"]).values(
            source="fixture-source-listed"))
        connection.execute(m.company_name_confirmations.delete().where(
            m.company_name_confirmations.c.company_id == job["company_id"]))


def verify_discovered_jobs(store):
    """Bind verified identity to every discovered job; one synthetic domain per company."""
    for job in store.jobs():
        digest = hashlib.sha256(str(job["company_id"]).encode("utf-8")).hexdigest()[:12]
        verify_job_company(store, job, domain=f"c{digest}.fixture-company.example")


def confirmed_company_name(store, request):
    """The exact current company name an explicit identity confirmation must restate."""
    if request.get("company_name"):
        return request["company_name"]
    with store.engine.connect() as connection:
        return connection.execute(select(m.companies.c.name).where(
            m.companies.c.id == request["company_id"])).scalar_one()
