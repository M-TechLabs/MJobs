"""Immutable, profile/job-scoped networking drafts in the existing Store."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from typing import Callable, Mapping
from uuid import uuid4

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, JSON, String, Table, UniqueConstraint, select, text
from sqlalchemy.engine import Connection

from packages.persistence import models as m
from packages.persistence.store import identity
from services.career_profile.story_bank import _fact_eligible


networking_outreach_drafts = Table(
    "networking_outreach_drafts",
    m.metadata,
    Column("id", String(128), primary_key=True),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("job_id", ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("job_fingerprint", String(64), nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("payload_fingerprint", String(64), nullable=False),
    Column("content", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("profile_id", "job_id", "version",
                     name="uq_networking_outreach_profile_job_version"),
    UniqueConstraint("profile_id", "job_id", "request_id",
                     name="uq_networking_outreach_profile_job_request"),
    CheckConstraint("version > 0", name="ck_networking_outreach_version_positive"),
)
class NetworkingOutreachRepositoryError(ValueError):
    """Stable repository refusal for stale authority or invalid retries."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


SelectedJobAuthority = Callable[[Connection, str, str], Mapping]


def _reject(code: str, message: str):
    raise NetworkingOutreachRepositoryError(code, message)


def _scope_lock(connection: Connection, profile_id: str, job_id: str) -> None:
    """Serialize this scope: SQLite writer reservation or PostgreSQL xact lock."""
    if connection.dialect.name == "sqlite":
        # Match resume_workspace's BEGIN IMMEDIATE convention; a write starts
        # only after acquiring SQLite's database writer reservation.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif connection.dialect.name == "postgresql":
        digest = hashlib.sha256(
            f"networking-outreach-drafts\0{profile_id}\0{job_id}".encode()
        ).digest()[:8]
        key = int.from_bytes(digest, "big") & 0x7FFFFFFFFFFFFFFF
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    else:
        _reject("UNSUPPORTED_BACKEND", "The configured persistence backend is unsupported")


