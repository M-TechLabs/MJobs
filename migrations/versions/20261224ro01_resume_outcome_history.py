"""Preserve resume outcome report revisions, tombstones and applied dates.

Revision ID: 20261224ro01
Revises: 20261222sf01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261224ro01"
down_revision = "20261222sf01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("resume_outcome_bindings", sa.Column("applied_on", sa.String(10), nullable=True))
    op.add_column(
        "resume_outcome_bindings",
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column("resume_outcome_bindings", sa.Column("retracted_at", sa.String(64), nullable=True))
    op.add_column(
        "resume_outcome_events",
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column("resume_outcome_events", sa.Column("retracted_at", sa.String(64), nullable=True))
    op.execute(sa.text(
        "UPDATE resume_outcome_bindings SET applied_on = substr(reported_at, 1, 10) "
        "WHERE applied_on IS NULL"
    ))
    op.create_table(
        "resume_outcome_revisions",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("profile_id", sa.String(128),
                  sa.ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("application_id", sa.String(128), nullable=False),
        sa.Column("binding_id", sa.String(128), nullable=False),
        sa.Column("record_kind", sa.String(16), nullable=False),
        sa.Column("record_id", sa.String(128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.String(64), nullable=False),
        sa.UniqueConstraint("record_kind", "record_id", "revision",
                            name="uq_resume_outcome_revision"),
        sa.CheckConstraint("record_kind IN ('binding','event')",
                           name="ck_resume_outcome_revision_kind"),
        sa.CheckConstraint("action IN ('CORRECTED','RETRACTED')",
                           name="ck_resume_outcome_revision_action"),
        sa.CheckConstraint("revision > 0", name="ck_resume_outcome_revision_number"),
    )
    op.create_index("ix_resume_outcome_revisions_profile", "resume_outcome_revisions",
                    ["profile_id", "application_id", "created_at"])


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text("SELECT 1 FROM resume_outcome_revisions LIMIT 1")).first():
        raise RuntimeError(
            "Refusing to discard resume outcome revision history; restore a verified backup for intentional rollback"
        )
    if (connection.execute(sa.text(
            "SELECT 1 FROM resume_outcome_bindings WHERE retracted_at IS NOT NULL LIMIT 1"
    )).first() or connection.execute(sa.text(
            "SELECT 1 FROM resume_outcome_events WHERE retracted_at IS NOT NULL LIMIT 1"
    )).first()):
        raise RuntimeError(
            "Refusing to discard resume outcome retraction history; restore a verified backup for intentional rollback"
        )
    if connection.execute(sa.text(
            "SELECT 1 FROM resume_outcome_bindings "
            "WHERE applied_on IS NOT NULL "
            "AND applied_on <> substr(reported_at, 1, 10) LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard user-chosen applied dates; restore a verified backup for intentional rollback"
        )
    op.drop_index("ix_resume_outcome_revisions_profile", table_name="resume_outcome_revisions")
    op.drop_table("resume_outcome_revisions")
    op.drop_column("resume_outcome_events", "retracted_at")
    op.drop_column("resume_outcome_events", "revision")
    op.drop_column("resume_outcome_bindings", "retracted_at")
    op.drop_column("resume_outcome_bindings", "revision")
    op.drop_column("resume_outcome_bindings", "applied_on")
