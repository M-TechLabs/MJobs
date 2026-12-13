"""Bind supported source observations to their exact persisted posting.

Revision ID: 20261213sc02
Revises: 20261213sh02
"""
from alembic import op
import sqlalchemy as sa


revision = "20261213sc02"
down_revision = "20261213sh02"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("source_candidate_observations") as batch:
        batch.add_column(sa.Column("posting_id", sa.String(length=128), nullable=True))
        batch.create_foreign_key(
            "fk_source_candidate_observations_posting_id_job_postings",
            "job_postings", ["posting_id"], ["id"], ondelete="SET NULL",
        )
    op.create_index(
        "ix_source_candidate_observations_posting_id",
        "source_candidate_observations", ["posting_id"],
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
            "SELECT 1 FROM source_candidate_observations "
            "WHERE posting_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Refusing to discard exact source posting provenance")
    op.drop_index(
        "ix_source_candidate_observations_posting_id",
        table_name="source_candidate_observations",
    )
    with op.batch_alter_table("source_candidate_observations") as batch:
        batch.drop_constraint(
            "fk_source_candidate_observations_posting_id_job_postings",
            type_="foreignkey",
        )
        batch.drop_column("posting_id")
