"""Relational authority for the initial product spine."""
import math

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, JSON, LargeBinary, MetaData, String, Table, Text, UniqueConstraint, false, true
from sqlalchemy.types import TypeDecorator

metadata = MetaData()


class InvalidMatchScoreError(ValueError):
    """A match score was NaN, infinite, or not a number; nothing was bound."""


class FiniteFloat(TypeDecorator):
    """Float column that refuses NaN and infinities before they reach the driver.

    The database CHECK constraints on the same columns are the second line for
    raw SQL. SQLite stores NaN as NULL, so this type is the only ORM/Core guard there.
    """

    impl = Float
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        try:
            numeric = float(value)
        except (TypeError, ValueError) as error:
            raise InvalidMatchScoreError(f"match score must be a finite number, not {value!r}") from error
        if not math.isfinite(numeric):
            raise InvalidMatchScoreError(f"match score must be finite, not {numeric!r}")
        return numeric


def table(name, *columns, constraints=()):
    return Table(name, metadata, Column("id", String(128), primary_key=True), *columns, *constraints)


workspace_identity = table("workspace_identity", Column("operation_mode", String(16), nullable=False),
                           Column("bound_at", String(64), nullable=False))


profiles = table("career_profiles", Column("name", String(200), nullable=False),
                 Column("email", String(320), nullable=False), Column("version", String(64), nullable=False))
profile_versions = table("profile_versions", Column("profile_id", ForeignKey("career_profiles.id"), nullable=False),
                         Column("version", String(64), nullable=False), Column("contact", JSON, nullable=False), Column("answers", JSON, nullable=False))
linkedin_profile_imports = table(
    "linkedin_profile_imports",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("filename", String(200), nullable=False),
    Column("size_bytes", Integer, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("storage_key", String(128), nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "sha256", name="uq_linkedin_import_profile_digest"),
        CheckConstraint("size_bytes BETWEEN 1 AND 10485760", name="ck_linkedin_import_size"),
        CheckConstraint("length(sha256) = 64", name="ck_linkedin_import_digest"),
    ),
)
Index("ix_linkedin_import_profile_created", linkedin_profile_imports.c.profile_id,
      linkedin_profile_imports.c.created_at)

linkedin_profile_import_claims = table(
    "linkedin_profile_import_claims",
    Column("import_id", ForeignKey("linkedin_profile_imports.id", ondelete="CASCADE"), nullable=False),
    Column("section", String(64), nullable=False),
    Column("source_file", String(200), nullable=False),
    Column("source_field", String(128), nullable=False),
    Column("source_row", Integer, nullable=False),
    Column("kind", String(32), nullable=False),
    Column("original_text", Text, nullable=False),
    Column("reviewed_text", Text),
    Column("state", String(16), nullable=False),
    Column("fact_id", String(128)),
    Column("decision_token", String(64)),
    Column("expected_profile_version", String(64)),
    Column("created_at", String(64), nullable=False),
    Column("reviewed_at", String(64)),
    constraints=(
        UniqueConstraint("import_id", "source_file", "source_row", "source_field",
                         name="uq_linkedin_claim_source"),
        CheckConstraint("source_row >= 2", name="ck_linkedin_claim_source_row"),
        CheckConstraint("length(trim(original_text)) BETWEEN 1 AND 4000",
                        name="ck_linkedin_claim_original_text"),
        CheckConstraint("reviewed_text IS NULL OR length(trim(reviewed_text)) BETWEEN 1 AND 4000",
                        name="ck_linkedin_claim_reviewed_text"),
        CheckConstraint(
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
    ),
)
ai_task_settings = table(
    "profile_ai_task_settings",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("task", String(64), nullable=False),
    Column("provider", String(32), nullable=False),
    Column("model", String(128)),
    Column("updated_at", String(64), nullable=False),
    constraints=(UniqueConstraint("profile_id", "task",
                                  name="uq_profile_ai_task_settings_profile_task"),
                 CheckConstraint("(provider = 'disabled' AND model IS NULL) OR "
                                 "(provider <> 'disabled' AND model IS NOT NULL)",
                                 name="ck_profile_ai_task_provider_model")),
)
provider_credentials = table(
    "provider_credentials",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("provider", String(32), nullable=False),
    Column("encrypted_secret", LargeBinary, nullable=False),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
    Column("last_tested_at", String(64)),
    Column("last_test_status", String(24), nullable=False, server_default="NOT_TESTED"),
    Column("rotation_count", Integer, nullable=False, server_default="0"),
    constraints=(UniqueConstraint("profile_id", "provider", name="uq_provider_credentials_profile_provider"),
                 CheckConstraint("provider IN ('openai', 'anthropic')", name="ck_provider_credentials_provider"),
                 CheckConstraint("last_test_status IN ('NOT_TESTED', 'CONNECTED', 'FAILED')",
                                 name="ck_provider_credentials_test_status"),
                 CheckConstraint("rotation_count >= 0", name="ck_provider_credentials_rotation_count")),
)
profile_gmail_credentials = table(
    "profile_gmail_credentials",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("encrypted_refresh_token", LargeBinary, nullable=False),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
    constraints=(UniqueConstraint("profile_id", name="uq_profile_gmail_credentials_profile"),),
)
Index("ix_profile_gmail_credentials_profile", profile_gmail_credentials.c.profile_id)
ai_cost_policies = table(
    "profile_ai_cost_policies",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("minimum_score", Integer, nullable=False),
    Column("max_input_candidates", Integer, nullable=False),
    Column("max_ai_candidates", Integer, nullable=False),
    Column("max_document_candidates", Integer, nullable=False),
    Column("updated_at", String(64), nullable=False),
    constraints=(UniqueConstraint("profile_id", name="uq_profile_ai_cost_policy_profile"),
                 CheckConstraint("minimum_score >= 0 AND minimum_score <= 100 AND "
                                 "max_input_candidates >= 1 AND max_input_candidates <= 100000 AND "
                                 "max_ai_candidates >= 0 AND max_ai_candidates <= 75 AND "
                                 "max_document_candidates >= 0 AND max_document_candidates <= 20 AND "
                                 "max_document_candidates <= max_ai_candidates",
                                 name="ck_profile_ai_cost_policy_bounds")),
)
answer_confidence_policies = table(
    "profile_answer_confidence_policies",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("minimum_saved_answer_confidence", Integer, nullable=False),
    Column("minimum_question_match_confidence", Float, nullable=False),
    Column("tier_thresholds", JSON, nullable=True),
    Column("updated_at", String(64), nullable=False),
    constraints=(UniqueConstraint("profile_id", name="uq_profile_answer_confidence_policy_profile"),
                 CheckConstraint(
                     "minimum_saved_answer_confidence >= 80 AND minimum_saved_answer_confidence <= 100 AND "
                     "minimum_question_match_confidence >= 0.75 AND minimum_question_match_confidence <= 1.0",
                     name="ck_profile_answer_confidence_policy_bounds")),
)
answer_approvals = table(
    "application_answer_approvals",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("question", Text, nullable=False),
    Column("question_key", Text, nullable=False),
    Column("answer_text", Text, nullable=False),
    Column("fact_ids", JSON, nullable=False),
    Column("facts_sha256", String(64), nullable=False),
    Column("approved_at", String(64), nullable=False),
    constraints=(Index("ix_application_answer_approvals_profile", "profile_id"),),
)
sheets_tracker_targets = table(
    "sheets_tracker_targets",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("spreadsheet_id", String(128), nullable=False),
    Column("sheet_name", String(128), nullable=False),
    Column("updated_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", name="uq_sheets_tracker_target_profile"),
        CheckConstraint("length(spreadsheet_id) BETWEEN 1 AND 128",
                        name="ck_sheets_tracker_target_spreadsheet_id"),
        CheckConstraint("length(sheet_name) BETWEEN 1 AND 128",
                        name="ck_sheets_tracker_target_sheet_name"),
    ),
)
sheets_tracker_sync_locks = table(
    "sheets_tracker_sync_locks",
    Column("resource_key", String(64), nullable=False),
    constraints=(UniqueConstraint("resource_key", name="uq_sheets_tracker_sync_lock_key"),),
)
ai_evaluation_runs = table(
    "ai_evaluation_runs",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("policy", JSON, nullable=False),
    Column("task_provider", String(64), nullable=False),
    Column("task_model", String(128), nullable=False),
    Column("evaluated_candidate_count", Integer, nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(CheckConstraint("evaluated_candidate_count >= 0",
                                 name="ck_ai_evaluation_runs_candidate_count"),),
)
Index("ix_ai_evaluation_runs_profile_created", ai_evaluation_runs.c.profile_id,
      ai_evaluation_runs.c.created_at)
ai_job_evaluations = table(
    "ai_job_evaluations",
    Column("run_id", ForeignKey("ai_evaluation_runs.id", ondelete="CASCADE"), nullable=False),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("job_id", String(128), nullable=False),
    Column("title", String(512), nullable=False),
    Column("company", String(512), nullable=False),
    Column("deterministic_score", Integer, nullable=False),
    Column("category", String(16), nullable=False),
    Column("rationale", String(1000), nullable=False),
    Column("job_fingerprint", String(64)),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("run_id", "job_id", name="uq_ai_job_evaluation_run_job"),
        CheckConstraint("deterministic_score >= 0 AND deterministic_score <= 100",
                        name="ck_ai_job_evaluation_score"),
        CheckConstraint("category IN ('STRONG', 'REVIEW', 'WEAK')",
                        name="ck_ai_job_evaluation_category"),
    ),
)
Index("ix_ai_job_evaluations_profile_created", ai_job_evaluations.c.profile_id,
      ai_job_evaluations.c.created_at)
