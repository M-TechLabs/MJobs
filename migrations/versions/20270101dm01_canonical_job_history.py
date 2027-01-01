"""Separate captured job identity from current canonical membership."""
from alembic import op
import sqlalchemy as sa

revision = "20270101dm01"
down_revision = "20261223ac01"
branch_labels = None
depends_on = None

_REVISIONS = "job_description_revisions"
_ALIASES = "canonical_job_aliases"


def upgrade():
    op.create_table(
        _ALIASES,
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("canonical_job_id", sa.String(128), nullable=False),
        sa.ForeignKeyConstraint(["canonical_job_id"], ["canonical_jobs.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_canonical_job_aliases_canonical_job_id", _ALIASES, ["canonical_job_id"])
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(
            _REVISIONS,
            naming_convention={"fk": "fk_%(table_name)s_%(column_0_name)s"},
        ) as batch:
            batch.drop_constraint("fk_job_description_revisions_job_id", type_="foreignkey")
    else:
        op.drop_constraint("job_description_revisions_job_id_fkey", _REVISIONS, type_="foreignkey")


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM canonical_job_aliases LIMIT 1")).first():
        raise RuntimeError("Refusing to discard canonical job merge membership")
    with op.batch_alter_table(_REVISIONS) as batch:
        batch.create_foreign_key(
            "job_description_revisions_job_id_fkey", "canonical_jobs", ["job_id"], ["id"],
        )
    op.drop_table(_ALIASES)
