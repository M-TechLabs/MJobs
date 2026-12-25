"""Persist profile-scoped exact company-name confirmations for cover letters.

Revision ID: 20261225cn01
Revises: 20261224ro01
"""
from alembic import op
import sqlalchemy as sa


revision = "20261225cn01"
down_revision = "20261224ro01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "company_name_confirmations",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column(
            "profile_id",
            sa.String(length=128),
            sa.ForeignKey("career_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "company_id",
            sa.String(length=128),
            sa.ForeignKey("companies.id"),
            nullable=False,
        ),
        sa.Column("company_name", sa.String(length=200), nullable=False),
        sa.Column("job_id", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.UniqueConstraint(
            "profile_id", "company_id", name="uq_company_name_confirmation_scope",
        ),
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
            "SELECT 1 FROM company_name_confirmations LIMIT 1")).first():
        raise RuntimeError(
            "Refusing to discard profile-scoped company-name confirmations; "
            "restore a verified backup for intentional rollback"
        )
    op.drop_table("company_name_confirmations")
