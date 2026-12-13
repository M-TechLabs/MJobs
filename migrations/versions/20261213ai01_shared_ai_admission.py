"""Persist shared AI admission leases and rate windows.

Revision ID: 20261213ai01
Revises: 20261212sc01
"""
from alembic import op
import sqlalchemy as sa


revision = "20261213ai01"
down_revision = "20261212sc01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ai_admission_scope_locks",
        sa.Column("scope_key", sa.String(64), primary_key=True),
    )
    op.create_table(
        "ai_admission_leases",
        sa.Column("owner_token", sa.String(200), primary_key=True),
        sa.Column("workspace_key", sa.String(64), nullable=False),
        sa.Column("provider_key", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
    )
    op.create_index(
        "ix_ai_admission_leases_state_expires_at",
        "ai_admission_leases", ["state", "expires_at"],
    )
    op.create_table(
        "ai_admission_lease_scopes",
        sa.Column("owner_token", sa.String(200), primary_key=True),
        sa.Column("scope_key", sa.String(64), primary_key=True),
        sa.Column("window_id", sa.Integer(), nullable=False),
        sa.Column("rate_enabled", sa.Integer(), nullable=False),
        sa.Column("dispatched", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_ai_admission_lease_scopes_scope_key",
        "ai_admission_lease_scopes", ["scope_key"],
    )
    op.create_table(
        "ai_admission_rate_windows",
        sa.Column("scope_key", sa.String(64), primary_key=True),
        sa.Column("window_id", sa.Integer(), primary_key=True),
        sa.Column("reserved", sa.Integer(), nullable=False),
        sa.Column("dispatched", sa.Integer(), nullable=False),
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
        "SELECT 1 FROM ai_admission_leases "
        "WHERE state IN ('active', 'dispatched') LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard active or dispatched shared AI admission ledger"
        )

    op.drop_table("ai_admission_rate_windows")
    op.drop_index(
        "ix_ai_admission_lease_scopes_scope_key",
        table_name="ai_admission_lease_scopes",
    )
    op.drop_table("ai_admission_lease_scopes")
    op.drop_index(
        "ix_ai_admission_leases_state_expires_at",
        table_name="ai_admission_leases",
    )
    op.drop_table("ai_admission_leases")
    op.drop_table("ai_admission_scope_locks")
