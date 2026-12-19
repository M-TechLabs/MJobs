"""Add profile-scoped recruiter and hiring-manager contact proposals.

Revision ID: 20261218cp01
Revises: 20261216fs01
"""
from alembic import op
import sqlalchemy as sa


revision = "20261218cp01"
down_revision = "20261216fs01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "contact_proposals",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128), nullable=False),
        sa.Column("company_id", sa.String(length=128), nullable=False),
        sa.Column("company_purpose", sa.String(length=2000), nullable=False),
        sa.Column("job_id", sa.String(length=128), nullable=False),
        sa.Column("job_role", sa.String(length=2000), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("proposal_json", sa.Text(), nullable=False),
        sa.Column("disposition", sa.String(length=32), nullable=False),
        sa.Column("reviewed_at", sa.String(length=64)),
        sa.Column("crm_contact_id", sa.String(length=128)),
        sa.Column("expires_at", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["career_profiles.id"],
                                ondelete="CASCADE", name="fk_contact_proposals_profile"),
        sa.UniqueConstraint("profile_id", "request_id", "id",
                            name="uq_contact_proposals_profile_request_id"),
        sa.CheckConstraint("length(trim(profile_id)) BETWEEN 1 AND 128",
                           name="ck_contact_proposals_profile"),
        sa.CheckConstraint(
            "disposition IN ('AWAITING_USER_REVIEW', 'REVIEW_REQUIRED', 'USER_REVIEWED')",
            name="ck_contact_proposals_disposition"),
        sa.CheckConstraint("length(trim(request_id)) BETWEEN 1 AND 128",
                           name="ck_contact_proposals_request"),
    )
    op.create_index("ix_contact_proposals_profile_scope", "contact_proposals",
                    ["profile_id", "company_id", "job_id", "expires_at"])


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text("SELECT 1 FROM contact_proposals LIMIT 1")).first():
        raise RuntimeError("Refusing to discard contact proposal evidence or review history")
    op.drop_index("ix_contact_proposals_profile_scope", table_name="contact_proposals")
    op.drop_table("contact_proposals")
