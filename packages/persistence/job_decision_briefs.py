"""Append-only retained versions of persisted job decision briefs (MJ-REF-053)."""
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    String,
    Table,
    UniqueConstraint,
)

from packages.persistence.models import metadata


TABLE_NAME = "job_decision_brief_versions"

if TABLE_NAME in metadata.tables:
    job_decision_brief_versions = metadata.tables[TABLE_NAME]
else:
    job_decision_brief_versions = Table(
        TABLE_NAME,
        metadata,
        Column("id", String(128), primary_key=True),
        Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        Column("job_id", ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
        Column("source_version", String(64), nullable=False),
        Column("source_sha256", String(64), nullable=False),
        Column("profile_version", String(64), nullable=False),
        Column("content_sha256", String(64), nullable=False),
        Column("schema_version", Integer, nullable=False),
        Column("sequence", Integer, nullable=False),
        Column("brief", JSON, nullable=False),
        Column("recorded_at", String(64), nullable=False),
        UniqueConstraint(
            "profile_id", "job_id", "sequence",
            name="uq_job_decision_brief_scope_sequence",
        ),
        UniqueConstraint(
            "profile_id", "job_id", "source_version", "profile_version", "content_sha256",
            name="uq_job_decision_brief_version_identity",
        ),
        CheckConstraint("sequence >= 1", name="ck_job_decision_brief_sequence"),
        CheckConstraint("schema_version >= 1", name="ck_job_decision_brief_schema_version"),
        CheckConstraint(
            "length(source_version) = 64 AND length(source_sha256) = 64 "
            "AND length(profile_version) = 64 AND length(content_sha256) = 64",
            name="ck_job_decision_brief_hashes",
        ),
    )
