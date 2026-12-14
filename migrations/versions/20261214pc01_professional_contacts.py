"""Add profile-scoped professional contacts and linked history.

Revision ID: 20261214pc01
Revises: 20261213sc02
"""
from alembic import op
import sqlalchemy as sa


revision = "20261214pc01"
down_revision = "20261213sc02"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "professional_contacts",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("role", sa.String(length=200), nullable=False),
        sa.Column("organization", sa.String(length=200), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("normalized_identity_key", sa.String(length=64), nullable=False),
        sa.Column("source_type", sa.String(length=16), nullable=False),
        sa.Column("source_url", sa.String(length=2000)),
        sa.Column("follow_up_at", sa.String(length=64)),
        sa.Column("follow_up_state", sa.String(length=16), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("last_write_request_id", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["career_profiles.id"], ondelete="CASCADE",
                               name="fk_professional_contacts_profile"),
        sa.UniqueConstraint("profile_id", "id", name="uq_professional_contacts_profile_id"),
        sa.CheckConstraint("length(trim(name)) BETWEEN 1 AND 200", name="ck_professional_contacts_name"),
        sa.CheckConstraint("length(role) <= 200 AND length(organization) <= 200 AND length(email) <= 320",
                           name="ck_professional_contacts_identity_lengths"),
        sa.CheckConstraint("length(normalized_identity_key) = 64",
                           name="ck_professional_contacts_normalized_key"),
        sa.CheckConstraint("source_type IN ('USER_ENTERED', 'CITED_SOURCE')",
                           name="ck_professional_contacts_source_type"),
        sa.CheckConstraint("source_type <> 'CITED_SOURCE' OR source_url IS NOT NULL",
                           name="ck_professional_contacts_cited_source_url"),
        sa.CheckConstraint("follow_up_state IN ('NONE', 'PLANNED', 'DONE')",
                           name="ck_professional_contacts_follow_up_state"),
        sa.CheckConstraint("follow_up_state <> 'PLANNED' OR follow_up_at IS NOT NULL",
                           name="ck_professional_contacts_planned_follow_up_time"),
        sa.CheckConstraint("revision >= 1", name="ck_professional_contacts_revision"),
        sa.CheckConstraint("length(trim(last_write_request_id)) BETWEEN 1 AND 128",
                           name="ck_professional_contacts_last_request"),
    )
    op.create_index("ix_professional_contacts_profile_identity", "professional_contacts",
                    ["profile_id", "normalized_identity_key"])

    op.create_table(
        "professional_contact_links",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128), nullable=False),
        sa.Column("contact_id", sa.String(length=128), nullable=False),
        sa.Column("entity_type", sa.String(length=16), nullable=False),
        sa.Column("entity_id", sa.String(length=128), nullable=False),
        sa.Column("label", sa.String(length=200), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["career_profiles.id"], ondelete="CASCADE",
                               name="fk_prof_contact_links_profile"),
        sa.ForeignKeyConstraint(["profile_id", "contact_id"],
                               ["professional_contacts.profile_id", "professional_contacts.id"],
                               ondelete="CASCADE", name="fk_prof_contact_links_profile_contact"),
        sa.UniqueConstraint("profile_id", "contact_id", "entity_type", "entity_id",
                            name="uq_prof_contact_links_contact_target"),
        sa.UniqueConstraint("profile_id", "request_id", name="uq_prof_contact_links_request"),
        sa.CheckConstraint("entity_type IN ('company', 'job', 'application')",
                           name="ck_prof_contact_links_entity_type"),
        sa.CheckConstraint("length(trim(entity_id)) BETWEEN 1 AND 128",
                           name="ck_prof_contact_links_entity_id"),
        sa.CheckConstraint("length(label) <= 200", name="ck_prof_contact_links_label"),
        sa.CheckConstraint("length(trim(request_id)) BETWEEN 1 AND 128",
                           name="ck_prof_contact_links_request"),
    )
    op.create_index("ix_prof_contact_links_profile_entity", "professional_contact_links",
                    ["profile_id", "entity_type", "entity_id"])

    op.create_table(
        "professional_contact_interactions",
        sa.Column("id", sa.String(length=128), primary_key=True),
        sa.Column("profile_id", sa.String(length=128), nullable=False),
        sa.Column("contact_id", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("occurred_at", sa.String(length=64), nullable=False),
        sa.Column("text", sa.String(length=4000), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("related_contact_id", sa.String(length=128)),
        sa.Column("duplicate_decision", sa.String(length=16)),
        sa.Column("duplicate_identity_key", sa.String(length=64)),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["career_profiles.id"], ondelete="CASCADE",
                               name="fk_prof_contact_interactions_profile"),
        sa.ForeignKeyConstraint(["profile_id", "contact_id"],
                               ["professional_contacts.profile_id", "professional_contacts.id"],
                               ondelete="CASCADE", name="fk_prof_contact_interactions_profile_contact"),
        sa.ForeignKeyConstraint(["profile_id", "related_contact_id"],
                               ["professional_contacts.profile_id", "professional_contacts.id"],
                               ondelete="CASCADE", name="fk_prof_contact_interactions_related_contact"),
        sa.UniqueConstraint("profile_id", "contact_id", "request_id",
                            name="uq_prof_contact_interactions_request"),
        sa.CheckConstraint("kind IN ('NOTE', 'MEETING', 'CALL', 'EMAIL', 'OTHER', 'DUPLICATE_REVIEW')",
                           name="ck_prof_contact_interactions_kind"),
        sa.CheckConstraint("length(trim(text)) BETWEEN 1 AND 4000",
                           name="ck_prof_contact_interactions_text"),
        sa.CheckConstraint("length(trim(request_id)) BETWEEN 1 AND 128",
                           name="ck_prof_contact_interactions_request"),
        sa.CheckConstraint(
            "(kind = 'DUPLICATE_REVIEW' AND related_contact_id IS NOT NULL "
            "AND related_contact_id <> contact_id AND duplicate_decision IN ('SAME_PERSON', 'DISTINCT') "
            "AND length(duplicate_identity_key) = 64) OR "
            "(kind <> 'DUPLICATE_REVIEW' AND related_contact_id IS NULL "
            "AND duplicate_decision IS NULL AND duplicate_identity_key IS NULL)",
            name="ck_prof_contact_interactions_duplicate_review"),
    )
    op.create_index("ix_prof_contact_interactions_profile_contact_time",
                    "professional_contact_interactions",
                    ["profile_id", "contact_id", "occurred_at", "id"])


def downgrade():
    connection = op.get_bind()
    for statement in (
        "SELECT 1 FROM professional_contact_interactions LIMIT 1",
        "SELECT 1 FROM professional_contact_links LIMIT 1",
        "SELECT 1 FROM professional_contacts LIMIT 1",
    ):
        if connection.execute(sa.text(statement)).first():
            raise RuntimeError(
                "Refusing to discard professional contact identity or linked history")
    op.drop_table("professional_contact_interactions")
    op.drop_table("professional_contact_links")
    op.drop_table("professional_contacts")
