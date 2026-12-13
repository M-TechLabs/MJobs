"""Store optional monotonic elapsed durations on global and company sources.

Revision ID: 20261213sh02
Revises: 20261213sh01
"""
from alembic import op
import sqlalchemy as sa


revision = "20261213sh02"
down_revision = "20261213sh01"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("job_sources") as batch:
        batch.add_column(sa.Column("last_collection_duration_ms", sa.Integer(), nullable=True))
        batch.create_check_constraint(
            "ck_job_source_collection_duration_nonnegative",
            "last_collection_duration_ms IS NULL OR last_collection_duration_ms >= 0",
        )
        batch.create_check_constraint(
            "ck_job_source_collection_duration_with_snapshot",
            "last_collection_duration_ms IS NULL OR last_collection_at IS NOT NULL",
        )
    with op.batch_alter_table("company_source_monitoring") as batch:
        batch.add_column(sa.Column("last_collection_duration_ms", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("last_collection_new_postings", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("last_collection_duplicates", sa.Integer(), nullable=True))
        batch.create_check_constraint(
            "company_source_monitoring_duration_nonnegative",
            "last_collection_duration_ms IS NULL OR last_collection_duration_ms >= 0",
        )
        batch.create_check_constraint(
            "company_source_monitoring_duration_with_completed",
            "last_collection_duration_ms IS NULL OR completed_operation_id IS NOT NULL",
        )
        batch.create_check_constraint(
            "company_source_monitoring_new_nonnegative",
            "last_collection_new_postings IS NULL OR last_collection_new_postings >= 0",
        )
        batch.create_check_constraint(
            "company_source_monitoring_new_with_completed",
            "last_collection_new_postings IS NULL OR completed_operation_id IS NOT NULL",
        )
        batch.create_check_constraint(
            "company_source_monitoring_dupes_nonnegative",
            "last_collection_duplicates IS NULL OR last_collection_duplicates >= 0",
        )
        batch.create_check_constraint(
            "company_source_monitoring_dupes_with_completed",
            "last_collection_duplicates IS NULL OR completed_operation_id IS NOT NULL",
        )


def downgrade():
    connection = op.get_bind()
    if (connection.execute(sa.text(
            "SELECT 1 FROM job_sources WHERE last_collection_duration_ms IS NOT NULL LIMIT 1"
        )).first()
            or connection.execute(sa.text(
                "SELECT 1 FROM company_source_monitoring WHERE last_collection_duration_ms IS NOT NULL LIMIT 1"
            )).first()):
        raise RuntimeError("Refusing to discard source collection duration evidence")
    if connection.execute(sa.text(
        "SELECT 1 FROM company_source_monitoring "
        "WHERE last_collection_new_postings IS NOT NULL "
        "OR last_collection_duplicates IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError("Refusing to discard company source collection count evidence")
    with op.batch_alter_table("company_source_monitoring") as batch:
        batch.drop_constraint("company_source_monitoring_dupes_with_completed", type_="check")
        batch.drop_constraint("company_source_monitoring_dupes_nonnegative", type_="check")
        batch.drop_constraint("company_source_monitoring_new_with_completed", type_="check")
        batch.drop_constraint("company_source_monitoring_new_nonnegative", type_="check")
        batch.drop_constraint("company_source_monitoring_duration_with_completed", type_="check")
        batch.drop_constraint("company_source_monitoring_duration_nonnegative", type_="check")
        batch.drop_column("last_collection_duplicates")
        batch.drop_column("last_collection_new_postings")
        batch.drop_column("last_collection_duration_ms")
    with op.batch_alter_table("job_sources") as batch:
        batch.drop_constraint("ck_job_source_collection_duration_with_snapshot", type_="check")
        batch.drop_constraint("ck_job_source_collection_duration_nonnegative", type_="check")
        batch.drop_column("last_collection_duration_ms")
