"""Represent unsupported skill-match scores as NULL.

Revision ID: 20261214ms01
Revises: 20261214am01
"""
import json

from alembic import op
import sqlalchemy as sa


revision = "20261214ms01"
down_revision = "20261214am01"
branch_labels = None
depends_on = None


_MATCHES = sa.table(
    "job_matches",
    sa.column("id", sa.String(length=128)),
    sa.column("score", sa.Float()),
    sa.column("components", sa.JSON()),
)


def _has_typed_zero_possible_weight(components):
    if isinstance(components, str):
        try:
            components = json.loads(components)
        except (TypeError, ValueError):
            return False
    if type(components) is not dict:
        return False
    coverage = components.get("skill_evidence_coverage")
    if type(coverage) is not dict:
        return False
    value = coverage.get("possible_weight")
    return type(value) in (int, float) and value == 0


def upgrade():
    with op.batch_alter_table("job_matches") as batch:
        batch.alter_column(
            "score", existing_type=sa.Float(), existing_nullable=False,
            nullable=True,
        )
    connection = op.get_bind()
    last_id = ""
    while True:
        rows = connection.execute(
            sa.select(_MATCHES.c.id, _MATCHES.c.components)
            .where(_MATCHES.c.score == 0, _MATCHES.c.id > last_id)
            .order_by(_MATCHES.c.id)
            .limit(500)
        ).mappings().all()
        if not rows:
            break
        last_id = rows[-1]["id"]
        eligible_ids = [row["id"] for row in rows
                        if _has_typed_zero_possible_weight(row["components"])]
        if eligible_ids:
            connection.execute(
                sa.update(_MATCHES)
                .where(_MATCHES.c.id.in_(eligible_ids), _MATCHES.c.score == 0)
                .values(score=None)
            )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.select(_MATCHES.c.id).where(
            _MATCHES.c.score.is_(None)).limit(1)).first():
        raise RuntimeError("Refusing to discard unsupported null job match scores")
    with op.batch_alter_table("job_matches") as batch:
        batch.alter_column(
            "score", existing_type=sa.Float(), existing_nullable=True,
            nullable=False,
        )
