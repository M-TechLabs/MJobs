"""Persist the sanitized source collection failure category.

Revision ID: 20261222sf01
Revises: 20261220st02
"""
from alembic import op
import sqlalchemy as sa


revision = "20261222sf01"
down_revision = "20261220st02"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("job_sources") as batch:
        batch.add_column(sa.Column("last_failure_kind", sa.String(16), nullable=True))
        batch.create_check_constraint(
            "ck_job_source_last_failure_kind",
            "last_failure_kind IS NULL OR last_failure_kind IN ('STRUCTURAL', 'RETRYABLE')",
        )


def downgrade():
    with op.batch_alter_table("job_sources") as batch:
        batch.drop_constraint("ck_job_source_last_failure_kind", type_="check")
        batch.drop_column("last_failure_kind")