ai_document_reviews = table(
    "ai_document_reviews",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("run_id", ForeignKey("ai_evaluation_runs.id", ondelete="CASCADE"), nullable=False),
    Column("job_id", String(128), nullable=False),
    Column("reviewed_at", String(64), nullable=False),
    constraints=(UniqueConstraint("run_id", "job_id", name="uq_ai_document_review_run_job"),),
)
facts = table("career_facts", Column("profile_id", ForeignKey("career_profiles.id"), nullable=False),
              Column("version", String(64), nullable=False), Column("fact_id", String(128), nullable=False),
              Column("kind", String(32), nullable=False), Column("text", String(10000), nullable=False),
              Column("source", String(1000), nullable=False), Column("verified", Boolean, nullable=False),
              Column("user_approved", Boolean, nullable=False), Column("confidence", Float, nullable=False))
career_stories = table(
    "career_stories",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("story_key", String(128), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("kind", String(32), nullable=False),
    Column("title", String(200), nullable=False),
    Column("text", Text, nullable=False),
    Column("fact_ids", JSON, nullable=False),
    Column("fact_fingerprints", JSON, nullable=False),
    Column("tags", JSON, nullable=False),
    Column("allowed_uses", JSON, nullable=False),
    Column("review_status", String(16), nullable=False),
    Column("review_note", String(2000)),
    Column("created_at", String(64), nullable=False),
    Column("reviewed_at", String(64)),
    constraints=(
        UniqueConstraint("profile_id", "story_key", "revision",
                         name="uq_career_story_profile_key_revision"),
        CheckConstraint("revision >= 1", name="ck_career_story_revision_positive"),
        CheckConstraint("kind IN ('STAR_STORY', 'ACCOMPLISHMENT', 'RESUME_BULLET')",
                        name="ck_career_story_kind"),
        CheckConstraint("length(trim(title)) >= 1 AND length(title) <= 200",
                        name="ck_career_story_title_length"),
        CheckConstraint("length(trim(text)) >= 1 AND length(text) <= 8000",
                        name="ck_career_story_text_length"),
        CheckConstraint("review_status IN ('PENDING', 'APPROVED', 'REJECTED')",
                        name="ck_career_story_review_status"),
        CheckConstraint("review_note IS NULL OR length(review_note) <= 2000",
                        name="ck_career_story_review_note_length"),
        CheckConstraint(
            "(review_status = 'PENDING' AND reviewed_at IS NULL) OR "
            "(review_status IN ('APPROVED', 'REJECTED') AND reviewed_at IS NOT NULL)",
            name="ck_career_story_review_timestamp"),
    ),
)
Index("ix_career_stories_profile_created", career_stories.c.profile_id,
      career_stories.c.created_at)
interview_prep_packs = table(
    "interview_prep_packs",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("job_id", ForeignKey("canonical_jobs.id"), nullable=False),
    Column("pack_version", Integer, nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("job_fingerprint", String(64), nullable=False),
    Column("selected_story_revision_ids", JSON, nullable=False),
    Column("questions", JSON, nullable=False),
    Column("talking_points", JSON, nullable=False),
    Column("star_prompts", JSON, nullable=False),
    Column("missing_evidence", JSON, nullable=False),
    Column("export_text", Text, nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "job_id", "pack_version",
                         name="uq_interview_prep_pack_profile_job_version"),
        CheckConstraint("pack_version >= 1", name="ck_interview_prep_pack_version_positive"),
    ),
)
networking_outreach_drafts = table(
    "networking_outreach_drafts",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("job_id", ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("job_fingerprint", String(64), nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("payload_fingerprint", String(64), nullable=False),
    Column("content", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "job_id", "version",
                         name="uq_networking_outreach_profile_job_version"),
        UniqueConstraint("profile_id", "job_id", "request_id",
                         name="uq_networking_outreach_profile_job_request"),
        CheckConstraint("version > 0", name="ck_networking_outreach_version_positive"),
    ),
)
uploaded_resumes = table("uploaded_resumes", Column("profile_id", ForeignKey("career_profiles.id"), nullable=False),
                         Column("filename", String(200), nullable=False), Column("format", String(8), nullable=False),
                         Column("media_type", String(128), nullable=False), Column("size_bytes", Integer, nullable=False),
                         Column("sha256", String(64), nullable=False), Column("status", String(32), nullable=False),
                         Column("created_at", String(64), nullable=False),
                         constraints=(UniqueConstraint("profile_id", "sha256"),))
resume_revisions = table("resume_revisions", Column("profile_id", ForeignKey("career_profiles.id"), nullable=False),
                         Column("upload_id", ForeignKey("uploaded_resumes.id"), nullable=False),
                         Column("series_id", String(128), nullable=False), Column("label", String(200), nullable=False),
                         Column("version", Integer, nullable=False), Column("created_at", String(64), nullable=False),
                         Column("document_kind", String(32), nullable=False, server_default="BASE_RESUME"),
                         constraints=(UniqueConstraint("profile_id", "series_id", "version"),
                                      UniqueConstraint("profile_id", "series_id", "upload_id"),
                                      CheckConstraint("document_kind IN ('BASE_RESUME','MASTER_RESUME','TAILORED_RESUME','COVER_LETTER','APPLICATION_ANSWER_EXPORT','SUPPORTING_DOCUMENT','CERTIFICATION')", name="ck_resume_revision_kind")))
companies = table("companies", Column("name", String(200), nullable=False), Column("domain", String(1000), nullable=False),
                  Column("parent_company_id", ForeignKey("companies.id")),
                  Column("relationship_type", String(32)))
company_aliases = table("company_aliases", Column("company_id", ForeignKey("companies.id"), nullable=False),
                        Column("alias", String(200), nullable=False), Column("normalized_alias", String(200), nullable=False),
                        Column("alias_type", String(32), nullable=False), Column("confidence", Float, nullable=False),
                        Column("verified", Boolean, nullable=False), Column("source", String(200), nullable=False),
                        Column("evidence", JSON, nullable=False), Column("created_at", String(64), nullable=False),
                        constraints=(UniqueConstraint("company_id", "normalized_alias"),))
company_name_confirmations = table(
    "company_name_confirmations",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("company_id", ForeignKey("companies.id"), nullable=False),
    Column("company_name", String(200), nullable=False),
    Column("job_id", String(128), nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(UniqueConstraint("profile_id", "company_id",
                                  name="uq_company_name_confirmation_scope"),),
)
company_domains = table("company_domains", Column("company_id", ForeignKey("companies.id"), nullable=False),
                        Column("domain", String(253), nullable=False), Column("confidence", Float, nullable=False),
                        Column("verified", Boolean, nullable=False), Column("verification_method", String(64), nullable=False),
                        Column("first_seen_at", String(64), nullable=False), Column("last_verified_at", String(64)),
                        Column("evidence", JSON, nullable=False),
                        constraints=(UniqueConstraint("company_id", "domain"),))
company_ats_tenants = table(
    "company_ats_tenants", Column("company_id", ForeignKey("companies.id"), nullable=False),
    Column("provider", String(32), nullable=False), Column("tenant_identifier", String(128), nullable=False),
    Column("organization_identifier", String(128), nullable=False),
    Column("board_identifier", String(128), nullable=False), Column("confidence", Float, nullable=False),
    Column("evidence", JSON, nullable=False), Column("first_seen_at", String(64), nullable=False),
    Column("last_seen_at", String(64), nullable=False),
    constraints=(UniqueConstraint("company_id", "provider", "tenant_identifier",
                                  "organization_identifier", "board_identifier"),),
)
company_sources = table(
    "company_job_sources", Column("company_id", ForeignKey("companies.id"), nullable=False),
    Column("provider", String(32), nullable=False), Column("tenant", String(128), nullable=False),
    Column("endpoint", String(2000), nullable=False), Column("discovered_automatically", Boolean, nullable=False),
    Column("origin", String(32), nullable=False, server_default="AUTO_DISCOVERED"),
    Column("ats_tenant_id", ForeignKey("company_ats_tenants.id")),
    Column("career_url", String(2000)), Column("search_url", String(2000)),
    Column("feed_url", String(2000)), Column("public_api_url", String(2000)),
    Column("collection_strategy", String(32), nullable=False, server_default="UNKNOWN"),
    Column("confidence", Float, nullable=False, server_default="0.45"),
    Column("enabled", Boolean, nullable=False, server_default=true()),
    Column("priority", String(32), nullable=False, server_default="NORMAL"),
    Column("last_validation", String(64)), Column("last_success", String(64)),
    Column("collector_source_id", ForeignKey("job_sources.id")),
    Column("identity_authorization", JSON),
    constraints=(UniqueConstraint("company_id", "provider", "tenant", "career_url"),),
)
Index(
    "ix_company_job_sources_enabled_id",
    company_sources.c.id,
    sqlite_where=company_sources.c.enabled.is_(True),
    postgresql_where=company_sources.c.enabled.is_(True),
)
company_source_profile_priorities = table(
    "company_source_profile_priorities",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("company_source_id", ForeignKey("company_job_sources.id", ondelete="CASCADE"), nullable=False),
    Column("priority", String(32), nullable=False),
    Column("score", Float, nullable=False),
    Column("reason", String(64), nullable=False),
    Column("evidence", JSON, nullable=False),
    Column("evaluated_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "company_source_id", name="uq_company_source_profile_priority"),
        CheckConstraint("priority IN ('HIGH', 'NORMAL', 'LOW', 'DORMANT')",
                        name="ck_company_source_profile_priority_class"),
        CheckConstraint("score >= 0 AND score <= 100", name="ck_company_source_profile_priority_score"),
    ),
)
Index("ix_company_source_profile_priority_source", company_source_profile_priorities.c.company_source_id)
company_contexts = table(
    "company_contexts",
    Column("company_id", ForeignKey("companies.id"), nullable=False),
    Column("company_source_id", ForeignKey("company_job_sources.id"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("content", Text, nullable=False),
    Column("content_origin", String(32), nullable=False, server_default="USER_PROVIDED"),
    Column("content_status", String(16), nullable=False, server_default="UNVERIFIED"),
    Column("content_sha256", String(64), nullable=False),
    Column("source_url", String(2000), nullable=False),
    Column("source_host", String(253), nullable=False),
    Column("verified_domain", String(253)),
    Column("source_identity_method", String(64)),
    Column("identity_status", String(16), nullable=False),
    Column("user_reviewed", Boolean, nullable=False, server_default=false()),
    Column("user_approved", Boolean, nullable=False, server_default=false()),
    Column("reviewed_at", String(64)),
    Column("created_at", String(64), nullable=False),
    constraints=(UniqueConstraint("company_source_id", "version",
                                  name="uq_company_context_source_version"),
                 UniqueConstraint("company_source_id", "request_id",
                                  name="uq_company_context_source_request"),
                 CheckConstraint("content_origin = 'USER_PROVIDED'",
                                 name="ck_company_context_origin"),
                 CheckConstraint("content_status = 'UNVERIFIED'",
                                 name="ck_company_context_content_status"),
                 CheckConstraint("identity_status IN ('VERIFIED','UNVERIFIED')",
                                 name="ck_company_context_identity_status"),
                 CheckConstraint("user_approved = false OR (user_reviewed = true AND identity_status = 'VERIFIED')",
                                 name="ck_company_context_approval_gate")),
)
company_intelligence_revisions = table(
    "company_intelligence_revisions",
    Column("company_id", ForeignKey("companies.id"), nullable=False),
    Column("company_source_id", ForeignKey("company_job_sources.id"), nullable=False),
    Column("profile_id", ForeignKey("career_profiles.id"), nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("content", Text, nullable=False),
    Column("content_origin", String(32), nullable=False, server_default="GENERATED"),
    Column("content_status", String(16), nullable=False, server_default="SOURCE_GROUNDED"),
    Column("content_sha256", String(64), nullable=False),
    Column("source_url", String(2000), nullable=False),
    Column("source_host", String(253), nullable=False),
    Column("verified_domain", String(253), nullable=False),
    Column("source_identity_method", String(64), nullable=False),
    Column("identity_status", String(16), nullable=False, server_default="VERIFIED"),
    Column("source_snapshot", JSON, nullable=False),
    Column("source_snapshot_sha256", String(64), nullable=False),
    Column("approved_fact_ids", JSON, nullable=False),
    Column("approved_facts_sha256", String(64), nullable=False),
    Column("review_state", String(16), nullable=False, server_default="PENDING"),
    Column("reviewed_at", String(64)),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "company_source_id", "revision",
                         name="uq_company_intelligence_source_revision"),
        UniqueConstraint("profile_id", "company_source_id", "request_id",
                         name="uq_company_intelligence_source_request"),
        CheckConstraint("revision >= 1",
                        name="ck_company_intelligence_revision_positive"),
        CheckConstraint("content_origin = 'GENERATED'",
                        name="ck_company_intelligence_origin"),
        CheckConstraint("content_status = 'SOURCE_GROUNDED'",
                        name="ck_company_intelligence_status"),
        CheckConstraint("identity_status = 'VERIFIED'",
                        name="ck_company_intelligence_identity_status"),
        CheckConstraint("length(content_sha256) = 64",
                        name="ck_company_intelligence_content_sha256"),
        CheckConstraint("length(source_snapshot_sha256) = 64",
                        name="ck_company_intelligence_snapshot_sha256"),
        CheckConstraint("length(approved_facts_sha256) = 64",
                        name="ck_company_intelligence_facts_sha256"),
        CheckConstraint("review_state IN ('PENDING','APPROVED','REJECTED')",
                        name="ck_company_intelligence_review_state"),
        CheckConstraint(
            "(review_state = 'PENDING' AND reviewed_at IS NULL) OR "
            "(review_state IN ('APPROVED','REJECTED') AND reviewed_at IS NOT NULL)",
            name="ck_company_intelligence_review_timestamp",
        ),
    ),
)
jobs = table("canonical_jobs", Column("company_id", ForeignKey("companies.id"), nullable=False),
             Column("requisition", String(128), nullable=False), Column("title", String(500), nullable=False),
             Column("description", String(50000), nullable=False), Column("skills", JSON, nullable=False),
             Column("location", String(1000), nullable=False), Column("remote_type", String(32), nullable=False),
             Column("attributes", JSON, nullable=False, server_default="{}"))
Index("ix_canonical_jobs_company_id_id", jobs.c.company_id, jobs.c.id)
# A bounded, mutable visit index, deliberately separate from append-only
# disposition/application audit events. Keep the original ID if a job is removed.
profile_job_views = table(
    "profile_job_views",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("job_id", String(128), nullable=False),
    Column("viewed_at", String(64), nullable=False),
    Column("visit_order", Integer, nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "job_id", name="uq_profile_job_views_scope_job"),
        CheckConstraint("visit_order >= 1", name="ck_profile_job_views_visit_order"),
    ),
)
Index("ix_profile_job_views_scope_order", profile_job_views.c.profile_id,
      profile_job_views.c.visit_order, profile_job_views.c.id)
routes = table("application_routes", Column("job_id", ForeignKey("canonical_jobs.id"), nullable=False),
               Column("company_id", ForeignKey("companies.id"), nullable=False), Column("provider", String(32), nullable=False),
               Column("tenant", String(128), nullable=False), Column("requisition", String(128), nullable=False),
               Column("url", String(2000), nullable=False),
               constraints=(UniqueConstraint("company_id", "provider", "tenant", "requisition"),))
postings = table("job_postings", Column("job_id", ForeignKey("canonical_jobs.id"), nullable=False),
                 Column("source", String(200), nullable=False), Column("source_job_id", String(128), nullable=False),
                 Column("source_url", String(2000), nullable=False), Column("application_url", String(2000), nullable=False),
                 Column("raw", JSON, nullable=False), Column("fetched_at", String(64), nullable=False),
                 constraints=(UniqueConstraint("source", "source_job_id"),))
Index("ix_job_postings_job_id", postings.c.job_id)
posting_snapshots = table("posting_snapshots", Column("posting_id", ForeignKey("job_postings.id"), nullable=False),
                          Column("raw", JSON, nullable=False), Column("sha256", String(64), nullable=False),
                          Column("retrieved_at", String(64), nullable=False))
posting_value_candidates = table(
    "posting_value_candidates",
    Column("posting_id", ForeignKey("job_postings.id"), nullable=False),
    Column("posting_snapshot_id", ForeignKey("posting_snapshots.id"), nullable=False),
    Column("company_source_id", ForeignKey("company_job_sources.id"), nullable=False),
    Column("quality_observation_id", ForeignKey("source_quality_observations.id"), nullable=False),
    Column("observed_at", String(64), nullable=False),
    Column("first_party_observed", Boolean),
    Column("normalized", JSON, nullable=False),
    Column("application_url", String(2000), nullable=False),
)
Index("ix_posting_value_candidates_posting_time", posting_value_candidates.c.posting_id,
      posting_value_candidates.c.observed_at)
Index("ix_posting_value_candidates_quality", posting_value_candidates.c.quality_observation_id)
job_lifecycle_observations = table(
    "job_lifecycle_observations",
    Column("job_id", ForeignKey("canonical_jobs.id"), nullable=False),
    Column("posting_id", ForeignKey("job_postings.id"), nullable=False),
    Column("candidate_id", ForeignKey("posting_value_candidates.id")),
    Column("quality_observation_id", ForeignKey("source_quality_observations.id")),
    Column("observed_at", String(64), nullable=False),
    Column("status", String(32), nullable=False),
    Column("authority", String(32), nullable=False),
    Column("evidence", JSON, nullable=False),
    constraints=(CheckConstraint("status IN ('ACTIVE','POSSIBLY_ACTIVE','REMOVED','EXPIRED','FILLED','UNKNOWN','CLOSED')", name="job_lifecycle_status_valid"),),
)
Index("ix_lifecycle_job_time", job_lifecycle_observations.c.job_id, job_lifecycle_observations.c.observed_at)
job_description_revisions = table(
    "job_description_revisions",
    Column("job_id", ForeignKey("canonical_jobs.id"), nullable=False),
    Column("sequence", Integer, nullable=False),
    Column("candidate_id", ForeignKey("posting_value_candidates.id")),
    Column("description_hash", String(64), nullable=False),
    Column("material_hash", String(64), nullable=False),
    Column("description", String(50000), nullable=False),
    Column("salary", JSON, nullable=False),
    Column("location", String(1000)),
    Column("remote_policy", JSON, nullable=False),
    Column("observed_at", String(64)),
    Column("recorded_at", String(64), nullable=False),
    constraints=(UniqueConstraint("job_id", "sequence"),),
)
source_application_link_observations = table(
    "source_application_link_observations",
    Column("candidate_id", ForeignKey("posting_value_candidates.id"), nullable=False),
    Column("observed_at", String(64), nullable=False),
    Column("requested_url", String(2000), nullable=False),
    Column("final_url", String(2000)),
    Column("result", String(24), nullable=False),
    Column("reason", String(100), nullable=False),
    Column("response_status", Integer),
    Column("response_sha256", String(64)),
    Column("identity_evidence", JSON, nullable=False),
    constraints=(
        UniqueConstraint("candidate_id"),
        CheckConstraint("result IN ('ACCURATE', 'INACCURATE', 'UNKNOWN')", name="application_link_result_valid"),
    ),
)
Index("ix_source_application_link_observed_at", source_application_link_observations.c.observed_at)
source_candidates = table(
    "source_candidates",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("domain", String(253), nullable=False),
    Column("display_name", String(253), nullable=False),
    Column("site_type", String(32), nullable=False, server_default="UNKNOWN"),
    Column("state", String(32), nullable=False, server_default="NEEDS_REVIEW"),
    Column("first_seen_at", String(64), nullable=False),
    Column("last_seen_at", String(64), nullable=False),
    Column("collection_enabled", Boolean, nullable=False, server_default=false()),
    Column("review_reason", String(1000)),
    Column("integration_issue", Integer),
    Column("integration_observation_id", ForeignKey("source_quality_observations.id")),
    constraints=(
        UniqueConstraint("profile_id", "domain", name="uq_source_candidate_profile_domain"),
        CheckConstraint("site_type IN ('JOB_BOARD', 'EMPLOYER', 'ATS', 'UNKNOWN')",
                        name="ck_source_candidate_site_type"),
        CheckConstraint("state IN ('DISCOVERED', 'NEEDS_REVIEW', 'INTEGRATION_QUEUED', 'INTEGRATED', 'BLOCKED', 'REJECTED')",
                        name="ck_source_candidate_state"),
    ),
)
Index("ix_source_candidates_profile_state", source_candidates.c.profile_id,
      source_candidates.c.state, source_candidates.c.last_seen_at)
Index("ix_source_candidates_integration_observation_id",
      source_candidates.c.integration_observation_id)
source_candidate_observations = table(
    "source_candidate_observations",
    Column("candidate_id", ForeignKey("source_candidates.id", ondelete="CASCADE"), nullable=False),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("capture_key", String(128), nullable=False),
    Column("job_id", ForeignKey("canonical_jobs.id", ondelete="SET NULL")),
    Column("posting_id", ForeignKey("job_postings.id", ondelete="SET NULL")),
    Column("application_id", ForeignKey("applications.id", ondelete="SET NULL")),
    Column("discovery_origin", String(253)),
    Column("origin_attribution", String(32), nullable=False),
    Column("source_url", String(2000)),
    Column("application_url", String(2000)),
    Column("observed_hops", JSON, nullable=False),
    Column("capture_method", String(32), nullable=False),
    Column("evidence_status", String(32), nullable=False),
    Column("observed_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "capture_key", name="uq_source_candidate_observation_profile_capture"),
        CheckConstraint("origin_attribution IN ('USER_REPORTED', 'UNKNOWN')",
                        name="ck_source_candidate_origin_attribution"),
        CheckConstraint("capture_method IN ('MANUAL_CAPTURE', 'EXTERNAL_APPLICATION', 'SUPPORTED_COLLECTION')",
                        name="ck_source_candidate_capture_method"),
        CheckConstraint("evidence_status IN ('USER_REPORTED', 'PARTIAL', 'UNKNOWN')",
                        name="ck_source_candidate_evidence_status"),
    ),
)
Index("ix_source_candidate_observations_candidate_time",
      source_candidate_observations.c.candidate_id,
      source_candidate_observations.c.observed_at)
Index("ix_source_candidate_observations_posting_id",
      source_candidate_observations.c.posting_id)
source_candidate_reviews = table(
    "source_candidate_reviews",
    Column("candidate_id", ForeignKey("source_candidates.id", ondelete="CASCADE"), nullable=False),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("state", String(32), nullable=False),
    Column("site_type", String(32), nullable=False, server_default="UNKNOWN"),
    Column("reason", String(1000), nullable=False),
    Column("api_feed_evidence_status", String(32), nullable=False),
    Column("api_feed_evidence_reference", String(2000)),
    Column("api_feed_evidence_note", String(1000), nullable=False),
    Column("access_terms_note", String(1000), nullable=False),
    Column("capabilities_limits_note", String(1000), nullable=False),
    Column("expected_value_maintenance_note", String(1000), nullable=False),
    Column("integration_issue", Integer),
    Column("integration_observation_id", ForeignKey("source_quality_observations.id")),
    Column("reviewed_at", String(64), nullable=False),
    constraints=(CheckConstraint("state IN ('NEEDS_REVIEW', 'INTEGRATION_QUEUED', 'INTEGRATED', 'BLOCKED', 'REJECTED')",
                                 name="ck_source_candidate_review_state"),
                 CheckConstraint("site_type IN ('JOB_BOARD', 'EMPLOYER', 'ATS', 'UNKNOWN')",
                                 name="ck_source_candidate_review_site_type"),
                 CheckConstraint("api_feed_evidence_status IN ('PUBLIC_DOCUMENTED', 'UNKNOWN', 'BLOCKED')",
                                 name="ck_source_candidate_review_evidence_status")),
)
Index("ix_source_candidate_reviews_candidate_time", source_candidate_reviews.c.candidate_id,
      source_candidate_reviews.c.reviewed_at)
Index("ix_source_candidate_reviews_integration_observation_id",
      source_candidate_reviews.c.integration_observation_id)
company_discovery_requests = table(
    "company_discovery_requests",
    Column("company_id", ForeignKey("companies.id"), nullable=False),
    Column("company_source_id", ForeignKey("company_job_sources.id"), nullable=False),
    Column("candidate_id", ForeignKey("posting_value_candidates.id"), nullable=False),
    Column("trigger_job_id", ForeignKey("canonical_jobs.id"), nullable=False),
    Column("profile_id", ForeignKey("career_profiles.id")),
    Column("profile_version", String(64)),
    Column("reasons", JSON, nullable=False),
    Column("highest_match_score", FiniteFloat),
    Column("created_at", String(64), nullable=False),
    Column("last_seen_at", String(64), nullable=False),
    Column("state", String(32), nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("selected_website", String(2000)),
    Column("authorization", String(32)),
    Column("domain_evidence", JSON, nullable=False),
    Column("source_snapshot", JSON, nullable=False),
    Column("operation_id", ForeignKey("worker_operations.id")),
    constraints=(
        UniqueConstraint("company_id", "company_source_id"),
        CheckConstraint("state IN ('NEEDS_ORIGIN_REVIEW', 'QUEUED', 'DISMISSED')", name="discovery_request_state_valid"),
        CheckConstraint("highest_match_score IS NULL OR (highest_match_score >= 0 AND highest_match_score <= 100 "
                        "AND highest_match_score = highest_match_score)",
                        name="ck_company_discovery_requests_score_range"),
    ),
)
Index("ix_company_discovery_requests_last_seen", company_discovery_requests.c.last_seen_at)
verified_route_discovery_intents = table(
    "verified_route_discovery_intents",
    Column("request_id", String(128), nullable=False),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("job_id", ForeignKey("canonical_jobs.id", ondelete="CASCADE"), nullable=False),
    Column("company_id", ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
    Column("source_route_id", ForeignKey("application_routes.id", ondelete="CASCADE"), nullable=False),
    Column("destination_route_id", ForeignKey("application_routes.id", ondelete="CASCADE"), nullable=False),
    Column("provider", String(32), nullable=False),
    Column("tenant", String(128), nullable=False),
    Column("route_snapshot", JSON, nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("state", String(32), nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("origin_snapshot", JSON),
    Column("operation_id", ForeignKey("worker_operations.id")),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "request_id",
                         name="uq_verified_route_discovery_profile_request"),
        UniqueConstraint("profile_id", "profile_version", "job_id",
                         "source_route_id", "destination_route_id",
                         name="uq_verified_route_discovery_profile_route_pair"),
        CheckConstraint(
            "state IN ('NEEDS_ORIGIN_REVIEW', 'QUEUED', 'DISMISSED', 'COALESCED')",
            name="ck_verified_route_discovery_state_valid",
        ),
        CheckConstraint("revision >= 1", name="ck_verified_route_discovery_revision_positive"),
        CheckConstraint("source_route_id <> destination_route_id",
                        name="ck_verified_route_discovery_routes_distinct"),
    ),
)
Index("ix_verified_route_discovery_job_state",
      verified_route_discovery_intents.c.job_id,
      verified_route_discovery_intents.c.state)
# Isolated staging ledger. No worker reads this table until a separate locked
# authorization transition and read-time revalidation are implemented.
lever_bootstrap_pending_intents = table(
    "lever_bootstrap_pending_intents",
    Column("request_id", ForeignKey("company_discovery_requests.id"), nullable=False),
    Column("request_revision", Integer, nullable=False),
    Column("operation_id", ForeignKey("worker_operations.id"), nullable=False),
    Column("operation_attempt", Integer, nullable=False),
    Column("profile_id", ForeignKey("career_profiles.id"), nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("source_id", String(128), nullable=False),
    Column("source_sha256", String(64), nullable=False),
    Column("binding_sha256", String(64), nullable=False),
    Column("intent", JSON, nullable=False),
    Column("state", String(16), nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("request_id", "request_revision", name="uq_lever_pending_request_revision"),
        UniqueConstraint("operation_id", "operation_attempt", name="uq_lever_pending_operation_attempt"),
        CheckConstraint("request_revision >= 1 AND operation_attempt >= 1", name="ck_lever_pending_positive_revision"),
        CheckConstraint("state IN ('PENDING', 'REVOKED')", name="ck_lever_pending_state"),
    ),
)
Index("ix_lever_pending_request", lever_bootstrap_pending_intents.c.request_id)
profile_recovery_history_snapshots = table(
    "profile_recovery_history_snapshots",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("kind", String(64), nullable=False),
    Column("source_identity", String(128), nullable=False),
    Column("schema_version", Integer, nullable=False),
    Column("payload", JSON, nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "kind", "source_identity",
                         name="uq_recovery_history_profile_kind_source"),
        CheckConstraint("schema_version = 1", name="ck_recovery_history_schema_version"),
    ),
)
Index("ix_recovery_history_profile_kind", profile_recovery_history_snapshots.c.profile_id,
      profile_recovery_history_snapshots.c.kind)
company_source_monitoring = table(
    "company_source_monitoring",
    Column("source_id", ForeignKey("company_job_sources.id"), nullable=False),
    Column("source_snapshot", JSON, nullable=False),
    Column("authorization", String(32), nullable=False),
    Column("domain_evidence", JSON, nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("enabled", Boolean, nullable=False, server_default=true()),
    Column("poll_interval", Integer, nullable=False, server_default="3600"),
    Column("request_timeout", Integer, nullable=False, server_default="10"),
    Column("rate_limit", Integer, nullable=False, server_default="60"),
    Column("concurrency", Integer, nullable=False, server_default="1"),
    Column("jitter_seconds", Integer, nullable=False, server_default="0"),
    Column("request_not_before", String(64)),
    Column("status", String(32), nullable=False, server_default="IDLE"),
    Column("last_attempt", String(64)),
    Column("next_due", String(64)),
    Column("last_error", String(128)),
    Column("failure_count", Integer, nullable=False, server_default="0"),
    Column("operation_id", ForeignKey("worker_operations.id")),
    Column("rediscovery_operation_id", ForeignKey("worker_operations.id")),
    Column("completed_operation_id", ForeignKey("worker_operations.id")),
    Column("last_collection_duration_ms", Integer),
    Column("last_collection_new_postings", Integer),
    Column("last_collection_duplicates", Integer),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("source_id"),
        CheckConstraint('"authorization" IN (\'VERIFIED_DOMAIN\', \'USER_REVIEWED\')', name="company_source_monitoring_authorization_valid"),
        CheckConstraint("poll_interval BETWEEN 300 AND 604800", name="company_source_monitoring_poll_interval_valid"),
        CheckConstraint("request_timeout BETWEEN 2 AND 10", name="company_source_monitoring_request_timeout_valid"),
        CheckConstraint("rate_limit BETWEEN 15 AND 60", name="company_source_monitoring_rate_limit_valid"),
        CheckConstraint("concurrency BETWEEN 1 AND 8", name="company_source_monitoring_concurrency_valid"),
        CheckConstraint("jitter_seconds BETWEEN 0 AND 300", name="company_source_monitoring_jitter_seconds_valid"),
        CheckConstraint("status IN ('IDLE', 'SCHEDULED', 'HEALTHY', 'FAILED', 'BLOCKED', 'REDISCOVERY_REQUIRED')", name="company_source_monitoring_status_valid"),
        CheckConstraint("last_collection_duration_ms IS NULL OR last_collection_duration_ms >= 0", name="company_source_monitoring_duration_nonnegative"),
        CheckConstraint("last_collection_duration_ms IS NULL OR completed_operation_id IS NOT NULL", name="company_source_monitoring_duration_with_completed"),
        CheckConstraint("last_collection_new_postings IS NULL OR last_collection_new_postings >= 0", name="company_source_monitoring_new_nonnegative"),
        CheckConstraint("last_collection_new_postings IS NULL OR completed_operation_id IS NOT NULL", name="company_source_monitoring_new_with_completed"),
        CheckConstraint("last_collection_duplicates IS NULL OR last_collection_duplicates >= 0", name="company_source_monitoring_dupes_nonnegative"),
        CheckConstraint("last_collection_duplicates IS NULL OR completed_operation_id IS NOT NULL", name="company_source_monitoring_dupes_with_completed"),
    ),
)
Index("ix_company_source_monitoring_next_due", company_source_monitoring.c.next_due)
dedupe_reviews = table("dedupe_reviews", Column("left_job_id", ForeignKey("canonical_jobs.id"), nullable=False),
                       Column("right_job_id", ForeignKey("canonical_jobs.id"), nullable=False),
                       Column("confidence", Float, nullable=False), Column("state", String(64), nullable=False),
                       Column("evidence", JSON, nullable=False), Column("decision", String(32)),
                       Column("created_at", String(64), nullable=False), Column("updated_at", String(64), nullable=False),
                       constraints=(UniqueConstraint("left_job_id", "right_job_id"),))
job_sources = table("job_sources", Column("provider", String(32), nullable=False), Column("tenant", String(128), nullable=False),
                    Column("name", String(200), nullable=False), Column("enabled", Boolean, nullable=False),
                    Column("strategy", String(32), nullable=False), Column("capabilities", JSON, nullable=False),
                    Column("poll_interval", Integer, nullable=False), Column("concurrency", Integer, nullable=False),
                    Column("request_timeout", Integer, nullable=False), Column("rate_limit", Integer, nullable=False),
                    Column("jitter_seconds", Integer, nullable=False),
                    Column("last_attempt", String(64)), Column("last_success", String(64)), Column("backoff_until", String(64)),
                    Column("consecutive_failures", Integer, nullable=False, server_default="0"),
                    Column("health_status", String(64), nullable=False), Column("last_error", String(200)),
                    Column("last_failure_kind", String(16)),
                    Column("jobs_seen", Integer, nullable=False, server_default="0"),
                    Column("last_collection_at", String(64)),
                    Column("last_collection_new_postings", Integer),
                    Column("last_collection_duplicates", Integer),
                    Column("last_collection_rejected", Integer),
                    Column("last_collection_operation_id", String(128)),
                    Column("last_collection_attempt", Integer),
                    Column("last_collection_duration_ms", Integer),
                    constraints=(
                        CheckConstraint(
                            "(last_collection_at IS NULL AND last_collection_new_postings IS NULL AND "
                            "last_collection_duplicates IS NULL AND last_collection_rejected IS NULL AND "
                            "last_collection_operation_id IS NULL AND last_collection_attempt IS NULL) OR "
                            "(last_collection_at IS NOT NULL AND last_collection_new_postings IS NOT NULL AND "
                            "last_collection_duplicates IS NOT NULL AND last_collection_rejected IS NOT NULL AND "
                            "last_collection_new_postings >= 0 AND last_collection_duplicates >= 0 AND "
                            "last_collection_rejected >= 0)",
                            name="ck_job_source_collection_snapshot_complete"),
                        CheckConstraint("last_collection_new_postings IS NULL OR last_collection_new_postings >= 0",
                                        name="ck_job_source_collection_new_nonnegative"),
                        CheckConstraint("last_collection_duplicates IS NULL OR last_collection_duplicates >= 0",
                                        name="ck_job_source_collection_dupes_nonnegative"),
                        CheckConstraint("last_collection_rejected IS NULL OR last_collection_rejected >= 0",
                                        name="ck_job_source_collection_rejected_nonnegative"),
                        CheckConstraint("(last_collection_operation_id IS NULL AND last_collection_attempt IS NULL) OR "
                                        "(last_collection_operation_id IS NOT NULL AND last_collection_operation_id <> '' "
                                        "AND last_collection_attempt IS NOT NULL "
                                        "AND last_collection_attempt > 0)",
                                        name="ck_job_source_collection_attempt_pair"),
                        CheckConstraint("last_collection_duration_ms IS NULL OR last_collection_duration_ms >= 0",
                                        name="ck_job_source_collection_duration_nonnegative"),
                        CheckConstraint("last_collection_duration_ms IS NULL OR last_collection_at IS NOT NULL",
                                        name="ck_job_source_collection_duration_with_snapshot"),
                        CheckConstraint("last_failure_kind IS NULL OR last_failure_kind IN ('STRUCTURAL', 'RETRYABLE')",
                                        name="ck_job_source_last_failure_kind"),
                    ))
search_profiles = table("search_profiles", Column("profile_id", ForeignKey("career_profiles.id"), nullable=False),
                        Column("name", String(200), nullable=False), Column("enabled", Boolean, nullable=False),
                        Column("criteria", JSON, nullable=False), Column("source_ids", JSON, nullable=False),
                        Column("created_at", String(64), nullable=False), Column("updated_at", String(64), nullable=False),
                        constraints=(UniqueConstraint("profile_id", "name"),))
source_quality_observations = table("source_quality_observations",
    Column("configured_source_id", ForeignKey("job_sources.id")),
    Column("company_source_id", ForeignKey("company_job_sources.id")),
    Column("source_endpoint", String(2000)),
    Column("observed_at", String(64), nullable=False),
    Column("succeeded", Boolean, nullable=False), Column("available", Boolean),
    Column("enumerated", Integer), Column("accepted", Integer),
    Column("completeness_sum", Float), Column("salary_known", Integer),
    Column("links_checked", Integer), Column("links_accurate", Integer),
    Column("error_code", String(100)),
    constraints=(
        CheckConstraint("(configured_source_id IS NOT NULL AND company_source_id IS NULL) OR "
                        "(configured_source_id IS NULL AND company_source_id IS NOT NULL)", name="quality_one_source"),
        CheckConstraint("enumerated IS NULL OR enumerated >= 0", name="quality_enumerated_nonnegative"),
        CheckConstraint("accepted IS NULL OR (enumerated IS NOT NULL AND accepted >= 0 AND accepted <= enumerated)", name="quality_accepted_bounds"),
        CheckConstraint("completeness_sum IS NULL OR (accepted IS NOT NULL AND completeness_sum >= 0 AND completeness_sum <= accepted)", name="quality_completeness_bounds"),
        CheckConstraint("salary_known IS NULL OR (accepted IS NOT NULL AND salary_known >= 0 AND salary_known <= accepted)", name="quality_salary_bounds"),
        CheckConstraint("links_checked IS NULL OR (accepted IS NOT NULL AND links_checked >= 0 AND links_checked <= accepted)", name="quality_links_bounds"),
        CheckConstraint("links_accurate IS NULL OR (links_checked IS NOT NULL AND links_accurate >= 0 AND links_accurate <= links_checked)", name="quality_accuracy_bounds"),
    ))
Index("ix_quality_configured_time", source_quality_observations.c.configured_source_id, source_quality_observations.c.observed_at)
Index("ix_quality_company_time", source_quality_observations.c.company_source_id, source_quality_observations.c.observed_at)
APPLICATION_STATES = (
    "DRAFT", "QUEUED", "STARTED", "PREPARED", "FILLING", "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED",
    "READY_TO_SUBMIT", "DRY_RUN_COMPLETE", "REVIEW_REQUIRED", "SUBMITTING",
    "SUBMISSION_UNCONFIRMED", "CONFIRMED", "EXTERNALLY_APPLIED", "FAILED", "CANCELLED",
    "REJECTED", "BLOCKED", "DEAD_LETTERED", "DISCARDED", "UNKNOWN",
)
APPLICATION_STATE_CHECK = (
    "state IN (" + ",".join(f"'{state}'" for state in APPLICATION_STATES) + ")"
)
matches = table("job_matches", Column("job_id", ForeignKey("canonical_jobs.id"), nullable=False),
                Column("profile_id", ForeignKey("career_profiles.id"), nullable=False), Column("profile_version", String(64), nullable=False),
                Column("score", FiniteFloat, nullable=True), Column("missing", JSON, nullable=False), Column("components", JSON, nullable=False),
                constraints=(CheckConstraint("score IS NULL OR (score >= 0 AND score <= 100 AND score = score)",
                                             name="ck_job_matches_score_range"),))
Index("ix_job_matches_job_profile_version", matches.c.job_id, matches.c.profile_id,
      matches.c.profile_version)
selected_search_match_snapshots = table(
    "selected_search_match_snapshots",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    # Search deletion retains this immutable capture without blocking deletion.
    Column("search_profile_id", String(128), nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("context", JSON, nullable=False),
    Column("context_sha256", String(64), nullable=False),
    Column("request_id", String(64), nullable=False),
    Column("sequence", Integer, nullable=False),
    Column("evaluated_at", String(64), nullable=False),
    Column("batch_sha256", String(64), nullable=False),
    Column("result_count", Integer, nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "request_id", name="uq_search_match_request"),
        UniqueConstraint("profile_id", "search_profile_id", "sequence", name="uq_search_match_sequence"),
        CheckConstraint("sequence >= 1", name="ck_search_match_sequence"),
        CheckConstraint("result_count >= 0 AND result_count <= 10000", name="ck_search_match_result_count"),
    ),
)
selected_search_match_results = table(
    "selected_search_match_results",
    Column("snapshot_id", ForeignKey("selected_search_match_snapshots.id", ondelete="CASCADE"), nullable=False),
    # Retain the captured identity even if a job is later removed.
    Column("job_id", String(128), nullable=False),
    Column("job_input_sha256", String(64), nullable=False),
    Column("score", FiniteFloat, nullable=False),
    Column("missing", JSON, nullable=False),
    Column("components", JSON, nullable=False),
    constraints=(
        UniqueConstraint("snapshot_id", "job_id", name="uq_search_match_job"),
        CheckConstraint("score >= 0 AND score <= 100 AND score = score", name="ck_search_match_score"),
    ),
)
Index("ix_search_match_snapshot_score", selected_search_match_results.c.snapshot_id,
      selected_search_match_results.c.score, selected_search_match_results.c.job_id)


applications = table("applications", Column("job_id", ForeignKey("canonical_jobs.id"), nullable=False),
                     Column("route_id", ForeignKey("application_routes.id"), nullable=False),
                     Column("profile_id", ForeignKey("career_profiles.id"), nullable=False), Column("profile_version", String(64), nullable=False),
                     Column("state", String(64), nullable=False), Column("target", String(32), nullable=False),
                     Column("fact_ids", JSON, nullable=False), Column("trace", JSON, nullable=False),
                     Column("document_version", Integer, nullable=False, server_default="1"),
                     Column("confirmation", JSON), Column("created_at", String(64), nullable=False), Column("submitted_at", String(64)),
                     constraints=(UniqueConstraint(
                                      "job_id", "profile_id", "route_id",
                                      name="uq_applications_job_profile_route"),
                                  CheckConstraint(APPLICATION_STATE_CHECK,
                                                  name="ck_applications_state_valid")))
Index("ix_applications_profile_created_id", applications.c.profile_id,
      applications.c.created_at.desc(), applications.c.id.desc())
application_automation_mode_changes = table(
    "application_automation_mode_changes",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("application_id", ForeignKey("applications.id", ondelete="CASCADE"), nullable=False),
    Column("mode", String(32), nullable=False),
    Column("expected_revision", Integer, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "application_id", "request_id",
                         name="uq_app_automation_mode_request"),
        UniqueConstraint("application_id", "revision",
                         name="uq_app_automation_mode_revision"),
        CheckConstraint(
            "mode IN ('MANUAL', 'ASSISTED', 'REVIEW_BEFORE_SUBMIT', 'AUTO_SUBMIT')",
            name="ck_app_automation_mode_valid"),
        CheckConstraint("expected_revision >= 0", name="ck_app_automation_expected_revision"),
        CheckConstraint("revision >= 1", name="ck_app_automation_revision"),
        CheckConstraint("length(trim(request_id)) BETWEEN 1 AND 128",
                        name="ck_app_automation_request_id"),
    ),
)
Index("ix_app_automation_mode_scope_revision",
      application_automation_mode_changes.c.profile_id,
      application_automation_mode_changes.c.application_id,
      application_automation_mode_changes.c.revision)
application_kit_manifests = table(
    "application_kit_manifests",
    Column("application_id", ForeignKey("applications.id", ondelete="CASCADE"), nullable=False),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("manifest_version", Integer, nullable=False),
    Column("manifest_id", String(64), nullable=False),
    Column("profile_version", String(64), nullable=False),
    Column("job_id", ForeignKey("canonical_jobs.id"), nullable=False),
    Column("job_fingerprint", String(64), nullable=False),
    Column("manifest", JSON, nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("application_id", "manifest_version",
                         name="uq_application_kit_manifest_version"),
        CheckConstraint("manifest_version >= 1",
                        name="ck_application_kit_manifest_version_positive"),
        CheckConstraint("length(manifest_id) = 64",
                        name="ck_application_kit_manifest_identity_length"),
    ),
)
contact_proposals = table(
    "contact_proposals",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE",
                                    name="fk_contact_proposals_profile"), nullable=False),
    Column("company_id", String(128), nullable=False),
    Column("company_purpose", String(2000), nullable=False),
    Column("job_id", String(128), nullable=False),
    Column("job_role", String(2000), nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("evidence_json", Text, nullable=False),
    Column("proposal_json", Text, nullable=False),
    Column("disposition", String(32), nullable=False),
    Column("expires_at", String(64), nullable=False),
    Column("reviewed_at", String(64)),
    Column("crm_contact_id", String(128)),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "request_id", "id",
                         name="uq_contact_proposals_profile_request_id"),
        CheckConstraint("length(trim(profile_id)) BETWEEN 1 AND 128",
                        name="ck_contact_proposals_profile"),
        CheckConstraint("disposition IN ('AWAITING_USER_REVIEW', 'REVIEW_REQUIRED', 'USER_REVIEWED')",
                        name="ck_contact_proposals_disposition"),
        CheckConstraint("length(trim(request_id)) BETWEEN 1 AND 128",
                        name="ck_contact_proposals_request"),
        Index("ix_contact_proposals_profile_scope",
              "profile_id", "company_id", "job_id", "expires_at"),
    ),
)
professional_contacts = table(
    "professional_contacts",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE",
                                    name="fk_professional_contacts_profile"), nullable=False),
    Column("name", String(200), nullable=False),
    Column("role", String(200), nullable=False),
    Column("organization", String(200), nullable=False),
    Column("email", String(320), nullable=False),
    Column("normalized_identity_key", String(64), nullable=False),
    Column("source_type", String(16), nullable=False),
    Column("source_url", String(2000)),
    Column("follow_up_at", String(64)),
    Column("follow_up_state", String(16), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("last_write_request_id", String(128), nullable=False),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
    constraints=(
        UniqueConstraint("profile_id", "id", name="uq_professional_contacts_profile_id"),
        CheckConstraint("length(trim(name)) BETWEEN 1 AND 200", name="ck_professional_contacts_name"),
        CheckConstraint("length(role) <= 200 AND length(organization) <= 200 AND length(email) <= 320",
                        name="ck_professional_contacts_identity_lengths"),
        CheckConstraint("length(normalized_identity_key) = 64",
                        name="ck_professional_contacts_normalized_key"),
        CheckConstraint("source_type IN ('USER_ENTERED', 'CITED_SOURCE')",
                        name="ck_professional_contacts_source_type"),
        CheckConstraint("source_type <> 'CITED_SOURCE' OR source_url IS NOT NULL",
                        name="ck_professional_contacts_cited_source_url"),
        CheckConstraint("follow_up_state IN ('NONE', 'PLANNED', 'DONE')",
                        name="ck_professional_contacts_follow_up_state"),
        CheckConstraint("follow_up_state <> 'PLANNED' OR follow_up_at IS NOT NULL",
                        name="ck_professional_contacts_planned_follow_up_time"),
        CheckConstraint("revision >= 1", name="ck_professional_contacts_revision"),
        CheckConstraint("length(trim(last_write_request_id)) BETWEEN 1 AND 128",
                        name="ck_professional_contacts_last_request"),
        Index("ix_professional_contacts_profile_identity", "profile_id", "normalized_identity_key"),
    ),
)
professional_contact_links = table(
    "professional_contact_links",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE",
                                    name="fk_prof_contact_links_profile"), nullable=False),
    Column("contact_id", String(128), nullable=False),
    Column("entity_type", String(16), nullable=False),
    Column("entity_id", String(128), nullable=False),
    Column("label", String(200), nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("created_at", String(64), nullable=False),
    constraints=(
        ForeignKeyConstraint(["profile_id", "contact_id"],
                             ["professional_contacts.profile_id", "professional_contacts.id"],
                             ondelete="CASCADE", name="fk_prof_contact_links_profile_contact"),
        UniqueConstraint("profile_id", "contact_id", "entity_type", "entity_id",
                         name="uq_prof_contact_links_contact_target"),
        UniqueConstraint("profile_id", "request_id", name="uq_prof_contact_links_request"),
        CheckConstraint("entity_type IN ('company', 'job', 'application')",
                        name="ck_prof_contact_links_entity_type"),
        CheckConstraint("length(trim(entity_id)) BETWEEN 1 AND 128",
                        name="ck_prof_contact_links_entity_id"),
        CheckConstraint("length(label) <= 200", name="ck_prof_contact_links_label"),
        CheckConstraint("length(trim(request_id)) BETWEEN 1 AND 128",
                        name="ck_prof_contact_links_request"),
        Index("ix_prof_contact_links_profile_entity", "profile_id", "entity_type", "entity_id"),
    ),
)
professional_contact_interactions = table(
    "professional_contact_interactions",
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE",
                                    name="fk_prof_contact_interactions_profile"), nullable=False),
    Column("contact_id", String(128), nullable=False),
    Column("kind", String(24), nullable=False),
    Column("occurred_at", String(64), nullable=False),
    Column("text", String(4000), nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("related_contact_id", String(128)),
    Column("duplicate_decision", String(16)),
    Column("duplicate_identity_key", String(64)),
    Column("created_at", String(64), nullable=False),
    constraints=(
        ForeignKeyConstraint(["profile_id", "contact_id"],
                             ["professional_contacts.profile_id", "professional_contacts.id"],
                             ondelete="CASCADE", name="fk_prof_contact_interactions_profile_contact"),
        ForeignKeyConstraint(["profile_id", "related_contact_id"],
                             ["professional_contacts.profile_id", "professional_contacts.id"],
                             ondelete="CASCADE", name="fk_prof_contact_interactions_related_contact"),
        UniqueConstraint("profile_id", "contact_id", "request_id",
                         name="uq_prof_contact_interactions_request"),
        CheckConstraint("kind IN ('NOTE', 'MEETING', 'CALL', 'EMAIL', 'OTHER', 'DUPLICATE_REVIEW')",
                        name="ck_prof_contact_interactions_kind"),
        CheckConstraint("length(trim(text)) BETWEEN 1 AND 4000",
                        name="ck_prof_contact_interactions_text"),
        CheckConstraint("length(trim(request_id)) BETWEEN 1 AND 128",
                        name="ck_prof_contact_interactions_request"),
        CheckConstraint(
            "(kind = 'DUPLICATE_REVIEW' AND related_contact_id IS NOT NULL "
            "AND related_contact_id <> contact_id AND duplicate_decision IN ('SAME_PERSON', 'DISTINCT') "
            "AND length(duplicate_identity_key) = 64) OR "
            "(kind <> 'DUPLICATE_REVIEW' AND related_contact_id IS NULL "
            "AND duplicate_decision IS NULL AND duplicate_identity_key IS NULL)",
            name="ck_prof_contact_interactions_duplicate_review"),
        Index("ix_prof_contact_interactions_profile_contact_time",
              "profile_id", "contact_id", "occurred_at", "id"),
    ),
)
application_route_choices = table("application_route_choices",
                                  Column("application_id", ForeignKey("applications.id"), nullable=False),
                                  Column("route_id", ForeignKey("application_routes.id"), nullable=False),
                                  Column("underlying_key", String(2200), nullable=False),
                                  Column("requested_mode", String(32), nullable=False),
                                  Column("state", String(32), nullable=False),
                                  Column("created_at", String(64), nullable=False),
                                  constraints=(UniqueConstraint("application_id", "underlying_key"),))
