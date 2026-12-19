"""Persist versioned ATS resume compatibility profiles and canonical evidence."""

import sqlalchemy as sa
from alembic import op

revision = "20261218ac01"
down_revision = "20261216fs01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ats_compatibility_profiles",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("scope_key", sa.String(length=32), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("effective_from", sa.String(length=10), nullable=False),
        sa.Column("expires_on", sa.String(length=10), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "scope_key", "version", name="uq_ats_compat_profile_scope_version"
        ),
        sa.CheckConstraint(
            "length(id) BETWEEN 1 AND 128", name="ck_ats_compat_profile_id_length"
        ),
        sa.CheckConstraint(
            "length(version) BETWEEN 1 AND 64",
            name="ck_ats_compat_profile_version_length",
        ),
        sa.CheckConstraint(
            "length(effective_from) = 10 AND length(expires_on) = 10 "
            "AND effective_from <= expires_on",
            name="ck_ats_compat_profile_dates",
        ),
    )
    op.create_table(
        "ats_compatibility_profile_evidence",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column(
            "profile_id",
            sa.String(length=128),
            sa.ForeignKey("ats_compatibility_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("evidence_id", sa.String(length=128), nullable=False),
        sa.Column("source", sa.String(length=500), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "profile_id", "evidence_id", name="uq_ats_compat_evidence_profile_id"
        ),
        sa.CheckConstraint(
            "length(sha256) = 64", name="ck_ats_compat_evidence_digest_length"
        ),
    )


def downgrade():
    connection = op.get_bind()
    for table in ("ats_compatibility_profile_evidence", "ats_compatibility_profiles"):
        if connection.execute(
            sa.text(f"SELECT 1 FROM {table} LIMIT 1")
        ).first():
            raise RuntimeError(
                "Refusing to discard ATS resume compatibility profiles and evidence; "
                "restore a verified backup for intentional rollback"
            )
    op.drop_table("ats_compatibility_profile_evidence")
    op.drop_table("ats_compatibility_profiles")
