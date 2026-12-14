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


def _backfilled_components(components):
    if isinstance(components, str):
        try:
            components = json.loads(components)
        except (TypeError, ValueError):
            return None
    if type(components) is not dict:
        return None
    coverage = components.get("skill_evidence_coverage")
    if type(coverage) is not dict:
        return None
    value = coverage.get("possible_weight")
    percentage = coverage.get("percentage")
    if (type(value) not in (int, float) or value != 0
            or type(percentage) not in (int, float) or percentage != 0):
        return None
    updated = dict(components)
    updated_coverage = dict(coverage)
    updated_coverage["percentage"] = None
    updated["skill_evidence_coverage"] = updated_coverage
    return updated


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
        eligible_rows = [(row["id"], _backfilled_components(row["components"]))
                         for row in rows]
        for match_id, components in eligible_rows:
            if components is not None:
                connection.execute(
                    sa.update(_MATCHES)
                    .where(_MATCHES.c.id == match_id, _MATCHES.c.score == 0)
                    .values(score=None, components=components)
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
