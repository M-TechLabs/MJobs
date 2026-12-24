"""Allow separately tracked applications for evidence-proven distinct channels.

Revision ID: 20261223ac01
Revises: 20261223ak01
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa


revision = "20261223ac01"
down_revision = "20261223ak01"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # The original uniqueness constraint was unnamed; reflect it with a
        # deterministic name before replacing it with channel-aware uniqueness.
        with op.batch_alter_table(
            "applications",
            recreate="always",
            naming_convention={
                "uq": "uq_%(table_name)s_%(column_0_name)s_%(column_1_name)s",
            },
        ) as batch:
            batch.drop_constraint(
                "uq_applications_job_id_profile_id", type_="unique",
            )
            batch.create_unique_constraint(
                "uq_applications_job_profile_route",
                ["job_id", "profile_id", "route_id"],
            )
        return
    bind.execute(sa.text(
        "ALTER TABLE applications "
        "DROP CONSTRAINT IF EXISTS applications_job_id_profile_id_key"
    ))
    op.create_unique_constraint(
        "uq_applications_job_profile_route",
        "applications",
        ["job_id", "profile_id", "route_id"],
    )


def downgrade():
    bind = op.get_bind()
    duplicates = bind.execute(sa.text(
        "SELECT 1 FROM applications "
        "GROUP BY job_id, profile_id HAVING COUNT(*) > 1 LIMIT 1"
    )).first()
    if duplicates is not None:
        raise RuntimeError(
            "Refusing to discard separately tracked distinct channel applications"
        )
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(
            "applications",
            recreate="always",
            naming_convention={
                "uq": "uq_%(table_name)s_%(column_0_name)s_%(column_1_name)s",
            },
        ) as batch:
            batch.drop_constraint(
                "uq_applications_job_profile_route", type_="unique",
            )
            batch.create_unique_constraint(
                "uq_applications_job_id_profile_id",
                ["job_id", "profile_id"],
            )
        return
    bind.execute(sa.text(
        "ALTER TABLE applications "
        "DROP CONSTRAINT IF EXISTS uq_applications_job_profile_route"
    ))
    bind.execute(sa.text(
        "ALTER TABLE applications "
        "ADD CONSTRAINT applications_job_id_profile_id_key UNIQUE (job_id, profile_id)"
    ))
