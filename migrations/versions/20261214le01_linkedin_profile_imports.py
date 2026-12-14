"""Store profile-owned LinkedIn export identities and staged claims."""

from alembic import op
import sqlalchemy as sa

revision = "20261214le01"
down_revision = "20261214pc01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "linkedin_profile_imports",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("profile_id", sa.String(128), nullable=False),
        sa.Column("filename", sa.String(200), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_key", sa.String(128), nullable=False),
        sa.Column("created_at", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["career_profiles.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("profile_id", "sha256", name="uq_linkedin_import_profile_digest"),
        sa.CheckConstraint("size_bytes BETWEEN 1 AND 10485760", name="ck_linkedin_import_size"),
        sa.CheckConstraint("length(sha256) = 64", name="ck_linkedin_import_digest"),
    )
    op.create_index("ix_linkedin_import_profile_created", "linkedin_profile_imports",
                    ["profile_id", "created_at"])

    op.create_table(
        "linkedin_profile_import_claims",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("import_id", sa.String(128), nullable=False),
        sa.Column("section", sa.String(64), nullable=False),
        sa.Column("source_file", sa.String(200), nullable=False),
        sa.Column("source_field", sa.String(128), nullable=False),
        sa.Column("source_row", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("original_text", sa.Text(), nullable=False),
        sa.Column("reviewed_text", sa.Text()),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("fact_id", sa.String(128)),
        sa.Column("decision_token", sa.String(64)),
        sa.Column("expected_profile_version", sa.String(64)),
        sa.Column("created_at", sa.String(64), nullable=False),
        sa.Column("reviewed_at", sa.String(64)),
        sa.ForeignKeyConstraint(["import_id"], ["linkedin_profile_imports.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("import_id", "source_file", "source_row", "source_field",
                            name="uq_linkedin_claim_source"),
        sa.CheckConstraint("source_row >= 2", name="ck_linkedin_claim_source_row"),
        sa.CheckConstraint("length(trim(original_text)) BETWEEN 1 AND 4000",
                           name="ck_linkedin_claim_original_text"),
        sa.CheckConstraint("reviewed_text IS NULL OR length(trim(reviewed_text)) BETWEEN 1 AND 4000",
                           name="ck_linkedin_claim_reviewed_text"),
        sa.CheckConstraint(
            "(state = 'PENDING' AND fact_id IS NULL AND decision_token IS NULL "
            "AND expected_profile_version IS NULL AND reviewed_at IS NULL) OR "
            "(state IN ('APPROVING', 'APPROVED') AND fact_id IS NOT NULL AND decision_token IS NOT NULL "
            "AND expected_profile_version IS NOT NULL AND reviewed_text IS NOT NULL AND "
            "((state = 'APPROVING' AND reviewed_at IS NULL) OR "
            "(state = 'APPROVED' AND reviewed_at IS NOT NULL))) OR "
            "(state = 'REJECTED' AND fact_id IS NULL AND decision_token IS NULL "
            "AND expected_profile_version IS NULL AND reviewed_at IS NOT NULL)",
            name="ck_linkedin_claim_review_state",
        ),
    )


def downgrade():
    connection = op.get_bind()
    for statement in (
        "SELECT 1 FROM linkedin_profile_import_claims LIMIT 1",
        "SELECT 1 FROM linkedin_profile_imports LIMIT 1",
    ):
        if connection.execute(sa.text(statement)).first():
            raise RuntimeError("Refusing to discard LinkedIn profile imports or claim history")
    op.drop_table("linkedin_profile_import_claims")
    op.drop_table("linkedin_profile_imports")
