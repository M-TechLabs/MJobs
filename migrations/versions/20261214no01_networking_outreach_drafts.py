"""Persist immutable, profile/job-scoped networking outreach drafts."""

from alembic import op
import sqlalchemy as sa


revision = "20261214no01"
down_revision = "20261214le01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "networking_outreach_drafts",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128), nullable=False),
        sa.Column("job_id", sa.String(length=128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("profile_version", sa.String(length=64), nullable=False),
        sa.Column("job_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("payload_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["career_profiles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["job_id"], ["canonical_jobs.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("profile_id", "job_id", "version",
                            name="uq_networking_outreach_profile_job_version"),
        sa.UniqueConstraint("profile_id", "job_id", "request_id",
                            name="uq_networking_outreach_profile_job_request"),
        sa.CheckConstraint("version > 0", name="ck_networking_outreach_version_positive"),
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(
            sa.text("SELECT 1 FROM networking_outreach_drafts LIMIT 1")).first():
        raise RuntimeError("Refusing to discard networking outreach draft history")
    op.drop_table("networking_outreach_drafts")
