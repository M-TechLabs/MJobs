"""Persist profile-scoped verified route discovery reviews."""

import sqlalchemy as sa
from alembic import op


revision = "20261216vr01"
down_revision = "20261216sr01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "verified_route_discovery_intents",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("profile_id", sa.String(length=128),
                  sa.ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("profile_version", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.String(length=128),
                  sa.ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_id", sa.String(length=128),
                  sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_route_id", sa.String(length=128),
                  sa.ForeignKey("application_routes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("destination_route_id", sa.String(length=128),
                  sa.ForeignKey("application_routes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("tenant", sa.String(length=128), nullable=False),
        sa.Column("route_snapshot", sa.JSON(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("origin_snapshot", sa.JSON()),
        sa.Column("operation_id", sa.String(length=128),
                  sa.ForeignKey("worker_operations.id")),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.UniqueConstraint("profile_id", "request_id",
                            name="uq_verified_route_discovery_profile_request"),
        sa.UniqueConstraint("profile_id", "profile_version", "job_id",
                            "source_route_id", "destination_route_id",
                            name="uq_verified_route_discovery_profile_route_pair"),
        sa.CheckConstraint(
            "state IN ('NEEDS_ORIGIN_REVIEW', 'QUEUED', 'DISMISSED', 'COALESCED')",
            name="ck_verified_route_discovery_state_valid",
        ),
        sa.CheckConstraint("revision >= 1",
                           name="ck_verified_route_discovery_revision_positive"),
        sa.CheckConstraint("source_route_id <> destination_route_id",
                           name="ck_verified_route_discovery_routes_distinct"),
    )
    op.create_index(
        "ix_verified_route_discovery_job_state",
        "verified_route_discovery_intents",
        ["job_id", "state"],
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
            "SELECT 1 FROM verified_route_discovery_intents LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard verified route discovery review history; "
            "restore a verified backup for intentional rollback"
        )
    op.drop_index(
        "ix_verified_route_discovery_job_state",
        table_name="verified_route_discovery_intents",
    )
    op.drop_table("verified_route_discovery_intents")
