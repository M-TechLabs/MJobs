"""Add per-tier answer confidence thresholds and exact answer approvals.

Revision ID: 20261224aa01
Revises: 20261223ak01
"""
from alembic import op
import sqlalchemy as sa


revision = "20261224aa01"
down_revision = "20261223ak01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "profile_answer_confidence_policies",
        sa.Column("tier_thresholds", sa.JSON(), nullable=True),
    )
    op.create_table(
        "application_answer_approvals",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("profile_id", sa.String(128),
                  sa.ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("question_key", sa.Text(), nullable=False),
        sa.Column("answer_text", sa.Text(), nullable=False),
        sa.Column("fact_ids", sa.JSON(), nullable=False),
        sa.Column("facts_sha256", sa.String(64), nullable=False),
        sa.Column("approved_at", sa.String(64), nullable=False),
    )
    op.create_index("ix_application_answer_approvals_profile",
                    "application_answer_approvals", ["profile_id"])


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
        "SELECT 1 FROM application_answer_approvals LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard recorded answer approvals; "
            "restore a verified backup for intentional rollback"
        )
    if connection.execute(sa.text(
        "SELECT 1 FROM profile_answer_confidence_policies "
        "WHERE tier_thresholds IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard saved per-tier answer confidence thresholds; "
            "restore a verified backup for intentional rollback"
        )
    op.drop_table("application_answer_approvals")
    op.drop_column("profile_answer_confidence_policies", "tier_thresholds")
