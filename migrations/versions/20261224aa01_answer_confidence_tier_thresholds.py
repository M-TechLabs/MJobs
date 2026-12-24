"""Add configurable per-tier answer confidence thresholds.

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


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
        "SELECT 1 FROM profile_answer_confidence_policies "
        "WHERE tier_thresholds IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard saved per-tier answer confidence thresholds; "
            "restore a verified backup for intentional rollback"
        )
    op.drop_column("profile_answer_confidence_policies", "tier_thresholds")
