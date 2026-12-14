"""Connection-bound authority projection for the currently selected job.

The caller owns the transaction and connection and must keep it open through the
protected write. On PostgreSQL this helper acquires row locks; on SQLite the
caller must begin with ``BEGIN IMMEDIATE`` before calling it. It is safe to call
after a repository has already locked the profile row: the repeated profile
read/lock is intentional and remains on the same connection.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from services.normalization.jobs import canonical_job_view


def selected_job_authority(store, connection, profile_id: str, job_id: str) -> dict | None:
    """Return the Store-compatible selected-job projection or ``None``.

    Authority requires an existing profile, its exact current version, one
    canonical job, at least one route, and exactly one match for that profile
    version. Reads and locks use only ``connection``; no independent Store
    connection is opened. A legacy match ID is accepted when it is the sole row,
    matching ``Store.job`` behavior; normal writers use the deterministic
    ``identity(job_id, profile_id, profile_version)`` ID. Ambiguous rows fail
    closed instead of choosing one.
    """
    if (type(profile_id) is not str or not profile_id.strip() or len(profile_id) > 128
            or type(job_id) is not str or not job_id.strip() or len(job_id) > 128):
        return None
    if connection.dialect.name not in {"sqlite", "postgresql"}:
        return None
    if not connection.in_transaction():
        # The caller controls transaction lifetime and must retain these locks
        # through any subsequent write. Do not silently create another scope.
        return None

    profile_version = connection.execute(
        select(m.profiles.c.version)
        .where(m.profiles.c.id == profile_id)
        .with_for_update()
    ).scalar_one_or_none()
    if not isinstance(profile_version, str) or not profile_version:
        return None
    try:
        profile = store.profile(profile_id, connection=connection)
    except NoResultFound:
        # A profile row without its current immutable version record is not a
        # usable selection authority.
        return None
    if profile.get("id") != profile_id or profile.get("version") != profile_version:
        return None

    # Discover the parent company without holding a job lock, then acquire
    # company -> job locks in the same order as discovery ingestion. Recheck the
    # relation after both locks so a concurrent reassignment fails closed.
    company_id = connection.execute(
        select(m.jobs.c.company_id).where(m.jobs.c.id == job_id)
    ).scalar_one_or_none()
    if not isinstance(company_id, str) or not company_id:
        return None
    company = connection.execute(
        select(m.companies)
        .where(m.companies.c.id == company_id)
        .with_for_update()
    ).mappings().one_or_none()
    if company is None:
        return None
    job_row = connection.execute(
        select(m.jobs, m.companies.c.name.label("company"))
        .join(m.companies, m.companies.c.id == m.jobs.c.company_id)
        .where(m.jobs.c.id == job_id, m.jobs.c.company_id == company_id)
        .with_for_update(of=m.jobs)
    ).mappings().one_or_none()
    if job_row is None:
        return None
    job = canonical_job_view(dict(job_row))

    # The current Store.job read refuses jobs without a persisted application
    # route. Lock one ordered route under its parent job lock; outreach does not
    # need the potentially unbounded posting or history collections.
    route_row = connection.execute(
        select(m.routes)
        .where(m.routes.c.job_id == job_id)
        .order_by(m.routes.c.id)
        .limit(1)
        .with_for_update()
    ).mappings().one_or_none()
    if route_row is None:
        return None
    route = dict(route_row)
    job["routes"] = [route]
    job["provider"] = route["provider"]
    job["application_url"] = route["url"]
    resolution = (job.get("attributes") or {}).get("source_resolution") or {}
    if "selected_application_url" in resolution:
        job["application_url"] = resolution["selected_application_url"]
        job["provider"] = job["attributes"]["provider"]

    # There is no unique constraint on this scope in legacy schemas. Current
    # selection is usable only when one row exists for the exact version.
    matches = connection.execute(
        select(m.matches)
        .where(
            m.matches.c.job_id == job_id,
            m.matches.c.profile_id == profile_id,
            m.matches.c.profile_version == profile_version,
        )
        .order_by(m.matches.c.id)
        .limit(2)
        .with_for_update()
    ).mappings().all()
    if len(matches) != 1:
        return None
    job["match"] = dict(matches[0])
    return job
