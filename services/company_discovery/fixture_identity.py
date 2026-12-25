"""Explicit company-name confirmation for the synthetic Compose fixture."""
from __future__ import annotations

import hashlib

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source

FIXTURE_IDENTITY_PROVIDER = "verified-fixture"
FIXTURE_IDENTITY_TENANT = "fixture-identity"


def confirm_fixture_company_identity(store, profile_id, job_id, confirmed_company_name):
    """Confirm the exact current fixture company name and attach a verified feed copy.

    This path exists only for explicitly synthetic FIXTURE workspaces. It still
    requires the caller to restate the exact current company name and records the
    same VERIFIED_NAME/DOMAIN proof used by the production confirmation gate.
    """
    store.profile(profile_id)
    with store.engine.connect() as connection:
        job = connection.execute(select(
            m.jobs.c.id, m.jobs.c.company_id, m.jobs.c.requisition,
            m.companies.c.name.label("company_name"),
        ).select_from(m.jobs.join(
            m.companies, m.jobs.c.company_id == m.companies.c.id,
        )).where(m.jobs.c.id == job_id)).mappings().one_or_none()
        if job is None:
            raise ValueError("FIXTURE_COMPANY_JOB_NOT_FOUND")
        fixture_source = connection.execute(select(m.company_sources.c.id).where(
            m.company_sources.c.company_id == job["company_id"],
            m.company_sources.c.provider == "mock-ats",
            m.company_sources.c.collection_strategy == "FIXTURE",
        ).order_by(m.company_sources.c.id).limit(1)).scalar_one_or_none()
        if fixture_source is None:
            raise ValueError("FIXTURE_COMPANY_SOURCE_REQUIRED")
        company_name = job["company_name"]
        if not isinstance(company_name, str) or not company_name:
            raise ValueError("FIXTURE_COMPANY_NAME_REQUIRED")
        if confirmed_company_name != company_name:
            raise ValueError("FIXTURE_COMPANY_NAME_CONFIRMATION_REQUIRED")
        verified_source = connection.execute(select(m.company_sources.c.id).where(
            m.company_sources.c.company_id == job["company_id"],
            m.company_sources.c.provider == FIXTURE_IDENTITY_PROVIDER,
            m.company_sources.c.tenant == FIXTURE_IDENTITY_TENANT,
        ).order_by(m.company_sources.c.id).limit(1)).scalar_one_or_none()
        route_url = connection.execute(select(m.routes.c.url).where(
            m.routes.c.job_id == job["id"]).order_by(m.routes.c.id).limit(1)).scalar_one_or_none()
    digest = hashlib.sha256(str(job["company_id"]).encode("utf-8")).hexdigest()[:12]
    domain = f"c{digest}.fixture-company.example"
    career_url = f"https://careers.{domain}/jobs"
    feed_url = f"https://careers.{domain}/jobs.xml"
    if verified_source is None:
        verified_source = upsert_company_job_source(
            store, company_id=job["company_id"], provider=FIXTURE_IDENTITY_PROVIDER,
            tenant_identifier=FIXTURE_IDENTITY_TENANT, career_url=career_url,
            feed_url=feed_url, collection_strategy="RSS", confidence=0.99,
            enabled=False,
        )["id"]
    record_company_domain(
        store, job["company_id"], domain, "VERIFIED_EXISTING_DOMAIN",
        ["synthetic fixture explicit company-name confirmation"],
        confirmed_company_name=confirmed_company_name,
    )
    from services.company_discovery.domains import record_company_name_confirmation
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        record_company_name_confirmation(
            connection, profile_id, job["company_id"], confirmed_company_name,
            job["id"], now(),
        )
    posting_id = identity("fixture-company-feed-posting", job["id"])
    with store.engine.begin() as connection:
        existing = connection.execute(select(m.postings.c.id).where(
            m.postings.c.id == posting_id)).scalar_one_or_none()
        if existing is None:
            connection.execute(m.postings.insert().values(
                id=posting_id, job_id=job["id"],
                source="company-feed:" + verified_source,
                source_job_id="fixture-confirmed-" + str(job.get("requisition") or job["id"]),
                source_url=feed_url,
                application_url=route_url or career_url,
                raw={}, fetched_at=now(),
            ))
        else:
            connection.execute(m.postings.update().where(
                m.postings.c.id == posting_id).values(
                source="company-feed:" + verified_source,
                source_url=feed_url,
            ))
    return {
        "verified": True,
        "company_id": job["company_id"],
        "company_name": company_name,
        "job_id": job["id"],
        "company_source_id": verified_source,
    }
