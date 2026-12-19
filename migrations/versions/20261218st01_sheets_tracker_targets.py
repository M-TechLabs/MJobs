"""Persist optional profile-scoped append-only Sheets tracker targets."""

import sqlalchemy as sa
from alembic import op


revision = "20261218st01"
down_revision = "20261216fs01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sheets_tracker_targets",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("spreadsheet_id", sa.String(length=128), nullable=False),
        sa.Column("sheet_name", sa.String(length=128), nullable=False),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["career_profiles.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("profile_id", name="uq_sheets_tracker_target_profile"),
        sa.CheckConstraint("length(spreadsheet_id) BETWEEN 1 AND 128",
                           name="ck_sheets_tracker_target_spreadsheet_id"),
        sa.CheckConstraint("length(sheet_name) BETWEEN 1 AND 128",
                           name="ck_sheets_tracker_target_sheet_name"),
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(
            sa.text("SELECT 1 FROM sheets_tracker_targets LIMIT 1")).first():
        raise RuntimeError("Refusing to discard Google Sheets tracker targets")
    op.drop_table("sheets_tracker_targets")
