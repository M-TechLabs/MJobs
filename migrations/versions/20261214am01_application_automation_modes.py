"""Persist revisioned per-application automation mode selections."""

from alembic import op
import sqlalchemy as sa


revision = "20261214am01"
down_revision = "20261214no01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "application_automation_mode_changes",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128), nullable=False),
        sa.Column("application_id", sa.String(length=128), nullable=False),
        sa.Column("mode", sa.String(length=32), nullable=False),
        sa.Column("expected_revision", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["career_profiles.id"], ondelete="CASCADE",
                                name="fk_app_automation_mode_profile"),
        sa.ForeignKeyConstraint(["application_id"], ["applications.id"], ondelete="CASCADE",
                                name="fk_app_automation_mode_application"),
        sa.UniqueConstraint("profile_id", "application_id", "request_id",
                            name="uq_app_automation_mode_request"),
        sa.UniqueConstraint("application_id", "revision",
                            name="uq_app_automation_mode_revision"),
        sa.CheckConstraint(
            "mode IN ('MANUAL', 'ASSISTED', 'REVIEW_BEFORE_SUBMIT', 'AUTO_SUBMIT')",
            name="ck_app_automation_mode_valid"),
        sa.CheckConstraint("expected_revision >= 0",
                           name="ck_app_automation_expected_revision"),
        sa.CheckConstraint("revision >= 1", name="ck_app_automation_revision"),
        sa.CheckConstraint("length(trim(request_id)) BETWEEN 1 AND 128",
                           name="ck_app_automation_request_id"),
    )
    op.create_index(
        "ix_app_automation_mode_scope_revision",
        "application_automation_mode_changes",
        ["profile_id", "application_id", "revision"],
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
            "SELECT 1 FROM application_automation_mode_changes LIMIT 1")).first():
        raise RuntimeError("Refusing to discard application automation mode history")
    op.drop_index("ix_app_automation_mode_scope_revision",
                  table_name="application_automation_mode_changes")
    op.drop_table("application_automation_mode_changes")
