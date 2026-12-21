"""Serialize tracker syncs by shared spreadsheet and worksheet."""

import sqlalchemy as sa
from alembic import op


revision = "20261220st02"
down_revision = "20261219mh01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sheets_tracker_sync_locks",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("resource_key", sa.String(length=64), nullable=False),
        sa.UniqueConstraint("resource_key", name="uq_sheets_tracker_sync_lock_key"),
    )


def downgrade():
    op.drop_table("sheets_tracker_sync_locks")