def _content_fingerprint(content: dict) -> str:
    # The generated timestamp is presentation metadata. Excluding it makes an
    # otherwise identical client retry idempotent after regeneration.
    semantic = {key: value for key, value in content.items() if key != "created_at"}
    encoded = json.dumps(semantic, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _job_fingerprint(job: Mapping) -> str:
    projection = {key: job.get(key) for key in (
        "canonical_job_id", "title", "company_id", "company_name", "description_text",
        "responsibilities", "required_qualifications", "preferred_qualifications", "skills",
    )}
    return identity("networking-outreach-job-v1", projection)


def _validate_content(content: dict, profile_id: str, job_id: str) -> tuple[list[str], str]:
    if type(content) is not dict or content.get("profile_id") != profile_id or content.get("job_id") != job_id:
        _reject("SCOPE_MISMATCH", "Draft evidence does not match the requested profile and job")
    if content.get("draft_only") is not True or content.get("sent") is not False:
        _reject("SEND_NOT_SUPPORTED", "Networking drafts are local-only and cannot be sent")
    profile_version = content.get("profile_version")
    job_fingerprint = content.get("job_fingerprint")
    fact_ids = content.get("selected_fact_ids")
    if (type(profile_version) is not str or not profile_version or
            type(job_fingerprint) is not str or len(job_fingerprint) != 64 or
            type(fact_ids) is not list or not fact_ids or
            any(type(value) is not str or not value.strip() for value in fact_ids) or
            len(set(fact_ids)) != len(fact_ids)):
        _reject("INVALID_EVIDENCE", "Draft profile, job, and fact evidence is required")
    try:
        fingerprint = _content_fingerprint(content)
    except (TypeError, ValueError):
        _reject("INVALID_CONTENT", "Draft content must be JSON serializable")
    return fact_ids, fingerprint


def _row(row: Mapping) -> dict:
    result = dict(row)
    result["content"] = deepcopy(result["content"])
    return result


class NetworkingOutreachRepository:
    """Transactional adapter; table metadata registration/migration are shared work.

    `selected_job_authority(connection, profile_id, job_id)` must query the current
    Store selection on this exact connection and return the canonical job mapping
    with `match.profile_version`; it must not open another connection and must hold
    locks on mutable job/match authority rows through transaction commit where the
    backend supports row locks. This class rechecks that result and approved facts.
    """

    def __init__(self, store, selected_job_authority: SelectedJobAuthority):
        if not callable(selected_job_authority):
            raise TypeError("A connection-aware selected-job authority callback is required")
        self.store = store
        self.selected_job_authority = selected_job_authority

    def create_version(self, content: dict, *, request_id: str) -> dict:
        """Append an immutable version; exact request replay returns its row."""
        if type(request_id) is not str or not request_id.strip() or len(request_id) > 128:
            _reject("INVALID_REQUEST_ID", "A stable request ID is required")
        profile_id = content.get("profile_id") if type(content) is dict else None
        job_id = content.get("job_id") if type(content) is dict else None
        if (type(profile_id) is not str or not profile_id.strip() or len(profile_id) > 128 or
                type(job_id) is not str or not job_id.strip() or len(job_id) > 128):
            _reject("INVALID_SCOPE", "A profile and job identifier are required")
        fact_ids, fingerprint = _validate_content(content, profile_id, job_id)
        try:
            with self.store.engine.begin() as connection:
                _scope_lock(connection, profile_id, job_id)
                # Serialize against profile updates (Store.save_profile updates
                # this row with a version compare-and-lock) before its snapshot.
                profile_row = connection.execute(
                    select(m.profiles.c.version)
                    .where(m.profiles.c.id == profile_id)
                    .with_for_update()
                ).scalar_one_or_none()
                if profile_row is None:
                    _reject("PROFILE_NOT_FOUND", "Career profile was not found")
                profile = self.store.profile(profile_id, connection=connection)
                if profile_row != profile.get("version"):
                    _reject("STALE_PROFILE", "Profile changed while its snapshot was being loaded")
                if profile.get("version") != content.get("profile_version"):
                    _reject("STALE_PROFILE", "Profile evidence changed; reload before creating a draft")
                job = self.selected_job_authority(connection, profile_id, job_id)
                if (not isinstance(job, Mapping) or job.get("canonical_job_id") != job_id or
                        not isinstance(job.get("match"), Mapping) or
                        job["match"].get("profile_version") != profile.get("version")):
                    _reject("JOB_NOT_SELECTED", "The job is not currently selected for this profile")
                if _job_fingerprint(job) != content["job_fingerprint"]:
                    _reject("STALE_JOB", "Selected job evidence changed; reload before creating a draft")
                index: dict[str, list[dict]] = {}
                for fact in profile.get("facts", []):
                    if isinstance(fact, dict):
                        fact_id = fact.get("fact_id", fact.get("id"))
                        if isinstance(fact_id, str):
                            index.setdefault(fact_id, []).append(fact)
                for fact_id in fact_ids:
                    candidates = index.get(fact_id, [])
                    if len(candidates) != 1 or not _fact_eligible(candidates[0]):
                        _reject("STALE_FACT", "Selected facts must remain unique, current, and approved")
                expected_refs = [
                    f"canonical_job:{job['canonical_job_id']}:{content['job_fingerprint']}",
                    *(f"career_fact:{fact_id}" for fact_id in fact_ids),
                ]
                if content.get("source_refs") != expected_refs:
                    _reject("INVALID_EVIDENCE", "Draft source references must match the selected job and facts")

                prior = connection.execute(
                    select(networking_outreach_drafts).where(
                        networking_outreach_drafts.c.profile_id == profile_id,
                        networking_outreach_drafts.c.job_id == job_id,
                        networking_outreach_drafts.c.request_id == request_id,
                    )
                ).mappings().one_or_none()
                if prior is not None:
                    if prior["payload_fingerprint"] != fingerprint:
                        _reject("IDEMPOTENCY_CONFLICT", "Request ID was already used for different draft content")
                    return _row(prior)

                latest_version = connection.execute(
                    select(networking_outreach_drafts.c.version)
                    .where(networking_outreach_drafts.c.profile_id == profile_id,
                           networking_outreach_drafts.c.job_id == job_id)
                    .order_by(networking_outreach_drafts.c.version.desc())
                    .limit(1).with_for_update()
                ).scalar_one_or_none()
                values = {
                    "id": uuid4().hex,
                    "profile_id": profile_id,
                    "job_id": job_id,
                    "version": (latest_version or 0) + 1,
                    "profile_version": profile["version"],
                    "job_fingerprint": content["job_fingerprint"],
                    "request_id": request_id,
                    "payload_fingerprint": fingerprint,
                    "content": deepcopy(content),
                    "created_at": datetime.now(timezone.utc),
                }
                connection.execute(networking_outreach_drafts.insert().values(**values))
                inserted = connection.execute(
                    select(networking_outreach_drafts).where(
                        networking_outreach_drafts.c.id == values["id"])
                ).mappings().one()
                return _row(inserted)
        except NetworkingOutreachRepositoryError:
            raise
        except Exception as error:
            raise NetworkingOutreachRepositoryError(
                "DRAFT_PERSISTENCE_FAILED", "Networking draft could not be persisted"
            ) from error

    def list_versions(self, profile_id: str, job_id: str) -> list[dict]:
        with self.store.engine.connect() as connection:
            rows = connection.execute(
                select(networking_outreach_drafts)
                .where(networking_outreach_drafts.c.profile_id == profile_id,
                       networking_outreach_drafts.c.job_id == job_id)
                .order_by(networking_outreach_drafts.c.version)
            ).mappings().all()
        return [_row(row) for row in rows]

    def get_version(self, profile_id: str, job_id: str, draft_id: str) -> dict | None:
        with self.store.engine.connect() as connection:
            row = connection.execute(
                select(networking_outreach_drafts).where(
                    networking_outreach_drafts.c.profile_id == profile_id,
                    networking_outreach_drafts.c.job_id == job_id,
                    networking_outreach_drafts.c.id == draft_id)
            ).mappings().one_or_none()
        return _row(row) if row is not None else None
