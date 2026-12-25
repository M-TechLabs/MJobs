"""Explicit company-name confirmation for the synthetic Compose fixture."""
from __future__ import annotations

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import now
from services.company_discovery.domains import record_company_name_confirmation


def confirm_fixture_company_identity(store, profile_id, job_id, confirmed_company_name):
    """Confirm the exact current company name of a synthetic fixture job.

    This path exists only for explicitly synthetic FIXTURE workspaces. It records
    the same profile-scoped confirmation as the production route and nothing else.
    """
    store.profile(profile_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        job = connection.execute(select(
            m.jobs.c.id, m.jobs.c.company_id,
            m.companies.c.name.label("company_name"),
        ).select_from(m.jobs.join(
            m.companies, m.jobs.c.company_id == m.companies.c.id,
        )).where(m.jobs.c.id == job_id)).mappings().one_or_none()
        if job is None:
            raise ValueError("FIXTURE_COMPANY_JOB_NOT_FOUND")
        if connection.execute(select(m.company_sources.c.id).where(
                m.company_sources.c.company_id == job["company_id"],
                m.company_sources.c.provider == "mock-ats",
                m.company_sources.c.collection_strategy == "FIXTURE",
        ).limit(1)).scalar_one_or_none() is None:
            raise ValueError("FIXTURE_COMPANY_SOURCE_REQUIRED")
        company_name = job["company_name"]
        if not isinstance(company_name, str) or not company_name:
            raise ValueError("FIXTURE_COMPANY_NAME_REQUIRED")
        if confirmed_company_name != company_name:
            raise ValueError("FIXTURE_COMPANY_NAME_CONFIRMATION_REQUIRED")
        record_company_name_confirmation(
            connection, profile_id, job["company_id"], confirmed_company_name,
            job["id"], now(),
        )
    return {
        "verified": True,
        "company_id": job["company_id"],
        "company_name": company_name,
        "job_id": job["id"],
    }
