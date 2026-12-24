"""Persist immutable, versioned application kit manifests.

Revision ID: 20261223ak01
Revises: 20261222au01
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261223ak01"
down_revision: Union[str, Sequence[str], None] = "20261222au01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "application_kit_manifests",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column(
            "application_id",
            sa.String(length=128),
            sa.ForeignKey("applications.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "profile_id",
            sa.String(length=128),
            sa.ForeignKey("career_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("manifest_version", sa.Integer(), nullable=False),
        sa.Column("manifest_id", sa.String(length=64), nullable=False),
        sa.Column("profile_version", sa.String(length=64), nullable=False),
        sa.Column(
            "job_id",
            sa.String(length=128),
            sa.ForeignKey("canonical_jobs.id"),
            nullable=False,
        ),
        sa.Column("job_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.UniqueConstraint(
            "application_id", "manifest_version",
            name="uq_application_kit_manifest_version",
        ),
        sa.CheckConstraint(
            "manifest_version >= 1",
            name="ck_application_kit_manifest_version_positive",
        ),
        sa.CheckConstraint(
            "length(manifest_id) = 64",
            name="ck_application_kit_manifest_identity_length",
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.execute(sa.text(
            "SELECT 1 FROM application_kit_manifests LIMIT 1")).first():
        raise RuntimeError(
            "Refusing to discard application kit manifests; restore a verified backup "
            "for intentional rollback"
        )
    op.drop_table("application_kit_manifests")
