"""Index audit events for company-source history and profile enrollment lookups.

Revision ID: 20261222au01
Revises: 20261221cp01
"""
from alembic import op


revision = "20261222au01"
down_revision = "20261221cp01"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_audit_events_action_entity_timestamp"


def upgrade():
    # Leading action equality lets the company-source history and profile
    # enrollment queries skip unrelated audit actions without a full scan.
    op.create_index(INDEX_NAME, "audit_events", ["action", "entity_id", "timestamp"])


def downgrade():
    op.drop_index(INDEX_NAME, table_name="audit_events")
