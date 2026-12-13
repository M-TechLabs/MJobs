"""Store a qualified last observed source collection count snapshot.

Revision ID: 20261213sh01
Revises: 20261213ai01
"""
from alembic import op
import sqlalchemy as sa


revision = "20261213sh01"
down_revision = "20261213ai01"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("job_sources") as batch:
        batch.add_column(sa.Column("last_collection_at", sa.String(64), nullable=True))
        batch.add_column(sa.Column("last_collection_new_postings", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("last_collection_duplicates", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("last_collection_rejected", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("last_collection_operation_id", sa.String(128), nullable=True))
        batch.add_column(sa.Column("last_collection_attempt", sa.Integer(), nullable=True))
        batch.create_check_constraint(
            "ck_job_source_collection_snapshot_complete",
            "(last_collection_at IS NULL AND last_collection_new_postings IS NULL AND "
            "last_collection_duplicates IS NULL AND last_collection_rejected IS NULL AND "
            "last_collection_operation_id IS NULL AND last_collection_attempt IS NULL) OR "
            "(last_collection_at IS NOT NULL AND last_collection_new_postings IS NOT NULL AND "
            "last_collection_duplicates IS NOT NULL AND last_collection_rejected IS NOT NULL AND "
            "last_collection_new_postings >= 0 AND last_collection_duplicates >= 0 AND "
            "last_collection_rejected >= 0)",
        )
        batch.create_check_constraint(
            "ck_job_source_collection_new_nonnegative",
            "last_collection_new_postings IS NULL OR last_collection_new_postings >= 0",
        )
        batch.create_check_constraint(
            "ck_job_source_collection_dupes_nonnegative",
            "last_collection_duplicates IS NULL OR last_collection_duplicates >= 0",
        )
        batch.create_check_constraint(
            "ck_job_source_collection_rejected_nonnegative",
            "last_collection_rejected IS NULL OR last_collection_rejected >= 0",
        )
        batch.create_check_constraint(
            "ck_job_source_collection_attempt_pair",
            "(last_collection_operation_id IS NULL AND last_collection_attempt IS NULL) OR "
            "(last_collection_operation_id IS NOT NULL AND last_collection_operation_id <> '' "
            "AND last_collection_attempt IS NOT NULL AND "
            "last_collection_attempt > 0)",
        )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
        "SELECT 1 FROM job_sources WHERE last_collection_at IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError("Refusing to discard source collection snapshot evidence")
    with op.batch_alter_table("job_sources") as batch:
        batch.drop_constraint("ck_job_source_collection_attempt_pair", type_="check")
        batch.drop_constraint("ck_job_source_collection_rejected_nonnegative", type_="check")
        batch.drop_constraint("ck_job_source_collection_dupes_nonnegative", type_="check")
        batch.drop_constraint("ck_job_source_collection_new_nonnegative", type_="check")
        batch.drop_constraint("ck_job_source_collection_snapshot_complete", type_="check")
        batch.drop_column("last_collection_attempt")
        batch.drop_column("last_collection_operation_id")
        batch.drop_column("last_collection_rejected")
        batch.drop_column("last_collection_duplicates")
        batch.drop_column("last_collection_new_postings")
        batch.drop_column("last_collection_at")