documents = table("documents", Column("application_id", ForeignKey("applications.id"), nullable=False),
                  Column("kind", String(32), nullable=False), Column("version", Integer, nullable=False),
                  Column("profile_version", String(64), nullable=False),
                  Column("files", JSON, nullable=False), Column("fact_ids", JSON, nullable=False),
                  Column("sha256", JSON, nullable=False), Column("template", String(128), nullable=False),
                  Column("created_at", String(64)), Column("generation_model", String(128)),
                  Column("generation_context", JSON))
attempts = table("application_attempts", Column("application_id", ForeignKey("applications.id"), nullable=False),
                 Column("state", String(64), nullable=False), Column("steps", JSON, nullable=False), Column("started_at", String(64), nullable=False))
operations = table("worker_operations", Column("kind", String(64), nullable=False), Column("entity_id", String(128), nullable=False),
                   Column("params", JSON, nullable=False), Column("state", String(64), nullable=False),
                   Column("error", String(1000)), Column("updated_at", String(64), nullable=False),
                   Column("attempt_count", Integer, nullable=False, server_default="0"),
                   Column("current_step", String(128)),
                   Column("progress", Integer, nullable=False, server_default="0"),
                   Column("started_at", String(64)), Column("completed_at", String(64)),
                   Column("retry_count", Integer, nullable=False, server_default="0"),
                   Column("recovery_metadata", JSON, nullable=False, server_default="{}"),
                   Column("cancel_requested", Boolean, nullable=False, server_default=false()),
                   Column("lease_expires_at", String(64)),
                   Column("last_attempt_at", String(64)), Column("dead_lettered_at", String(64)),
                   Column("next_attempt_at", String(64)),
                   Column("discarded_at", String(64)),
                   constraints=(CheckConstraint(
                       "progress >= 0 AND progress <= 100",
                       name="ck_worker_operations_progress_range",
                   ),))

