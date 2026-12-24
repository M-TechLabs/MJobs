"""Durable tables for explicit resume-version reports and outcome observations."""

import hashlib
import json
import re

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
)

from packages.persistence.models import metadata

_TEXT_SHA256 = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def _identity(*parts) -> str:
    return hashlib.sha256(json.dumps(
        parts, ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()


def resume_variant_id(profile_id: str, binding_id: str, document_sha256) -> str:
    """Group exact resume text within one profile without exposing its raw digest."""
    hashes = document_sha256 if isinstance(document_sha256, dict) else {}
    text_digest = hashes.get("txt")
    if isinstance(text_digest, str) and _TEXT_SHA256.fullmatch(text_digest):
        return _identity("resume-variant-v1", profile_id, text_digest.lower())
    # Never merge records whose immutable snapshot cannot prove a shared variant.
    return _identity("resume-variant-unavailable-v1", profile_id, binding_id)


bindings = Table(
    "resume_outcome_bindings", metadata,
    Column("id", String(128), primary_key=True),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("application_id", String(128), nullable=False),
    Column("document_id", String(128), nullable=False),
    Column("document_version", Integer, nullable=False),
    Column("document_sha256", JSON, nullable=False),
    Column("variant_id", String(128), nullable=False),
    Column("reported_at", String(64), nullable=False),
    Column("applied_on", String(10), nullable=True),
    Column("request_id", String(64), nullable=False),
    Column("created_at", String(64), nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("retracted_at", String(64), nullable=True),
    UniqueConstraint("profile_id", "application_id", name="uq_resume_outcome_application"),
    CheckConstraint("document_version > 0", name="ck_resume_outcome_document_version"),
)

events = Table(
    "resume_outcome_events", metadata,
    Column("id", String(128), primary_key=True),
    Column("binding_id", ForeignKey("resume_outcome_bindings.id", ondelete="CASCADE"), nullable=False),
    Column("kind", String(32), nullable=False),
    Column("observed_at", String(64), nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("created_at", String(64), nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("retracted_at", String(64), nullable=True),
    UniqueConstraint("binding_id", "request_id", name="uq_resume_outcome_event_request"),
    CheckConstraint(
        "kind IN ('RESPONSE','SCREEN','INTERVIEW','OFFER','REJECTED','WITHDRAWN')",
        name="ck_resume_outcome_event_kind",
    ),
)

revisions = Table(
    "resume_outcome_revisions", metadata,
    Column("id", String(128), primary_key=True),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("application_id", String(128), nullable=False),
    Column("binding_id", String(128), nullable=False),
    Column("record_kind", String(16), nullable=False),
    Column("record_id", String(128), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("action", String(16), nullable=False),
    Column("snapshot", JSON, nullable=False),
    Column("created_at", String(64), nullable=False),
    UniqueConstraint("record_kind", "record_id", "revision",
                     name="uq_resume_outcome_revision"),
    CheckConstraint("record_kind IN ('binding','event')",
                    name="ck_resume_outcome_revision_kind"),
    CheckConstraint("action IN ('CORRECTED','RETRACTED')",
                    name="ck_resume_outcome_revision_action"),
    CheckConstraint("revision > 0", name="ck_resume_outcome_revision_number"),
)
Index("ix_resume_outcome_profile_time", bindings.c.profile_id, bindings.c.reported_at)
Index("ix_resume_outcome_binding_time", events.c.binding_id, events.c.observed_at)
Index("ix_resume_outcome_revisions_profile", revisions.c.profile_id,
      revisions.c.application_id, revisions.c.created_at)
