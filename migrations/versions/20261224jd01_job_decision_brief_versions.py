"""Retain immutable job decision brief versions (MJ-REF-053, #464).

Revision ID: 20261224jd01
Revises: 20261224ro01
"""
import sqlalchemy as sa
from alembic import op

revision = "20261224jd01"
down_revision = "20261224ro01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "job_decision_brief_versions",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("profile_id", sa.String(128), sa.ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.String(128), sa.ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_version", sa.String(64), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("profile_version", sa.String(64), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("brief", sa.JSON(), nullable=False),
        sa.Column("recorded_at", sa.String(64), nullable=False),
        sa.UniqueConstraint("profile_id", "job_id", "sequence", name="uq_job_decision_brief_scope_sequence"),
        sa.UniqueConstraint(
            "profile_id", "job_id", "source_version", "profile_version", "content_sha256",
            name="uq_job_decision_brief_version_identity",
        ),
        sa.CheckConstraint("sequence >= 1", name="ck_job_decision_brief_sequence"),
        sa.CheckConstraint("schema_version >= 1", name="ck_job_decision_brief_schema_version"),
        sa.CheckConstraint(
            "length(source_version) = 64 AND length(source_sha256) = 64 "
            "AND length(profile_version) = 64 AND length(content_sha256) = 64",
            name="ck_job_decision_brief_hashes",
        ),
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text("SELECT 1 FROM job_decision_brief_versions LIMIT 1")).first():
        raise RuntimeError(
            "Refusing to discard retained job decision brief versions; restore a verified backup for intentional rollback"
        )
    op.drop_table("job_decision_brief_versions")