Index("ix_worker_operations_retry_due", operations.c.state, operations.c.next_attempt_at)
uploaded_comparison_results = Table(
    "uploaded_comparison_results", metadata,
    Column("id", String(128), ForeignKey("worker_operations.id", ondelete="CASCADE"), primary_key=True),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("application_id", ForeignKey("applications.id", ondelete="CASCADE"), nullable=False),
    Column("result", JSON, nullable=False),
    Column("created_at", String(64), nullable=False),
)
ai_evaluation_batches = Table(
    "ai_evaluation_batches", metadata,
    Column("id", String(128), ForeignKey("worker_operations.id", ondelete="CASCADE"), primary_key=True),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("snapshot", JSON, nullable=False),
    Column("candidate_states", JSON, nullable=False),
    Column("created_at", String(64), nullable=False),
)
resume_extraction_results = Table(
    "resume_extraction_results", metadata,
    Column("id", String(128), ForeignKey("worker_operations.id", ondelete="CASCADE"), primary_key=True),
    Column("profile_id", ForeignKey("career_profiles.id", ondelete="CASCADE"), nullable=False),
    Column("resume_id", ForeignKey("uploaded_resumes.id", ondelete="CASCADE"), nullable=False),
    Column("resume_sha256", String(64), nullable=False),
    Column("extractor_version", Integer, nullable=False),
    Column("result", JSON, nullable=False),
    Column("created_at", String(64), nullable=False),
)
audit = table("audit_events", Column("entity_id", String(128), nullable=False), Column("action", String(64), nullable=False),
              Column("payload", JSON, nullable=False), Column("timestamp", String(64), nullable=False))
Index("ix_audit_events_action_entity_timestamp", audit.c.action, audit.c.entity_id, audit.c.timestamp)
