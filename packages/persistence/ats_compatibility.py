"""Durable, versioned ATS resume compatibility profiles and evidence bytes.

ATS compatibility knowledge is application-owned, immutable configuration.  The
rows are global to the workspace (not applicant profile data), but every API
read and document evaluation is still scoped to one applicant profile and its
owned resume bytes.  Evidence content is stored next to its recorded SHA-256 so
the pure evaluator can re-verify the exact canonical bytes on every read.
"""

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    JSON,
    LargeBinary,
    String,
    Table,
    UniqueConstraint,
)

from packages.persistence.models import metadata

TABLE_NAME = "ats_compatibility_profiles"
EVIDENCE_TABLE_NAME = "ats_compatibility_profile_evidence"

if TABLE_NAME not in metadata.tables:
    ats_compatibility_profiles = Table(
        TABLE_NAME,
        metadata,
        Column("id", String(128), primary_key=True),
        Column("scope_key", String(32), nullable=False),
        Column("provider", String(32)),
        Column("version", String(64), nullable=False),
        Column("effective_from", String(10), nullable=False),
        Column("expires_on", String(10), nullable=False),
        Column("rules", JSON, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        UniqueConstraint("scope_key", "version", name="uq_ats_compat_profile_scope_version"),
        CheckConstraint("length(id) BETWEEN 1 AND 128", name="ck_ats_compat_profile_id_length"),
        CheckConstraint("length(version) BETWEEN 1 AND 64", name="ck_ats_compat_profile_version_length"),
        CheckConstraint(
            "length(effective_from) = 10 AND length(expires_on) = 10 AND effective_from <= expires_on",
            name="ck_ats_compat_profile_dates",
        ),
    )
else:
    ats_compatibility_profiles = metadata.tables[TABLE_NAME]

if EVIDENCE_TABLE_NAME not in metadata.tables:
    ats_compatibility_profile_evidence = Table(
        EVIDENCE_TABLE_NAME,
        metadata,
        Column("id", String(128), primary_key=True),
        Column(
            "profile_id",
            ForeignKey("ats_compatibility_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        Column("evidence_id", String(128), nullable=False),
        Column("source", String(500), nullable=False),
        Column("sha256", String(64), nullable=False),
        Column("content", LargeBinary, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        UniqueConstraint("profile_id", "evidence_id", name="uq_ats_compat_evidence_profile_id"),
        CheckConstraint("length(sha256) = 64", name="ck_ats_compat_evidence_digest_length"),
    )
else:
    ats_compatibility_profile_evidence = metadata.tables[EVIDENCE_TABLE_NAME]
