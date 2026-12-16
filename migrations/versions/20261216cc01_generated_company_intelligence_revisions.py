"""Persist immutable generated company intelligence revisions."""

import sqlalchemy as sa
from alembic import op


revision = "20261216cc01"
down_revision = "20261216ri01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "company_intelligence_revisions",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("company_id", sa.String(length=128),
                  sa.ForeignKey("companies.id"), nullable=False),
        sa.Column("company_source_id", sa.String(length=128),
                  sa.ForeignKey("company_job_sources.id"), nullable=False),
        sa.Column("profile_id", sa.String(length=128),
                  sa.ForeignKey("career_profiles.id"), nullable=False),
        sa.Column("profile_version", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_origin", sa.String(length=32), nullable=False,
                  server_default="GENERATED"),
        sa.Column("content_status", sa.String(length=16), nullable=False,
                  server_default="SOURCE_GROUNDED"),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("source_url", sa.String(length=2000), nullable=False),
        sa.Column("source_host", sa.String(length=253), nullable=False),
        sa.Column("verified_domain", sa.String(length=253), nullable=False),
        sa.Column("source_identity_method", sa.String(length=64), nullable=False),
        sa.Column("identity_status", sa.String(length=16), nullable=False,
                  server_default="VERIFIED"),
        sa.Column("source_snapshot", sa.JSON(), nullable=False),
        sa.Column("source_snapshot_sha256", sa.String(length=64), nullable=False),
        sa.Column("approved_fact_ids", sa.JSON(), nullable=False),
        sa.Column("approved_facts_sha256", sa.String(length=64), nullable=False),
        sa.Column("review_state", sa.String(length=16), nullable=False,
                  server_default="PENDING"),
        sa.Column("reviewed_at", sa.String(length=64)),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.UniqueConstraint("profile_id", "company_source_id", "revision",
                            name="uq_company_intelligence_source_revision"),
        sa.UniqueConstraint("profile_id", "company_source_id", "request_id",
                            name="uq_company_intelligence_source_request"),
        sa.CheckConstraint("revision >= 1",
                           name="ck_company_intelligence_revision_positive"),
        sa.CheckConstraint("content_origin = 'GENERATED'",
                           name="ck_company_intelligence_origin"),
        sa.CheckConstraint("content_status = 'SOURCE_GROUNDED'",
                           name="ck_company_intelligence_status"),
        sa.CheckConstraint("identity_status = 'VERIFIED'",
                           name="ck_company_intelligence_identity_status"),
        sa.CheckConstraint("length(content_sha256) = 64",
                           name="ck_company_intelligence_content_sha256"),
        sa.CheckConstraint("length(source_snapshot_sha256) = 64",
                           name="ck_company_intelligence_snapshot_sha256"),
        sa.CheckConstraint("length(approved_facts_sha256) = 64",
                           name="ck_company_intelligence_facts_sha256"),
        sa.CheckConstraint("review_state IN ('PENDING','APPROVED','REJECTED')",
                           name="ck_company_intelligence_review_state"),
        sa.CheckConstraint(
            "(review_state = 'PENDING' AND reviewed_at IS NULL) OR "
            "(review_state IN ('APPROVED','REJECTED') AND reviewed_at IS NOT NULL)",
            name="ck_company_intelligence_review_timestamp",
        ),
    )


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text(
            "SELECT 1 FROM company_intelligence_revisions LIMIT 1"
    )).first():
        raise RuntimeError(
            "Refusing to discard generated company intelligence revisions; "
            "restore a verified backup for intentional rollback"
        )
    op.drop_table("company_intelligence_revisions")
