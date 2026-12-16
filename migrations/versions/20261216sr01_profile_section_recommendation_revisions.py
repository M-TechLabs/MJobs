"""Persist immutable profile section recommendation revisions."""

import sqlalchemy as sa
from alembic import op


revision = "20261216sr01"
down_revision = "20261216cc01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "profile_section_recommendation_revisions",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128),
                  sa.ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("profile_version", sa.String(length=64), nullable=False),
        sa.Column("goal_snapshot", sa.JSON(), nullable=False),
        sa.Column("recommendations", sa.JSON(), nullable=False),
        sa.Column("decisions", sa.JSON(), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("payload_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("profile_id", "version",
                            name="uq_profile_section_recommendation_version"),
        sa.UniqueConstraint("profile_id", "request_id",
                            name="uq_profile_section_recommendation_request"),
        sa.CheckConstraint("version > 0",
                           name="ck_profile_section_recommendation_version_positive"),
    )
    op.create_index(
        "ix_profile_section_recommendation_profile_created",
        "profile_section_recommendation_revisions",
        ["profile_id", "created_at"],
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
            "SELECT 1 FROM profile_section_recommendation_revisions LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard profile section recommendation revisions; "
            "restore a verified backup for intentional rollback"
        )
    op.drop_index(
        "ix_profile_section_recommendation_profile_created",
        table_name="profile_section_recommendation_revisions",
    )
    op.drop_table("profile_section_recommendation_revisions")
