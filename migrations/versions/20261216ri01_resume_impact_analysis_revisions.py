"""Persist append-only resume impact analysis revisions and decisions."""

import sqlalchemy as sa
from alembic import op

revision = "20261216ri01"
down_revision = "20261215ai02"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "resume_impact_analysis_revisions",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("profile_id", sa.String(128), sa.ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.String(128), sa.ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("analysis_id", sa.String(128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("profile_version", sa.String(128), nullable=False),
        sa.Column("job_fingerprint", sa.String(128), nullable=False),
        sa.Column("analyzer_version", sa.Integer(), nullable=False),
        sa.Column("findings", sa.JSON(), nullable=False),
        sa.Column("decisions", sa.JSON(), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("payload_fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("profile_id", "job_id", "revision", name="uq_resume_impact_scope_revision"),
        sa.UniqueConstraint("profile_id", "job_id", "request_id", name="uq_resume_impact_scope_request"),
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text("SELECT 1 FROM resume_impact_analysis_revisions LIMIT 1")).first():
        raise RuntimeError("Refusing to discard resume impact review history; restore a verified backup for intentional rollback")
    op.drop_table("resume_impact_analysis_revisions")
