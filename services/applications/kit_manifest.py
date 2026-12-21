"""Read-only assembly of an Application Kit manifest from saved local records.

Reads the application's current documents, the profile's career facts and the
saved job, then delegates to the pure ``build_application_kit_manifest``. It
persists nothing, generates nothing and never authorizes a submission or send.
Draft answers and follow-up drafts have no persisted artifact yet, so they are
reported as ``missing`` rather than invented.
"""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import select

from apps.api.application_kit_manifest import build_application_kit_manifest
from packages.persistence import models as m
from services.documents.cover_letter_preview import cover_letter_preview_fingerprint_for_store

# documents.kind -> manifest artifact name
_DOCUMENT_KINDS = {"resume": "tailored_resume", "cover-letter": "cover_letter"}


class ApplicationKitNotFound(LookupError):
    pass


def _fact_fingerprint(row: dict) -> str:
    payload = json.dumps(
        [row.get("kind"), row.get("text"), row.get("source"),
         bool(row.get("verified")), bool(row.get("user_approved"))],
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _source_catalog(profile: dict) -> dict:
    catalog = {}
    for row in profile.get("facts") or []:
        if not isinstance(row, dict):
            continue
        fact_id = row.get("fact_id") or row.get("id")
        if not isinstance(fact_id, str) or not fact_id:
            continue
        approved = row.get("verified") is True and row.get("user_approved") is True
        catalog[fact_id] = {
            "profile_id": profile["id"],
            "fingerprint": _fact_fingerprint(row),
            "status": "VERIFIED" if approved else "PENDING",
        }
    return catalog


def build_application_kit_manifest_for_application(store, profile_id: str, application_id: str) -> dict:
    with store.engine.connect() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id,
        )).mappings().one_or_none()
        if application is None:
            raise ApplicationKitNotFound(application_id)
        job = connection.execute(
            select(m.jobs, m.companies.c.name.label("company")).select_from(
                m.jobs.join(m.companies, m.jobs.c.company_id == m.companies.c.id)
            ).where(m.jobs.c.id == application["job_id"]),
        ).mappings().one_or_none()
        if job is None:
            raise ApplicationKitNotFound(application_id)
        documents = list(connection.execute(select(m.documents).where(
            m.documents.c.application_id == application_id,
            m.documents.c.version == application["document_version"],
            m.documents.c.kind.in_(tuple(_DOCUMENT_KINDS)),
        ).order_by(m.documents.c.id)).mappings())
    profile = store.profile(profile_id)
    catalog = _source_catalog(profile)
    job_fingerprint = cover_letter_preview_fingerprint_for_store(
        store, dict(job), profile_id)

    artifacts = {}
    for document in documents:
        context = document["generation_context"]
        recorded = context.get("job_fingerprint") if isinstance(context, dict) else None
        artifacts[_DOCUMENT_KINDS[document["kind"]]] = {
            "artifact_id": document["id"],
            "version": document["version"],
            "profile_id": profile_id,
            "profile_version": document["profile_version"],
            "job_id": application["job_id"],
            # Saved documents do not yet record the job snapshot they were built
            # from; an absent value is reported as unsupported, never assumed.
            "job_fingerprint": recorded if isinstance(recorded, str) else "",
            "source_facts": [
                {"fact_id": fact_id,
                 "fingerprint": catalog.get(fact_id, {}).get("fingerprint", "absent")}
                for fact_id in (document["fact_ids"] or []) if isinstance(fact_id, str)
            ],
        }
    return build_application_kit_manifest(
        profile={"id": profile_id, "version": profile["version"]},
        job={"id": application["job_id"], "fingerprint": job_fingerprint},
        artifacts=artifacts, source_facts=catalog,
    )
