"""Link source-candidate integration states to durable collection evidence."""
from alembic import op
import sqlalchemy as sa


revision = "20261212sc01"
down_revision = "20261210ss01"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("source_candidates") as batch:
        batch.add_column(sa.Column("integration_observation_id", sa.String(128), nullable=True))
        batch.create_foreign_key(
            "fk_source_candidate_integration_observation",
            "source_quality_observations", ["integration_observation_id"], ["id"],
        )
    with op.batch_alter_table("source_candidate_reviews") as batch:
        batch.add_column(sa.Column("integration_observation_id", sa.String(128), nullable=True))
        batch.create_foreign_key(
            "fk_source_candidate_review_integration_observation",
            "source_quality_observations", ["integration_observation_id"], ["id"],
        )
    op.create_index(
        "ix_source_candidates_integration_observation_id",
        "source_candidates", ["integration_observation_id"],
    )
    op.create_index(
        "ix_source_candidate_reviews_integration_observation_id",
        "source_candidate_reviews", ["integration_observation_id"],
    )


def downgrade():
    connection = op.get_bind()
    if (connection.execute(sa.text(
            "SELECT 1 FROM source_candidates WHERE integration_observation_id IS NOT NULL LIMIT 1"
    )).first() or connection.execute(sa.text(
            "SELECT 1 FROM source_candidate_reviews "
            "WHERE integration_observation_id IS NOT NULL LIMIT 1"
    )).first()):
        raise RuntimeError(
            "Refusing to discard source-candidate integration evidence links"
        )
    op.drop_index(
        "ix_source_candidate_reviews_integration_observation_id",
        table_name="source_candidate_reviews",
    )
    op.drop_index(
        "ix_source_candidates_integration_observation_id",
        table_name="source_candidates",
    )
    with op.batch_alter_table("source_candidate_reviews") as batch:
        batch.drop_constraint(
            "fk_source_candidate_review_integration_observation", type_="foreignkey",
        )
        batch.drop_column("integration_observation_id")
    with op.batch_alter_table("source_candidates") as batch:
        batch.drop_constraint(
            "fk_source_candidate_integration_observation", type_="foreignkey",
        )
        batch.drop_column("integration_observation_id")
