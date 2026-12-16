"""Persist shared AI monetary budget holds and scope totals.

Revision ID: 20261215ai02
Revises: 20261214ms01
"""
from alembic import op
import sqlalchemy as sa


revision = "20261215ai02"
down_revision = "20261214ms01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ai_budget_scope_totals",
        sa.Column("scope_key", sa.String(64), primary_key=True),
        sa.Column("settled_micros", sa.BigInteger(), nullable=False),
        sa.Column("held_micros", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "ai_budget_holds",
        sa.Column("owner_token", sa.String(200), primary_key=True),
        sa.Column("scope_key", sa.String(64), primary_key=True),
        sa.Column("liability_micros", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("settled_micros", sa.BigInteger(), nullable=True),
    )
    op.create_index(
        "ix_ai_budget_holds_scope_key",
        "ai_budget_holds", ["scope_key"],
    )


def downgrade():
    connection = op.get_bind()
    # Any retained row is budget history or outstanding liability: held,
    # uncertain, refunded, and zero-cost settled audit rows included. Only an
    # empty ledger may be rolled back, so no recorded spend is silently dropped.
    if connection.execute(sa.text(
        "SELECT 1 FROM ai_budget_holds LIMIT 1"
    )).first() or connection.execute(sa.text(
        "SELECT 1 FROM ai_budget_scope_totals LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard retained shared AI budget history or liability"
        )

    op.drop_index(
        "ix_ai_budget_holds_scope_key",
        table_name="ai_budget_holds",
    )
    op.drop_table("ai_budget_holds")
    op.drop_table("ai_budget_scope_totals")
