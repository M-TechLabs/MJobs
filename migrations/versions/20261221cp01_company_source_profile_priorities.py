"""Persist automatic source priorities per career profile.

Revision ID: 20261221cp01
Revises: 20261220st02
"""
from alembic import op
import sqlalchemy as sa


revision = "20261221cp01"
down_revision = "20261220st02"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "company_source_profile_priorities",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128), sa.ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_source_id", sa.String(length=128), sa.ForeignKey("company_job_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("priority", sa.String(length=32), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("evaluated_at", sa.String(length=64), nullable=False),
        sa.UniqueConstraint("profile_id", "company_source_id", name="uq_company_source_profile_priority"),
        sa.CheckConstraint("priority IN ('HIGH', 'NORMAL', 'LOW', 'DORMANT')",
                           name="ck_company_source_profile_priority_class"),
        sa.CheckConstraint("score >= 0 AND score <= 100", name="ck_company_source_profile_priority_score"),
    )
    op.create_index("ix_company_source_profile_priority_source",
                    "company_source_profile_priorities", ["company_source_id"])


def downgrade():
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT COUNT(*) FROM company_source_profile_priorities")).scalar_one()
    if count:
        raise RuntimeError("Refusing to discard profile-specific company source priorities")
    op.drop_index("ix_company_source_profile_priority_source", table_name="company_source_profile_priorities")
    op.drop_table("company_source_profile_priorities")
