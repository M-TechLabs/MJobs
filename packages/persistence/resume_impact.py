"""Append-only revisions for profile/job-scoped resume impact review history."""

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Table,
    UniqueConstraint,
)

from packages.persistence.models import metadata

TABLE_NAME = "resume_impact_analysis_revisions"

# Guarded so that a test module which declared the same table earlier keeps its
# definition; both declare the identical schema.
if TABLE_NAME not in metadata.tables:
    Table(
        TABLE_NAME,
        metadata,
        Column("id", String(128), primary_key=True),
        Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        Column("job_id", ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
        Column("analysis_id", String(128), nullable=False),
        Column("revision", Integer, nullable=False),
        Column("profile_version", String(128), nullable=False),
        Column("job_fingerprint", String(128), nullable=False),
        Column("analyzer_version", Integer, nullable=False),
        Column("findings", JSON, nullable=False),
        Column("decisions", JSON, nullable=False),
        Column("request_id", String(128), nullable=False),
        Column("payload_fingerprint", String(64), nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        UniqueConstraint("profile_id", "job_id", "revision", name="uq_resume_impact_scope_revision"),
        UniqueConstraint("profile_id", "job_id", "request_id", name="uq_resume_impact_scope_request"),
    )
