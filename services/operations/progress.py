"""Validated durable progress updates and a content-minimizing operation read model."""
import hashlib
import json
import math
import re
from datetime import datetime, timezone

from sqlalchemy import select, text, update

from packages.persistence import models as m
from packages.persistence.store import now
from packages.domain.operation_errors import (
    OPERATION_ERROR_CATEGORIES, operation_error_category, validate_operation_error_category,
)
from services.company_discovery.triggers import TRIGGERS
from services.company_discovery.requests import _REQUEST_TRIGGER_PRIORITY


_STEP_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_PUBLIC_STEP_CODES = frozenset({
    "ANSWER_CUSTOM", "ANSWER_STANDARD", "APPLYING", "CHALLENGE_DETECTED",
    "COLLECT", "COLLECT_SOURCES", "COMPARING", "COMPLETED", "CONNECT_SOURCE",
    "DETECT_FORM", "DISCOVER", "DRY_RUNNING", "EVALUATING_CANDIDATES",
    "EXTRACTING", "EXTRACTING_AND_COMPARING", "FAILED", "FETCH", "FETCHING",
    "FETCHING_FORM", "FETCHING_POSTINGS", "FETCH_SOURCE", "FILL_CONTACT",
    "FILL_LOCATION", "FINALIZING", "FINISHED", "GENERATING", "INGEST",
    "MANUAL_AUTH_NAVIGATE", "MANUAL_AUTH_WAIT", "NAVIGATE", "NORMALIZING",
    "PAUSED", "PERSIST", "PERSISTING", "POLICY_GATE", "PREPARING", "QUEUED",
    "RECONCILE_CONFIRMATION", "RECOVERING", "RENDERING", "REOPENED",
    "RETRYING", "RETRY_WAIT", "RUNNING", "SCORE_MATCHES", "SCORING",
    "STARTING", "STOP_BEFORE_SUBMIT", "SUBMIT", "UNKNOWN", "UPLOAD_RESUME",
    "UPLOAD_SUPPORTING_DOCUMENTS", "VALIDATE", "VALIDATING", "VALIDATING_INPUTS",
    "VALIDATING_RESULT", "VERIFY_CONFIRMATION", "WAIT", "WAITING",
})
_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_RECOVERY_KEYS = {"action", "reason_code", "next_step", "retry_after_seconds", "retryable", "error_category"}
_RECOVERY_ACTIONS = {"RETRY", "RESUME", "RECONCILE", "MANUAL_REVIEW", "NONE"}
_PUBLIC_RECOVERY_REASONS = frozenset({
    "OPERATION_TIMEOUT", "QUEUE_TIMEOUT", "NETWORK_ERROR", "HTTP_STATUS_ERROR",
    "DNS_TIMEOUT", "DNS_BUSY", "DNS_FAILED", "FETCH_DEADLINE", "TRANSPORT_TRANSIENT",
    "SOURCE_RATE_LIMITED", "SOURCE_TIMEOUT", "SOURCE_NETWORK_ERROR", "SOURCE_TIME_LIMIT",
    "SOURCE_SERVER_ERROR", "AI_PROVIDER_NOT_SENT_RETRYABLE",
})
_PUBLIC_OPERATION_PARAM_KEYS = frozenset({
    "active_intent_key", "admission_digest", "admitted_at", "ai_evaluation_run_id",
    "aggregator_bootstrap_pending_sha256", "aggregator_bootstrap_version",
    "application_channel_fanout", "application_channel_route_ids",
    "application_id", "base_revision_id", "base_version",
    "browser_admission_binding",
    "campaign_configuration_version", "campaign_id", "campaign_snapshot",
    "collection_contract", "context", "cover_letter_length",
    "cover_letter_story_ids", "cover_letter_story_job_fingerprint",
    "cover_letter_style", "comparator_version", "db_scope_digest",
    "dispatch_priority",
    "discovery_request_id", "discovery_request_revision",
    "document_language", "execution_mode", "expected_job_fingerprint",
    "expected_profile_version", "expected_role_lens_version", "extractor_version",
    "fetch_mode", "fingerprint", "include_resume_contact", "input_fingerprint",
    "job_id", "manual", "max_pages", "method", "monitoring_revision",
    "monitoring_source_id", "native_posting_id", "parent_attempt_count", "parent_max_pages",
    "parent_operation_id", "preparation_priority", "profile_id", "profile_ids",
    "profile_version", "provider", "queued_at", "request_id", "rescore_only",
    "resume_id", "resume_sha256", "resume_story_ids",
    "resume_story_job_fingerprint", "retry_of", "role_lens_id", "route_id",
    "route_mode", "run_contract_version", "scheduled_for", "scheduler",
    "search_profile_id", "snapshot_digest", "source_id", "source_language", "submit",
    "target_profile_version", "target_sha256", "target_version",
    "tailor_fact_ids", "tailor_resume", "tailored_document_id", "tenant",
    "trigger_job_id", "trigger_reason", "upload_id", "upload_sha256",
})
_DROP = object()
_PUBLIC_CAMPAIGN_SNAPSHOT_KEYS = frozenset({
    "id", "name", "criteria", "source_ids", "updated_at",
})
_PUBLIC_CAMPAIGN_CRITERIA_KEYS = frozenset({
    "include_titles", "exclude_titles", "required_keywords", "optional_keywords",
    "excluded_keywords", "exact_phrases", "technology_aliases", "required_skills",
    "optional_skills", "excluded_skills", "company_include", "company_exclude",
    "remote", "work_arrangements", "countries", "states", "cities", "remote_regions",
    "remote_residence_state", "employment_types", "experience_levels", "salary_min",
    "salary_max", "salary_period", "salary_known_only", "salary_unknown_allowed",
    "date_window", "date_start", "date_end", "clearance_levels",
    "exclude_clearance_required", "excluded_work_authorization_flags",
    "excluded_conditions", "max_travel_percent", "radius_miles", "radius_latitude",
    "radius_longitude", "job_filters", "scheduler", "campaign_configuration",
})
_PUBLIC_CAMPAIGN_CONFIGURATION_KEYS = frozenset({
    "schema_version", "configuration_version", "document_policy",
    "automation_policy", "limits",
})
_PUBLIC_DOCUMENT_POLICY_KEYS = frozenset({"mode", "require_user_review"})
_PUBLIC_AUTOMATION_POLICY_KEYS = frozenset({
    "allow_scheduled_discovery", "require_user_review", "external_submission_enabled",
})
_PUBLIC_CAMPAIGN_LIMIT_KEYS = frozenset({"hourly", "daily", "company"})
_PUBLIC_SCHEDULER_KEYS = frozenset({"enabled", "interval_seconds", "window"})
_PUBLIC_SCHEDULER_WINDOW_KEYS = frozenset({"time_zone", "start_local", "end_local"})
_PUBLIC_JOB_FILTER_KEYS = frozenset({
    "q", "remote_type", "provider", "sort", "title", "company", "location",
    "salary_min", "salary_max", "salary_period", "salary_policy", "min_match_score",
    "experience_level", "posted_within_days", "employment_type", "skill",
    "education_requirement", "clearance_level", "ats_provider", "job_source_id",
    "application_link_status", "application_pipeline_status", "application_capability",
    "include_dismissed", "include_blacklisted", "arrangement_basis",
})
_PUBLIC_CONTAINMENT_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PUBLIC_PARAM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PUBLIC_TENANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_PUBLIC_PROVIDER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_PUBLIC_ROLE_LENS_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PUBLIC_LANGUAGE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
_PUBLIC_INSTANT = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,32})?(?:Z|[+-][0-9]{2}:[0-9]{2})$"
)
_PUBLIC_CAMPAIGN_VERSION = re.compile(r"^sha256:[0-9a-f]{64}$")
_PUBLIC_PARAM_PROFILE_VERSION = re.compile(
    r"^(?:[0-9a-f]{64}|[0-9]{1,7}|v[0-9]{1,6}|profile-v[0-9]{1,6})$"
)
_PUBLIC_DATE_BOUND = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,32})?(?:Z|[+-][0-9]{2}:[0-9]{2}))?$"
)
_PUBLIC_TIME_ZONE = re.compile(r"^[A-Za-z0-9_./+-]{1,64}$")
_PUBLIC_LOCAL_TIME = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_PUBLIC_DEFINITION_TOKEN = re.compile(r"^[^\x00-\x1f\x7f@:;=]+$")
_PUBLIC_DEFINITION_PRIVATE = re.compile(
    r"(?:https?://|www\.|\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b|"
    r"\+?\d(?:[\s().-]*\d){6,}|"
    r"api[-_ ]?key|access[-_ ]?key|private[-_ ]?key|client[-_ ]?secret|"
    r"access[-_ ]?token|refresh[-_ ]?token|password|passcode|secret|credential|"
    r"session|cookie|authorization|bearer|token|private|sentinel|canary|opaque|"
    r"payload|resume|curriculum vitae|employment|work history|job history|history|"
    r"application answer|application data|cover letter|contact|email|phone|address)",
    re.IGNORECASE,
)
_PUBLIC_DEFINITION_NUMBER = re.compile(r"(?<![A-Za-z0-9])\d{2,}(?![A-Za-z0-9])")
_PUBLIC_BOOL_PARAM_KEYS = frozenset({
    "application_channel_fanout", "include_resume_contact", "manual",
    "rescore_only", "submit", "tailor_resume",
})
_PUBLIC_INT_PARAM_BOUNDS = {
    "aggregator_bootstrap_version": (1, 100),
    "base_version": (0, 1_000_000),
    "comparator_version": (0, 1_000_000),
    "expected_role_lens_version": (0, 1_000_000),
    "extractor_version": (0, 1_000_000),
    "max_pages": (1, 100),
    "monitoring_revision": (0, 1_000_000),
    "parent_attempt_count": (0, 1_000_000),
    "parent_max_pages": (1, 100),
    "run_contract_version": (0, 100),
    "target_version": (0, 1_000_000),
}
_PUBLIC_HEX_PARAM_KEYS = frozenset({
    "active_intent_key", "admission_digest", "aggregator_bootstrap_pending_sha256",
    "cover_letter_story_job_fingerprint", "db_scope_digest", "expected_job_fingerprint",
    "fingerprint", "input_fingerprint", "resume_sha256",
    "resume_story_job_fingerprint", "snapshot_digest", "target_sha256", "upload_sha256",
})
_PUBLIC_ID_PARAM_KEYS = frozenset({
    "ai_evaluation_run_id", "application_id", "base_revision_id", "campaign_id",
    "job_id", "monitoring_source_id", "parent_operation_id", "profile_id",
    "request_id", "resume_id", "retry_of", "route_id", "search_profile_id",
    "source_id", "tailored_document_id", "trigger_job_id", "upload_id",
})
_PUBLIC_LIST_ID_PARAM_KEYS = frozenset({
    "application_channel_route_ids", "cover_letter_story_ids", "profile_ids",
    "resume_story_ids", "tailor_fact_ids",
})
_PUBLIC_PROFILE_VERSION_PARAM_KEYS = frozenset({
    "expected_profile_version", "profile_version", "target_profile_version",
})
_PUBLIC_TIMESTAMP_PARAM_KEYS = frozenset({"admitted_at", "queued_at", "scheduled_for"})
_PUBLIC_COVER_LETTER_STYLES = frozenset({
    "conversational", "direct", "formal", "professional", "technical", "warm",
})
_PUBLIC_PARAM_ENUMS = {
    "context": frozenset({"CONTROLLED_FIXTURE", "OWNED_ATS_FIXTURE"}),
    "cover_letter_length": frozenset({
        "VERY_SHORT", "CONCISE", "NORMAL", "DETAILED",
        "very_short", "concise", "normal", "detailed",
    }),
    "dispatch_priority": frozenset({"HIGH", "NORMAL", "LOW"}),
    "execution_mode": frozenset({"VERIFY"}),
    "fetch_mode": frozenset({"PUBLIC_HTTPS", "FIXTURE"}),
    "method": frozenset({
        "AI_SELECTED_QUOTES", "ATS_COMPANY_METADATA", "CANDIDATE_DOMAIN_UNVERIFIED",
        "CONFIGURED_WEB_SEARCH", "CURATED_SEMANTIC", "DELETE",
        "DETERMINISTIC_EXTRACTIVE", "EXACT_NORMALIZATION", "FIRST_PARTY_JOB_LINK",
        "FUZZY", "GET", "HEAD", "NORMALIZED_HASH", "OFFICIAL_CAREER_REDIRECT",
        "OFFICIAL_STRUCTURED_METADATA", "OPTIONS", "PATCH", "POST", "PUBLIC_METADATA",
        "PUT", "TRIGRAM_JACCARD", "UNKNOWN_METHOD", "VERIFIED_COMPANY_DOMAIN",
        "VERIFIED_EXISTING_DOMAIN", "initialize", "notifications/initialized", "tools/call",
    }),
    "route_mode": frozenset({"ALL_DISTINCT", "DEFAULT", "EMPLOYER_SITE", "THIS_ROUTE"}),
    "scheduler": frozenset({"saved-search-v1", "source-policy-v1"}),
    "trigger_reason": frozenset(TRIGGERS | set(_REQUEST_TRIGGER_PRIORITY)),
}
_PUBLIC_CAMPAIGN_LIST_KEYS = frozenset({
    "cities", "clearance_levels", "company_exclude", "company_include",
    "countries", "employment_types", "exact_phrases", "exclude_titles",
    "excluded_conditions", "excluded_keywords", "excluded_skills",
    "excluded_work_authorization_flags", "experience_levels", "include_titles",
    "optional_keywords", "optional_skills", "remote_regions", "required_keywords",
    "required_skills", "states", "work_arrangements",
})
_PUBLIC_CAMPAIGN_BOOL_KEYS = frozenset({
    "exclude_clearance_required", "salary_known_only", "salary_unknown_allowed",
})
_PUBLIC_CAMPAIGN_NUMBER_KEYS = frozenset({
    "max_travel_percent", "radius_latitude", "radius_longitude", "radius_miles",
    "salary_max", "salary_min",
})
_PUBLIC_CAMPAIGN_ENUMS = {
    "remote": frozenset({"ANY", "REQUIRED", "EXCLUDED"}),
    "salary_period": frozenset({"HOUR", "YEAR"}),
    "date_window": frozenset({
        "ANY", "CUSTOM", "LAST_3_DAYS", "LAST_7_DAYS", "LAST_24_HOURS",
        "LAST_30_DAYS", "LAST_HOUR", "TODAY",
    }),
}
_PUBLIC_DOCUMENT_POLICY_MODES = frozenset({
    "APPROVED_PROFILE_ONLY", "USER_REQUESTED_REVIEWED_DRAFTS",
})
_PUBLIC_JOB_FILTER_ENUMS = {
    "application_capability": frozenset({
        "", "FIXTURE_ONLY", "REVIEW_REQUIRED", "UNKNOWN", "UNSUPPORTED",
    }),
    "application_link_status": frozenset({"", "AVAILABLE", "UNAVAILABLE"}),
    "application_pipeline_status": frozenset({
        "", "APPLIED", "FINAL_INTERVIEW", "INTERVIEW", "NOT_TRACKED", "OFFER",
        "READY", "RECRUITER_CONTACT", "REJECTED", "SAVED", "TECHNICAL_INTERVIEW",
        "WITHDRAWN",
    }),
    "arrangement_basis": frozenset({"EVALUATED", "STORED"}),
    "clearance_level": frozenset({
        "", "NONE_STATED", "OTHER", "PUBLIC_TRUST", "SECRET", "TOP_SECRET", "TS_SCI",
    }),
    "education_requirement": frozenset({
        "", "BACHELORS_OR_EQUIVALENT_EXPERIENCE", "BACHELORS_PREFERRED",
        "BACHELORS_REQUIRED", "DEGREE_PREFERRED", "NONE_SPECIFIED",
    }),
    "employment_type": frozenset({
        "", "CONTRACT", "CONTRACT_TO_HIRE", "FULL_TIME", "INTERNSHIP", "OTHER",
        "PART_TIME", "TEMPORARY", "UNKNOWN",
    }),
    "experience_level": frozenset({
        "", "ASSOCIATE", "DIRECTOR", "ENTRY", "EXECUTIVE", "INTERNSHIP", "JUNIOR",
        "LEAD", "MANAGER", "MID", "SENIOR", "UNKNOWN",
    }),
    "posted_within_days": frozenset({"", "1", "14", "3", "30", "7"}),
    "remote_type": frozenset({"", "HYBRID", "ONSITE", "REMOTE", "UNKNOWN"}),
    "salary_period": frozenset({"HOUR", "YEAR"}),
    "salary_policy": frozenset({"ALLOW_UNKNOWN", "DEFAULT", "KNOWN_ONLY"}),
    "sort": frozenset({
        "application_priority", "company", "newest", "salary_high", "salary_low",
        "score", "title",
    }),
}
_PUBLIC_PREPARATION_PRIORITY_KEYS = frozenset({
    "policy", "tier", "queue_priority", "match_score", "freshness_band",
    "enqueued_at", "timestamp_source", "timestamp_kind", "timestamp_state",
})
_PUBLIC_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PUBLIC_SOURCE_HTTP_ERROR = re.compile(r"^SOURCE_HTTP_[1-5][0-9]{2}$")
_PUBLIC_OPERATION_ERRORS = frozenset({
    "AI_ERROR", "AI_EVALUATION_CHECKPOINT_INVALID", "AI_EVALUATION_DATABASE_UNSUPPORTED",
    "AI_EVALUATION_IDENTITY_CONFLICT", "AI_EVALUATION_INPUT_CHANGED", "AI_EVALUATION_NOT_FOUND",
    "AI_EVALUATION_PREVIEW_CHANGED", "AI_EVALUATION_PREVIEW_REQUIRED",
    "AI_EVALUATION_PROFILE_CHANGED", "AI_EVALUATION_REQUEST_INVALID",
    "AI_EVALUATION_RESULT_UNAVAILABLE", "AI_FUNNEL_INPUT_LIMIT", "AI_PROVIDER_CANCELLED",
    "AI_PROVIDER_CONFIGURATION_INVALID", "AI_PROVIDER_DISABLED", "AI_PROVIDER_HTTP_ERROR",
    "AI_PROVIDER_NOT_SENT", "AI_PROVIDER_NOT_SENT_RETRYABLE", "AI_PROVIDER_OUTCOME_UNKNOWN",
    "AI_PROVIDER_REQUEST_INVALID", "AI_PROVIDER_RESPONSE_INVALID",
    "AI_PROVIDER_RESPONSE_TOO_LARGE", "AI_PROVIDER_TIMEOUT", "AI_PROVIDER_UNAVAILABLE",
    "AI_RESUME_REVIEW_CHANGED", "AI_SEARCH_NOT_FOUND", "AI_STRUCTURED_OUTPUT_INVALID",
    "AI_STRUCTURED_OUTPUT_TOO_LARGE", "AI_STRUCTURED_OUTPUT_UNSUPPORTED",
    "AI_STRUCTURED_PROVIDER_FAILED", "AI_STRUCTURED_SCHEMA_INVALID", "AI_TASK_TIMEOUT",
    "APPLICATION_ALREADY_CONFIRMED", "APPLICATION_ANSWER_NOT_APPROVED",
    "APPLICATION_ANSWER_REVIEW_STALE", "APPLICATION_ANSWER_REVIEW_UNAVAILABLE",
    "APPLICATION_ATTEMPT_INPUT_CHANGED", "APPLICATION_ATTEMPT_IN_PROGRESS",
    "APPLICATION_ATTEMPT_MODE_INVALID", "APPLICATION_ATTEMPT_NOT_RUNNING",
    "APPLICATION_ATTEMPT_REQUEST_INVALID", "APPLICATION_ATTEMPT_REQUEST_REUSED",
    "APPLICATION_ATTEMPT_REVIEW_REQUIRED", "APPLICATION_ATTEMPT_SCOPE_MISMATCH",
    "APPLICATION_ATTEMPT_STATE_CHANGED", "APPLICATION_ATTEMPT_SUPPORTING_SCOPE_MISMATCH",
    "APPLICATION_ATTEMPT_TARGET_UNSUPPORTED", "APPLICATION_AUTOMATION_CONTROL_UNAVAILABLE",
    "APPLICATION_AUTOMATION_MODE_ASSISTED_NO_SUBMIT", "APPLICATION_AUTOMATION_MODE_MANUAL",
    "APPLICATION_AUTOMATION_PAUSED", "APPLICATION_CAMPAIGN_POLICY_CHANGED",
    "APPLICATION_CAMPAIGN_POLICY_INVALID", "APPLICATION_CHANNEL_FANOUT_INVALID",
    "APPLICATION_CHANNEL_FANOUT_STALE", "APPLICATION_CHANNEL_SCOPE_CONFLICT",
    "APPLICATION_EXECUTION_CONTEXT_RECEIPT_INVALID",
    "APPLICATION_INTERVENTION_FRESH_REQUEST_REQUIRED",
    "APPLICATION_INTERVENTION_REQUIRES_DRY_RUN", "APPLICATION_KIT_INPUTS_CHANGED",
    "APPLICATION_KIT_INVALID_ID", "APPLICATION_KIT_STATE_BLOCKED", "APPLICATION_NOT_FOUND",
    "APPLICATION_REHEARSAL_INVALID", "APPLICATION_REHEARSAL_INVALID_REQUEST",
    "APPLICATION_REHEARSAL_REQUEST_ID_REUSED", "APPLICATION_REHEARSAL_STALE",
    "APPLICATION_REPREPARE_CONFIG_REQUIRED", "APPLICATION_REPREPARE_FACTS_STALE",
    "APPLICATION_REPREPARE_IN_PROGRESS", "APPLICATION_REPREPARE_REVIEW_REQUIRED",
    "APPLICATION_REPREPARE_ROUTE_STALE", "APPLICATION_REPREPARE_STALE",
    "APPLICATION_REPREPARE_STATE_BLOCKED", "APPLICATION_RESUME_BINDING_MISSING",
    "APPLICATION_RESUME_PREFLIGHT_FAILED", "APPLICATION_RESUME_PREFLIGHT_STALE",
    "APPLICATION_RESUME_RECEIPT_MISSING", "APPLICATION_REVIEW_REQUIRED",
    "APPLICATION_ROUTE_IN_PROGRESS", "APPLICATION_ROUTE_REVIEW_REQUIRED",
    "APPLICATION_RUN_CONTRACT_UNSUPPORTED", "APPLICATION_RUN_INPUT_CHANGED",
    "APPLICATION_RUN_IN_PROGRESS", "APPLICATION_RUN_MODE_INVALID",
    "APPLICATION_RUN_REQUEST_INVALID", "APPLICATION_RUN_REQUEST_REUSED",
    "APPLICATION_RUN_SUPPORTING_SCOPE_MISMATCH", "APPLICATION_RUN_SUPPORTING_UNAVAILABLE",
    "APPLICATION_RUN_TARGET_UNSUPPORTED", "ATS_COMPATIBILITY_ATS_SELECTION_INVALID",
    "ATS_UNSUPPORTED", "AUTH_REQUIRED", "AUTOMATION_AI_PROCESSING_DISABLED",
    "AUTOMATION_APPLICATION_PREP_DISABLED", "AUTOMATION_AUTO_SUBMIT_DISABLED",
    "AUTOMATION_COMPANY_DISCOVERY_DISABLED", "AUTOMATION_DISCOVERY_DISABLED",
    "AUTOMATION_DOCUMENT_GENERATION_DISABLED", "AUTOMATION_SWITCH_STATE_INVALID",
    "AVOID_LIST_BLOCKED", "BLOCKED", "BOOTSTRAP_BYTE_LIMIT", "BOOTSTRAP_DEADLINE",
    "BOOTSTRAP_DOCUMENT_LIMIT", "BOOTSTRAP_RATE_BUDGET_INCOMPATIBLE",
    "BOOTSTRAP_REQUEST_LIMIT", "BROWSER_ARTIFACT_TOO_LARGE",
    "BROWSER_CLEANUP_UNCONFIRMED", "BROWSER_COLLECTION_ADMISSION_INVALID",
    "BROWSER_COLLECTION_DISABLED", "BROWSER_COLLECTION_FAILED",
    "BROWSER_CONFIGURATION_INVALID", "BROWSER_DIAGNOSTIC_ADAPTER_REQUIRED",
    "BROWSER_DIAGNOSTIC_BINDING_INVALID", "BROWSER_DIAGNOSTIC_BUDGET_EXCEEDS_PARENT",
    "BROWSER_DIAGNOSTIC_CONFIG_CHANGED", "BROWSER_DIAGNOSTIC_CONTROLS_INVALID",
    "BROWSER_DIAGNOSTIC_FAILED", "BROWSER_DIAGNOSTIC_LEGACY_PARENT_UNSUPPORTED",
    "BROWSER_DIAGNOSTIC_NOT_FOUND", "BROWSER_DIAGNOSTIC_PARENT_ATTEMPT_MISMATCH",
    "BROWSER_DIAGNOSTIC_PARENT_INVALID", "BROWSER_DIAGNOSTIC_PARENT_NOT_FOUND",
    "BROWSER_DIAGNOSTIC_PARENT_NOT_TERMINAL", "BROWSER_DIAGNOSTIC_PROFILE_CHANGED",
    "BROWSER_DIAGNOSTIC_PROFILE_NOT_FOUND", "BROWSER_DIAGNOSTIC_REQUEST_CONFLICT",
    "BROWSER_DIAGNOSTIC_REQUEST_INVALID", "BROWSER_DIAGNOSTIC_SCOPE_CHANGED",
    "BROWSER_DIAGNOSTIC_SOURCE_CHANGED", "BROWSER_DIAGNOSTIC_SOURCE_DISABLED",
    "BROWSER_ITEM_LIMIT", "BROWSER_ORIGIN_INVALID", "BROWSER_OWNER_RECOVERED",
    "BROWSER_PAGE_TOO_LARGE", "BROWSER_PAGE_UNAVAILABLE", "BROWSER_PROFILE_UNSAFE",
    "BROWSER_RELEASE_UNCONFIRMED", "BROWSER_RUNTIME_UNAVAILABLE", "CANCELLED",
    "CANCEL_REQUESTED", "CAPTCHA_REQUIRED", "CLAIM_CONTENT_CHANGED", "CLIENT_CLOSED",
    "COLLECTION_CONTRACT_REQUIRED", "COMPANY_ATS_BINDING_REVIEW_REQUIRED",
    "COMPANY_ATS_ENUMERATION_UNSUPPORTED", "COMPANY_ATS_JOB_TENANT_MISMATCH",
    "COMPANY_ATS_REVIEW_REQUIRED", "COMPANY_ATS_TENANT_REVIEW_REQUIRED",
    "COMPANY_CAREERS_LINK_UNPROVEN", "COMPANY_DISCOVERY_DISABLED",
    "COMPANY_DISCOVERY_REDIRECT_BLOCKED",
    "COMPANY_DISCOVERY_URL_BLOCKED", "COMPANY_DOMAIN_CORROBORATION_REQUIRED",
    "COMPANY_DOMAIN_REVIEW_REQUIRED", "COMPANY_IDENTITY_CHANGED",
    "COMPANY_IDENTITY_REVIEW_REQUIRED", "COMPANY_JOB_ENUMERATION_INVALID",
    "COMPANY_JOB_FEED_STRATEGY_INVALID", "COMPANY_NAME_REQUIRED",
    "COMPANY_OFFICIAL_WEBSITE_NOT_FOUND", "COMPANY_OFFICIAL_WEBSITE_REQUIRED",
    "COMPANY_PAUSED", "COMPANY_SOURCE_DISABLED",
    "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED",
    "COMPANY_STRUCTURED_HTML_APPLY_ROUTE_INVALID",
    "COMPANY_STRUCTURED_HTML_APPLY_ROUTE_REQUIRED", "COMPANY_STRUCTURED_HTML_CROSS_ORIGIN",
    "COMPANY_STRUCTURED_HTML_EMPLOYER_INVALID", "COMPANY_STRUCTURED_HTML_IDENTITY_CONFLICT",
    "COMPANY_STRUCTURED_HTML_ID_INVALID", "COMPANY_STRUCTURED_HTML_INVALID",
    "COMPANY_STRUCTURED_HTML_JOB_LIMIT", "COMPANY_STRUCTURED_HTML_MEDIA_TYPE_INVALID",
    "COMPANY_STRUCTURED_HTML_ORIGIN_INVALID", "COMPANY_STRUCTURED_HTML_SIZE_INVALID",
    "COMPARISON_DATABASE_UNSUPPORTED", "COMPARISON_IDENTITY_CONFLICT",
    "COMPARISON_INPUT_CHANGED", "COMPARISON_INPUT_UNAVAILABLE", "COMPARISON_NOT_FOUND",
    "COMPARISON_OPERATION_INVALID", "COMPARISON_REQUEST_INVALID",
    "COMPARISON_RESULT_UNAVAILABLE", "COMPLETED", "CONFIRMED", "CONTENT_ENCODING_UNSUPPORTED",
    "CONTROLLED_ADMISSION_CONFLICT", "CONTROLLED_ADMISSION_REQUIRED",
    "CONTROLLED_CONTROLS_INVALID", "CONTROLLED_CONTROLS_INVALID_REQUEST",
    "CONTROLLED_CONTROLS_REQUEST_ID_REUSED", "CONTROLLED_DAILY_LIMIT_REACHED",
    "CONTROLLED_DRY_RUN_ACTIVE", "CONTROLLED_DRY_RUN_ADMISSION_REQUIRED",
    "CONTROLLED_DRY_RUN_BROWSER_FAILED", "CONTROLLED_DRY_RUN_DAILY_LIMIT_REACHED",
    "CONTROLLED_DRY_RUN_DOCUMENT_CHANGED", "CONTROLLED_DRY_RUN_FIXTURE_ONLY",
    "CONTROLLED_DRY_RUN_NOT_FOUND", "CONTROLLED_DRY_RUN_PAUSED",
    "CONTROLLED_DRY_RUN_REQUEST_ID_REUSED", "CONTROLLED_DRY_RUN_RETRY_INVALID",
    "CONTROLLED_DRY_RUN_RETRY_REVIEW_REQUIRED", "CONTROLLED_DRY_RUN_REVIEW_REQUIRED",
    "CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED", "CONTROLLED_DRY_RUN_STALE",
    "CONTROLLED_REHEARSAL_PAUSED", "COUNT_MISMATCH", "COUNT_UNKNOWN",
    "COVER_LETTER_COMPANY_UNVERIFIED", "COVER_LETTER_JOB_CONTEXT_MISSING",
    "COVER_LETTER_OPTIONS_INVALID", "COVER_LETTER_RELEVANT_FACTS_MISSING",
    "COVER_LETTER_REVIEW_SELECTION_INVALID", "COVER_LETTER_REVIEW_SELECTION_STALE",
    "DATABASE_POOL_TIMEOUT", "DEAD_LETTERED", "DISABLED", "DISCARDED",
    "DISCOVERY_ATTEMPT_CHANGED", "DISCOVERY_AUTHORIZATION_CHANGED",
    "DISCOVERY_AUTHORIZATION_REQUIRED", "DISCOVERY_BOOTSTRAP_IDENTITY_CHANGED",
    "DISCOVERY_BOOTSTRAP_PROOF_CHANGED", "DISCOVERY_COMPANY_IDENTITY_CHANGED",
    "DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED", "DISCOVERY_ENROLLMENT_RECEIPT_CHANGED",
    "DISCOVERY_PROFILE_CHANGED", "DISCOVERY_SOURCE_CHANGED", "DISCOVERY_TRIGGER_INVALID",
    "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID", "DISCOVER_COLLECTION_CONTROL_INVALID",
    "DISCOVER_PAUSED_AFTER_FAILURE", "DISCOVER_SEARCH_PROFILE_DISABLED",
    "DISCOVER_SEARCH_PROFILE_ID_INVALID", "DISCOVER_SEARCH_PROFILE_PROFILE_MISMATCH",
    "DISCOVER_SEARCH_PROFILE_SOURCE_MISMATCH", "DNS_BUSY", "DNS_EMPTY", "DNS_FAILED",
    "DNS_INVALID", "DNS_NOT_GLOBAL", "DNS_PRIVATE", "DNS_TIMEOUT",
    "DOCUMENT_CONTENT_MISMATCH", "DOCUMENT_DESTINATION_UNSAFE", "DOCUMENT_ERROR",
    "DOCUMENT_FONT_UNAVAILABLE", "DOCUMENT_GENERATION_FAILED", "DOCUMENT_HISTORY_LOCKED",
    "DOCUMENT_JOB_CHANGED", "DOCUMENT_JOB_IDENTITY_MISSING", "DOCUMENT_JOB_MISMATCH",
    "DOCUMENT_NOT_SELECTED", "DOCUMENT_NO_APPROVED_FACTS",
    "DOCUMENT_PREVIEW_STORAGE_UNSAFE", "DOCUMENT_PROFILE_CHANGED",
    "DOCUMENT_SELECTION_INVALID", "DOCUMENT_UNSUPPORTED_GLYPH", "DRAFT",
    "DRY_RUN_COMPLETE", "DYNAMIC_REQUIRED_FIELDS_REVIEW_REQUIRED", "EXTERNALLY_APPLIED",
    "EXTERNAL_DOCUMENTATION_HTTPS_REQUIRED", "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED",
    "EXTERNAL_DOCUMENTATION_UNVERIFIED", "FAILED", "FETCH_DEADLINE", "FIELD_UNKNOWN",
    "FILLING", "FIXTURE_OPERATION_DISABLED", "FIXTURE_SEARCH_DESCRIPTORS_UNSUPPORTED",
    "FIXTURE_SEARCH_DISABLED", "FIXTURE_SEARCH_NOT_FOUND", "FIXTURE_SEARCH_SOURCE_SCOPE",
    "FIXTURE_SOURCE_BLOCKED", "FORM_CHANGED", "FORM_FIELDS_INVALID",
    "FORM_FIELD_REVIEW_REQUIRED", "FORM_REVIEW_ANALYSIS_FAILED",
    "FORM_REVIEW_ANALYSIS_INVALID", "FORM_REVIEW_APPLICATION_NOT_FOUND",
    "FORM_REVIEW_CONTENT_TYPE_UNSUPPORTED", "FORM_REVIEW_FAILED",
    "FORM_REVIEW_FETCH_FAILED", "FORM_REVIEW_HTML_TOO_LARGE",
    "FORM_REVIEW_IDEMPOTENCY_CONFLICT", "FORM_REVIEW_INPUT_STALE",
    "FORM_REVIEW_OCR_FAILED", "FORM_REVIEW_OPERATION_INVALID",
    "FORM_REVIEW_PROCESS_CLEANUP_UNPROVED", "FORM_REVIEW_ROUTE_UNSUPPORTED",
    "HTTP_STATUS_BLOCKED", "HTTP_STATUS_ERROR", "INVALID_CLIENT_TIMEOUT",
    "JD_QUALITY_CONTEXT_STALE",
    "JOB_CLOSED", "LEASE_EXPIRED", "LEVER_CANDIDATE_POLICY_INVALID",
    "LEVER_CANDIDATE_TRANSPORT_INVALID", "LEVER_INERT_CLAIM_ABORTED",
    "LEVER_INERT_CLAIM_EXPIRED", "MANUAL_REVIEW_REQUIRED",
    "MOCK_DYNAMIC_INPUTS_CHANGED", "MOCK_DYNAMIC_REVIEW_UNAVAILABLE",
    "MOCK_DYNAMIC_SHAPE_INVALID", "MOCK_DYNAMIC_SHAPE_INVALID_REQUEST",
    "MOCK_DYNAMIC_SHAPE_REQUEST_ID_REUSED", "MOCK_DYNAMIC_SHAPE_STALE",
    "MOCK_DYNAMIC_TARGET_UNSUPPORTED", "MONITOR_ACTIVE_OPERATION",
    "MONITOR_ATS_IDENTITY_CHANGED", "MONITOR_ATS_PARSER_CHANGED",
    "MONITOR_ATS_PROVIDER_CHANGED", "MONITOR_ATS_TENANT_CHANGED",
    "MONITOR_AUTHORIZATION_REQUIRED", "MONITOR_CAREER_URL_CHANGED",
    "MONITOR_COMPANY_IDENTITY_CHANGED", "MONITOR_COOLDOWN",
    "MONITOR_DOMAIN_AUTHORIZATION_CHANGED", "MONITOR_FEED_CHANGED",
    "MONITOR_INTERVAL_INVALID", "MONITOR_MIGRATION_REVIEW_PENDING",
    "MONITOR_OPERATION_LEASE_EXPIRED", "MONITOR_OPERATION_OWNERSHIP_CHANGED",
    "MONITOR_OPERATION_PARAMS_INVALID", "MONITOR_OPERATION_SUPERSEDED",
    "MONITOR_ORIGIN_CHANGED", "MONITOR_ORIGIN_INVALID",
    "MONITOR_PERSONAL_WORKSPACE_REQUIRED", "MONITOR_POLICY_CHANGED",
    "MONITOR_PROFILE_REQUIRED", "MONITOR_RATE_DEFERRED",
    "MONITOR_REDISCOVERY_REQUEST_CONFLICT", "MONITOR_REDISCOVERY_REQUEST_INVALID",
    "MONITOR_REDISCOVERY_SOURCE_OUT_OF_SCOPE", "MONITOR_REFRESH_OPERATION_INVALID",
    "MONITOR_REFRESH_RECEIPT_INVALID", "MONITOR_REFRESH_RECEIPT_NOT_FOUND",
    "MONITOR_REFRESH_REQUEST_INVALID", "MONITOR_REPLACEMENT_ALREADY_APPLIED",
    "MONITOR_REPLACEMENT_APPROVAL_REQUIRED", "MONITOR_REPLACEMENT_DOMAIN_UNVERIFIED",
    "MONITOR_REPLACEMENT_EVIDENCE_INVALID", "MONITOR_REPLACEMENT_IDENTITY_INVALID",
    "MONITOR_REPLACEMENT_IDENTITY_NOT_DISTINCT", "MONITOR_REPLACEMENT_OPERATION_STALE",
    "MONITOR_REPLACEMENT_ORIGIN_INVALID", "MONITOR_REPLACEMENT_PROFILE_STALE",
    "MONITOR_REPLACEMENT_PROPOSAL_STALE", "MONITOR_REPLACEMENT_RECEIPT_INVALID",
    "MONITOR_REPLACEMENT_SOURCE_CONFLICT", "MONITOR_REPLACEMENT_SOURCE_STALE",
    "MONITOR_REVIEW_REQUIRED", "MONITOR_REVISION_CONFLICT", "MONITOR_SEARCH_PAUSED",
    "MONITOR_SEARCH_PROFILE_CHANGED", "MONITOR_SOURCE_CHANGED",
    "MONITOR_SOURCE_DISABLED", "MONITOR_SOURCE_REPLACED",
    "MONITOR_SOURCE_UNSUPPORTED", "MONITOR_SOURCE_VERSION_CONFLICT",
    "MONITOR_TIME_INVALID", "MONITOR_VERIFY_ADMISSION_INVALID",
    "MONITOR_VERIFY_ADMISSION_MISMATCH", "MONITOR_VERIFY_ADMISSION_MISSING",
    "MONITOR_VERIFY_INTENT_INVALID", "MONITOR_VERIFY_INVALID",
    "MONITOR_VERIFY_OPERATION_INVALID", "MONITOR_VERIFY_PRIOR_OPERATION_INVALID",
    "MONITOR_VERIFY_REQUEST_CONFLICT", "MONITOR_VERIFY_REQUEST_INVALID",
    "MONITOR_VERIFY_REQUEST_NOT_FOUND", "MONITOR_VERIFY_RESULT_INVALID",
    "MONITOR_VERIFY_SOURCE_OUT_OF_SCOPE", "MONITOR_VERIFY_VERSION_INVALID",
    "NETWORK_ERROR", "NETWORK_FAILED", "OPERATION_CONTROL_UNAVAILABLE",
    "OPERATION_FAILED", "OPERATION_TIMEOUT", "OPERATION_TYPE_INVALID", "OUTPUT_EMPTY",
    "OUTPUT_VALID", "OWNED_ATS_ASHBY_SUBMISSION_UNSUPPORTED", "PAGE_BUDGET_EXHAUSTED",
    "PAGE_BUDGET_REQUIRED", "PIPELINE_CONFIRMATION_REQUIRED",
    "PIPELINE_DISCOVERY_NOT_FOUND", "PIPELINE_DISCOVERY_NOT_READY",
    "PIPELINE_JOB_NOT_FROM_DISCOVERY", "PIPELINE_MOCK_CONFIRMATION_REQUIRED",
    "PIPELINE_MOCK_RUN_REQUEST_REUSED", "PIPELINE_ROUTE_UNSUPPORTED",
    "PIPELINE_TARGET_UNSUPPORTED", "PIPELINE_TRACKING_REQUEST_REUSED",
    "PIPELINE_TRACKING_USER_CONFIRMATION_REQUIRED", "PLAYWRIGHT_TIMEOUT", "PREPARED",
    "PREPARED_DOCUMENT_SET_INCOMPLETE", "PRE_SUBMIT_REVIEW_REQUIRED",
    "PROFILE_NOT_FOUND", "PROFILE_VERSION_CHANGED", "PROVIDER_UNSUPPORTED",
    "PUBLIC_FETCH_FAILED", "QUESTION_PREFLIGHT_STALE", "QUEUED", "QUEUE_TIMEOUT",
    "RATE_LIMITED", "READY_TO_SUBMIT", "RECONCILIATION_REQUIRED", "REDIRECT_BLOCKED",
    "REDIRECT_LIMIT", "REDIRECT_LOCATION_MISSING", "REDIRECT_LOOP", "REJECTED",
    "REQUEST_BUDGET", "RESPONSE_HEADERS_TOO_LARGE", "RESPONSE_LENGTH_INVALID",
    "RESPONSE_TOO_LARGE", "RESUME_EXTRACTION_CLEANUP_UNPROVED",
    "RESUME_EXTRACTION_DATABASE_UNSUPPORTED", "RESUME_EXTRACTION_IDENTITY_CONFLICT",
    "RESUME_EXTRACTION_IDENTITY_INVALID", "RESUME_EXTRACTION_NOT_FOUND",
    "RESUME_EXTRACTION_OPERATION_INVALID", "RESUME_EXTRACTION_RESULT_UNAVAILABLE",
    "RESUME_EXTRACTION_SOURCE_CHANGED", "RESUME_EXTRACTION_SOURCE_INVALID",
    "RESUME_PAGE_FIT_PREVIEW_STALE_JOB", "RESUME_REPHRASE_CONTEXT_INVALID",
    "RESUME_REPHRASE_FACTS_CHANGED", "RESUME_REPHRASE_FACT_INVALID",
    "RESUME_REPHRASE_INVALID", "RESUME_REPHRASE_REVIEW_REQUIRED",
    "RESUME_REPHRASE_SELECTION_REQUIRED", "RESUME_REPHRASE_SOURCE_CHANGED",
    "RESUME_TEMPLATE_SELECTION_INVALID", "RESUME_TEMPLATE_VERSION_REQUIRED",
    "RESUME_TEMPLATE_VERSION_STALE", "RETRY_LIMIT", "REVIEW_REQUIRED",
    "ROBOTS_DENIED", "ROBOTS_UNAVAILABLE", "ROLE_LENS_CONTEXT_STALE",
    "ROLE_LENS_VERSION_INVALID", "SAVED_SEARCH_DELETED", "SAVED_SEARCH_PAUSED",
    "SEARCH_PROFILE_NOT_FOUND", "SENSITIVE_FIELD", "SOURCE_ALIAS_CONFLICT",
    "SOURCE_BACKOFF", "SOURCE_BLOCKED", "SOURCE_CHANGED",
    "SOURCE_COLLECTION_FAILED", "SOURCE_COMPANY_IDENTITY_CONFLICT",
    "SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED", "SOURCE_CONFIGURATION_CHANGED",
    "SOURCE_COOLDOWN", "SOURCE_CREDENTIALS_UNSUPPORTED",
    "SOURCE_DETAIL_IDENTITY_MISMATCH", "SOURCE_DISABLED", "SOURCE_DUPLICATE_JOB_ID",
    "SOURCE_HTTP_401", "SOURCE_HTTP_403", "SOURCE_HTTP_404", "SOURCE_HTTP_410",
    "SOURCE_HTTP_429", "SOURCE_HTTP_CLIENT_CLOSED", "SOURCE_HTTP_ERROR",
    "SOURCE_INVALID_CONTENT_TYPE", "SOURCE_INVALID_ENDPOINT", "SOURCE_INVALID_FORMAT",
    "SOURCE_INVALID_JOB", "SOURCE_INVALID_JOB_LOCATION", "SOURCE_INVALID_JSON",
    "SOURCE_INVALID_RATE_LIMIT", "SOURCE_INVALID_REQUEST_TIMEOUT",
    "SOURCE_INVALID_RESPONSE", "SOURCE_INVALID_TENANT", "SOURCE_INVENTORY_CHANGED",
    "SOURCE_JOB_ID_MISMATCH", "SOURCE_JOB_LIMIT", "SOURCE_JOB_NOT_FOUND",
    "SOURCE_JOIN_CONFLICT", "SOURCE_JOIN_MISMATCH", "SOURCE_JOIN_MISSING",
    "SOURCE_NETWORK_ERROR", "SOURCE_NO_VALID_JOBS", "SOURCE_PAUSED",
    "SOURCE_PAYLOAD_INVALID", "SOURCE_PAYLOAD_LIMIT", "SOURCE_PREVIEW_NOT_ENABLED",
    "SOURCE_RATE_LIMITED", "SOURCE_REDIRECT_BLOCKED",
    "SOURCE_ROUTE_IDENTITY_CONFLICT", "SOURCE_SERVER_ERROR",
    "SOURCE_SUBMISSION_POLICY_INVALID", "SOURCE_TIMEOUT", "SOURCE_TIME_LIMIT",
    "SOURCE_TRANSPORT_UNSUPPORTED", "SOURCE_TRUNCATED", "SOURCE_UNAVAILABLE",
    "SOURCE_UNSUPPORTED", "STALE_PREFLIGHT", "STARTED", "STORY_NOT_SELECTABLE",
    "STORY_SELECTION_CONTEXT_STALE", "STORY_SELECTION_INVALID", "STRUCTURE_INVALID",
    "SUBMISSION_UNCONFIRMED", "SUBMITTING", "SUCCESS_ARTIFACT_VERIFIED",
    "TAIL_MISMATCH", "TIMEOUT", "TIMEOUT_UNCLASSIFIED", "TIME_BUDGET_REQUIRED",
    "TRANSPORT_TRANSIENT", "UNIDENTIFIABLE_FIELD", "UNKNOWN",
    "UNKNOWN_DYNAMIC_REQUIRED_FIELD", "UNKNOWN_FIELD", "UNKNOWN_QUESTION",
    "UNMAPPED_REQUIRED_QUESTION", "UNSUPPORTED_ATS", "UNSUPPORTED_CLAIM",
    "UNSUPPORTED_FIELD_TYPE", "UPLOAD_ATTEMPT_NOT_ACTIVE",
    "UPLOAD_BROWSER_BYTES_MISMATCH", "UPLOAD_CONTENT_CHANGED",
    "UPLOAD_DOCUMENT_ID_INVALID", "UPLOAD_FAILED", "UPLOAD_FILENAME_INVALID",
    "UPLOAD_FILE_UNAVAILABLE", "UPLOAD_INTEGRITY_FAILED", "UPLOAD_KIND_UNSUPPORTED",
    "UPLOAD_MANIFEST_ALREADY_RECORDED", "UPLOAD_MANIFEST_INVALID",
    "UPLOAD_MEDIA_TYPE_INVALID", "UPLOAD_PREPARED_PDF_INVALID", "UPLOAD_SET_INVALID",
    "UPLOAD_SIZE_INVALID", "URL_NOT_ALLOWED", "USER_INTERVENTION_REQUIRED",
    "VALIDATION_FAILED", "VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED",
})
_PUBLIC_EXCEPTION_ERRORS = frozenset({
    "ArithmeticError", "AssertionError", "AttributeError", "BaseException",
    "BlockingIOError", "BrokenPipeError", "CertificateError", "ChildProcessError",
    "ConnectError", "ConnectTimeout", "ConnectionAbortedError", "ConnectionError",
    "ConnectionRefusedError", "ConnectionResetError", "DBAPIError", "DataError",
    "DatabaseError", "DisconnectionError", "EOFError", "EnvironmentError", "Error",
    "Exception", "FileExistsError", "FileNotFoundError", "FloatingPointError",
    "HTTPError", "HTTPStatusError", "IOError", "ImportError", "IndentationError",
    "IndexError", "IntegrityError", "InterfaceError", "InternalError",
    "InterruptedError", "InvalidRequestError", "InvalidURL", "IsADirectoryError",
    "JSONDecodeError", "JobTimeoutException", "KeyError", "KeyboardInterrupt",
    "LocalProtocolError", "LookupError", "MemoryError", "ModuleNotFoundError",
    "NameError", "NoResultFound", "NotADirectoryError", "NotImplementedError",
    "NotSupportedError", "OSError", "OperationCancelled",
    "OperationControlUnavailable", "OperationTimedOut", "OperationalError",
    "OverflowError", "PermissionError", "PlaywrightError", "PoolTimeout",
    "ProgrammingError", "ProtocolError", "ReadError", "ReadTimeout", "RecursionError",
    "ReferenceError", "RemoteProtocolError", "RequestError", "RuntimeError",
    "RuntimeWarning", "SQLAlchemyError", "SSLError", "SourceCollectionBoundaryError",
    "StatementError", "StopAsyncIteration", "StopIteration", "SyntaxError",
    "SystemError", "SystemExit", "TabError", "TargetClosedError", "TimeoutError",
    "TransportError", "TypeError", "URLError", "UnboundLocalError",
    "UnicodeDecodeError", "UnicodeEncodeError", "UnicodeError",
    "UnicodeTranslateError", "UploadIntegrityError", "UserWarning", "ValueError",
    "Warning", "WriteError",
    "WriteTimeout", "ZeroDivisionError",
})
_TERMINAL_STATES = {"COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "DEAD_LETTERED", "DISCARDED"}
_TRANSITIONS = {
    "QUEUED": {"QUEUED", "RUNNING", "CANCELLED", "BLOCKED"},
    "RUNNING": {"RUNNING", *_TERMINAL_STATES},
}


def _validate_code(value, label, *, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not _ERROR_CODE.fullmatch(value):
        raise ValueError(f"{label}_INVALID")
    return value


def _sanitize_recovery_metadata(value):
    if not isinstance(value, dict) or set(value) - _RECOVERY_KEYS or len(value) > len(_RECOVERY_KEYS):
        raise ValueError("RECOVERY_METADATA_INVALID")
    cleaned = {}
    if "error_category" in value:
        cleaned["error_category"] = validate_operation_error_category(value["error_category"])
    if "action" in value:
        action = value["action"]
        if not isinstance(action, str) or action not in _RECOVERY_ACTIONS:
            raise ValueError("RECOVERY_METADATA_INVALID")
        cleaned["action"] = action
    for key in ("reason_code", "next_step"):
        if key in value:
            cleaned[key] = _validate_code(value[key], "RECOVERY_METADATA")
    if "retry_after_seconds" in value:
        delay = value["retry_after_seconds"]
        if type(delay) is not int or not 0 <= delay <= 86400:
            raise ValueError("RECOVERY_METADATA_INVALID")
        cleaned["retry_after_seconds"] = delay
    if "retryable" in value:
        if type(value["retryable"]) is not bool:
            raise ValueError("RECOVERY_METADATA_INVALID")
        cleaned["retryable"] = value["retryable"]
    return cleaned


def _recovery_summary(value):
    metadata = value if isinstance(value, dict) else {}
    action = metadata.get("action")
    reason = metadata.get("reason_code")
    if action and reason:
        return f"{action}: {reason}"
    return action or reason or ""


def _public_scalar(value):
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return _DROP


def _public_step_code(value):
    return value if type(value) is str and value in _PUBLIC_STEP_CODES else None


def _public_identifier(value, pattern=_PUBLIC_PARAM_ID):
    """Omit opaque marker-like tokens while keeping bounded public identifiers."""
    if type(value) is not str or pattern.fullmatch(value) is None:
        return _DROP
    if not (value.isascii()
            and (any("a" <= character <= "z" for character in value)
                 or not any(character.isalpha() for character in value))):
        return _DROP
    return value


def _public_definition_token(value, *, max_length=100):
    """Keep bounded user-defined criteria tokens while omitting marker/private text."""
    if (type(value) is not str or not 1 <= len(value) <= max_length
            or value != value.strip() or not value.isprintable()
            or _PUBLIC_DEFINITION_TOKEN.fullmatch(value) is None):
        return _DROP
    words = value.split()
    if (not 1 <= len(words) <= 3
            or any(len(word) > 24 for word in words)
            or _PUBLIC_DEFINITION_PRIVATE.search(value) is not None):
        return _DROP
    if _PUBLIC_DEFINITION_NUMBER.search(value) is not None:
        from services.discovery.skill_taxonomy import canonical_skill_id

        if canonical_skill_id(value) is None:
            return _DROP
    if not any(character.islower() for character in value):
        compact = "".join(character for character in value if character.isalnum())
        if len(compact) > 8:
            return _DROP
    return value


def _public_skill_token(value):
    from services.discovery.skill_taxonomy import canonical_skill_id

    return value if type(value) is str and canonical_skill_id(value) is not None else _DROP


def _public_instant(value):
    if type(value) is not str or _PUBLIC_INSTANT.fullmatch(value) is None:
        return _DROP
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return _DROP
        parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return _DROP
    return value


def _public_operation_param(key, value):
    """Project one allowlisted fallback parameter using explicit key-safe shapes."""
    if value is None:
        return None
    if key in _PUBLIC_BOOL_PARAM_KEYS:
        return value if type(value) is bool else _DROP
    bounds = _PUBLIC_INT_PARAM_BOUNDS.get(key)
    if bounds is not None:
        low, high = bounds
        return value if type(value) is int and low <= value <= high else _DROP
    if key in _PUBLIC_HEX_PARAM_KEYS:
        return value if type(value) is str and _PUBLIC_HEX64.fullmatch(value) else _DROP
    if key in _PUBLIC_PROFILE_VERSION_PARAM_KEYS:
        if type(value) is int:
            return value if 0 <= value <= 1_000_000 else _DROP
        if type(value) is str and _PUBLIC_PARAM_PROFILE_VERSION.fullmatch(value):
            return value
        return _DROP
    if key == "campaign_configuration_version":
        return value if type(value) is str and _PUBLIC_CAMPAIGN_VERSION.fullmatch(value) else _DROP
    if key in _PUBLIC_TIMESTAMP_PARAM_KEYS:
        return _public_instant(value)
    if key in ("source_language", "document_language"):
        return value if type(value) is str and _PUBLIC_LANGUAGE.fullmatch(value) else _DROP
    if key == "provider":
        return value if type(value) is str and _PUBLIC_PROVIDER.fullmatch(value) else _DROP
    if key == "role_lens_id":
        return value if type(value) is str and _PUBLIC_ROLE_LENS_ID.fullmatch(value) else _DROP
    if key == "tenant":
        return _public_identifier(value, _PUBLIC_TENANT_ID)
    if key in _PUBLIC_ID_PARAM_KEYS:
        return _public_identifier(value)
    if key == "cover_letter_style":
        if isinstance(value, list):
            return [item for item in value
                    if type(item) is str and item in _PUBLIC_COVER_LETTER_STYLES]
        return value if type(value) is str and value in _PUBLIC_COVER_LETTER_STYLES else _DROP
    if key in _PUBLIC_PARAM_ENUMS:
        return value if type(value) is str and value in _PUBLIC_PARAM_ENUMS[key] else _DROP
    if key in _PUBLIC_LIST_ID_PARAM_KEYS:
        if not isinstance(value, list):
            return _DROP
        cleaned = []
        for item in value:
            identifier = _public_identifier(item)
            if identifier is not _DROP:
                cleaned.append(identifier)
        return cleaned
    return _DROP


def _public_containment_param(key, value):
    """Project only the safe scalar containment identities with strict types."""
    if key == "discovery_request_id":
        return _public_identifier(value, _PUBLIC_CONTAINMENT_REQUEST_ID)
    if key == "discovery_request_revision":
        if type(value) is int and 1 <= value <= 1_000_000:
            return value
        return _DROP
    if key == "native_posting_id":
        if type(value) is int and 1 <= value <= (1 << 63) - 1:
            return value
        return _DROP
    return _public_criteria_value(value)


def _public_params_digest(value):
    """Match the canonical digest used by internal containment bindings."""
    try:
        return hashlib.sha256(json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")).hexdigest()
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None


def _public_criteria_value(value):
    if isinstance(value, list):
        cleaned = []
        for item in value:
            scalar = _public_scalar(item)
            if scalar is not _DROP:
                cleaned.append(scalar)
        return cleaned
    return _public_scalar(value)


def _public_mapping(value, keys):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key, raw in value.items():
        if key not in keys:
            continue
        item = _public_scalar(raw)
        if item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_campaign_configuration(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key in _PUBLIC_CAMPAIGN_CONFIGURATION_KEYS:
        if key not in value:
            continue
        raw = value[key]
        if key == "document_policy":
            item = _public_mapping(raw, _PUBLIC_DOCUMENT_POLICY_KEYS)
            if isinstance(item, dict):
                mode = item.get("mode")
                if "mode" in item and (type(mode) is not str or mode not in _PUBLIC_DOCUMENT_POLICY_MODES):
                    del item["mode"]
                if "require_user_review" in item and type(item["require_user_review"]) is not bool:
                    del item["require_user_review"]
        elif key == "automation_policy":
            item = _public_mapping(raw, _PUBLIC_AUTOMATION_POLICY_KEYS)
            if isinstance(item, dict):
                item = {name: flag for name, flag in item.items() if type(flag) is bool}
        elif key == "limits":
            item = _public_mapping(raw, _PUBLIC_CAMPAIGN_LIMIT_KEYS)
            if isinstance(item, dict):
                item = {name: count for name, count in item.items()
                        if count is None or (type(count) is int and 0 <= count <= 1_000_000)}
        elif key == "schema_version":
            item = raw if type(raw) is int and 0 <= raw <= 1000 else _DROP
        elif key == "configuration_version":
            item = raw if type(raw) is str and _PUBLIC_CAMPAIGN_VERSION.fullmatch(raw) else _DROP
        else:
            item = _public_scalar(raw)
        if item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_scheduler(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key, raw in value.items():
        if key not in _PUBLIC_SCHEDULER_KEYS:
            continue
        if key == "window":
            item = _public_mapping(raw, _PUBLIC_SCHEDULER_WINDOW_KEYS)
        else:
            item = _public_scalar(raw)
        if item is not _DROP:
            cleaned[key] = item
    if "enabled" in cleaned and type(cleaned["enabled"]) is not bool:
        del cleaned["enabled"]
    interval = cleaned.get("interval_seconds")
    if "interval_seconds" in cleaned and (type(interval) is not int or not 1 <= interval <= 604800):
        del cleaned["interval_seconds"]
    window = cleaned.get("window")
    if isinstance(window, dict):
        time_zone = window.get("time_zone")
        if ("time_zone" in window
                and (type(time_zone) is not str
                     or _PUBLIC_TIME_ZONE.fullmatch(time_zone) is None
                     or (time_zone not in {"GMT", "UTC"}
                         and not any("a" <= character <= "z" for character in time_zone)))):
            del window["time_zone"]
        for field in ("start_local", "end_local"):
            if field in window and (type(window[field]) is not str
                                    or _PUBLIC_LOCAL_TIME.fullmatch(window[field]) is None):
                del window[field]
    return cleaned


def _public_technology_aliases(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for canonical, aliases in value.items():
        public_canonical = _public_definition_token(canonical)
        if public_canonical is _DROP or not isinstance(aliases, list):
            continue
        public_aliases = []
        for alias in aliases:
            public_alias = _public_definition_token(alias)
            if public_alias is not _DROP:
                public_aliases.append(public_alias)
        if public_aliases:
            cleaned[public_canonical] = public_aliases
    return cleaned


def _public_job_filters(value):
    if not isinstance(value, dict):
        return _DROP

    cleaned = {}
    for key in _PUBLIC_JOB_FILTER_KEYS:
        if key not in value:
            continue
        raw = value[key]
        if key in ("q", "title", "company", "location"):
            item = "" if raw == "" else _public_definition_token(raw, max_length=200)
        elif key in ("include_dismissed", "include_blacklisted"):
            item = raw if type(raw) is bool else _DROP
        elif key in ("provider", "ats_provider"):
            item = raw if (raw == "" or (type(raw) is str
                                        and _PUBLIC_PROVIDER.fullmatch(raw))) else _DROP
        elif key in ("salary_min", "salary_max"):
            if type(raw) is str:
                item = raw if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", raw) else _DROP
            elif type(raw) in (int, float) and math.isfinite(raw) and 0 <= raw <= 100_000_000:
                item = raw
            else:
                item = _DROP
        elif key == "min_match_score":
            if type(raw) is str:
                item = (raw if raw.isascii() and raw.isdigit() and len(raw) <= 3
                        and 0 <= int(raw) <= 100 else _DROP)
            elif type(raw) is int and 0 <= raw <= 100:
                item = raw
            else:
                item = _DROP
        elif key in _PUBLIC_JOB_FILTER_ENUMS:
            item = raw if type(raw) is str and raw in _PUBLIC_JOB_FILTER_ENUMS[key] else _DROP
        elif key in ("skill", "job_source_id"):
            if key == "skill":
                item = "" if raw == "" else _public_skill_token(raw)
            else:
                item = "" if raw == "" else _public_identifier(raw)
        else:
            item = _public_scalar(raw)
        if item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_campaign_criteria(value):
    if not isinstance(value, dict):
        return _DROP

    cleaned = {}
    for key, raw in value.items():
        if key not in _PUBLIC_CAMPAIGN_CRITERIA_KEYS:
            continue
        if key == "campaign_configuration":
            item = _public_campaign_configuration(raw)
        elif key == "scheduler":
            item = _public_scheduler(raw)
        elif key == "job_filters":
            item = _public_job_filters(raw)
        elif key == "technology_aliases":
            item = _public_technology_aliases(raw)
        elif key in _PUBLIC_CAMPAIGN_LIST_KEYS:
            if isinstance(raw, list):
                item = []
                for entry in raw:
                    if type(entry) is not str:
                        continue
                    if key in {"required_skills", "optional_skills", "excluded_skills"}:
                        public_skill = _public_skill_token(entry)
                        if public_skill is not _DROP:
                            item.append(public_skill)
                    else:
                        public_entry = _public_definition_token(entry, max_length=200)
                        if public_entry is not _DROP:
                            item.append(public_entry)
            else:
                if type(raw) is str:
                    if key in {"required_skills", "optional_skills", "excluded_skills"}:
                        item = _public_skill_token(raw)
                    else:
                        item = _public_definition_token(raw, max_length=200)
                else:
                    item = _public_scalar(raw)
        elif key in _PUBLIC_CAMPAIGN_BOOL_KEYS:
            item = raw if type(raw) is bool else _DROP
        elif key in _PUBLIC_CAMPAIGN_NUMBER_KEYS:
            item = raw if (raw is None
                           or (type(raw) in (int, float) and math.isfinite(raw))) else _DROP
        elif key in _PUBLIC_CAMPAIGN_ENUMS:
            if key == "salary_period" and raw is None:
                item = None
            else:
                item = raw if type(raw) is str and raw in _PUBLIC_CAMPAIGN_ENUMS[key] else _DROP
        elif key == "remote_residence_state":
            item = raw if (raw is None
                           or (type(raw) is str and len(raw) == 2 and raw.isalpha())) else _DROP
        elif key in ("date_start", "date_end"):
            item = raw if (raw is None
                           or (type(raw) is str and _PUBLIC_DATE_BOUND.fullmatch(raw))) else _DROP
        else:
            item = _public_scalar(raw)
        if item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_campaign_snapshot(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key, raw in value.items():
        if key not in _PUBLIC_CAMPAIGN_SNAPSHOT_KEYS:
            continue
        if key == "criteria":
            item = _public_campaign_criteria(raw)
        elif key == "source_ids":
            if isinstance(raw, list):
                item = []
                for identifier in raw:
                    public_identifier = _public_identifier(identifier)
                    if public_identifier is not _DROP:
                        item.append(public_identifier)
            else:
                item = None
        elif key == "id":
            item = _public_identifier(raw)
        elif key == "updated_at":
            item = _public_instant(raw)
        elif key == "name":
            item = _public_definition_token(raw, max_length=200)
        elif type(raw) is str:
            item = raw
        else:
            item = None
        if item is not None and item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_preparation_priority(value):
    from services.matching.preparation_priority import POLICY, public_priority_scalar

    cleaned = _public_mapping(value, _PUBLIC_PREPARATION_PRIORITY_KEYS)
    if cleaned is _DROP:
        return _DROP
    tier = cleaned.get("tier")
    if "tier" in cleaned and (type(tier) is not int or not 0 <= tier <= 5):
        del cleaned["tier"]
    for key in ("queue_priority", "enqueued_at"):
        if key in cleaned:
            item = public_priority_scalar(key, cleaned[key])
            if item is None:
                del cleaned[key]
            else:
                cleaned[key] = item
    enums = {
        "policy": {POLICY},
        "freshness_band": {"FRESH", "RECENT", "AGING", "STALE", "UNKNOWN"},
        "timestamp_source": {"attributes.reported_posted_at",
                             "attributes.reported_posted_at_raw", "job.posted_at",
                             "attributes.first_seen_at", "job.created_at", "UNKNOWN"},
        "timestamp_kind": {"POSTED", "FIRST_SEEN", "CREATED", "UNKNOWN"},
        "timestamp_state": {"KNOWN", "INVALID", "FUTURE", "UNKNOWN"},
    }
    for key, allowed in enums.items():
        if key in cleaned and (type(cleaned[key]) is not str or cleaned[key] not in allowed):
            del cleaned[key]
    if "match_score" in cleaned:
        score = cleaned["match_score"]
        if score is not None and (type(score) not in (int, float) or not 0 <= score <= 100):
            del cleaned["match_score"]
    return cleaned


def _public_collection_contract(value):
    if not isinstance(value, dict):
        return _DROP
    # Tail values and field names are caller supplied and can contain PII.
    # Only the bounded count has a safe, independently verifiable type.
    count = value.get("expected_count")
    if type(count) is int and 0 <= count <= 100_000:
        return {"expected_count": count}
    return {}


def _public_browser_admission_binding(value):
    if not isinstance(value, dict):
        return _DROP
    version = value.get("version")
    digest = value.get("digest")
    db_digest = value.get("db_scope_digest")
    if (type(version) is not int
            or type(digest) is not str or _PUBLIC_HEX64.fullmatch(digest) is None
            or type(db_digest) is not str or _PUBLIC_HEX64.fullmatch(db_digest) is None):
        return _DROP
    return {"version": version, "digest": digest, "db_scope_digest": db_digest}


def _public_recovery_metadata(value):
    """Project only validated recovery metadata fields; drop private or invalid values."""
    if not isinstance(value, dict):
        return {}
    cleaned = {}
    action = value.get("action")
    if type(action) is str and action in _RECOVERY_ACTIONS:
        cleaned["action"] = action
    reason = value.get("reason_code")
    if type(reason) is str and (reason in _PUBLIC_RECOVERY_REASONS
                               or reason in OPERATION_ERROR_CATEGORIES
                               or re.fullmatch(r"SOURCE_HTTP_5[0-9]{2}", reason)):
        cleaned["reason_code"] = reason
    next_step = _public_step_code(value.get("next_step"))
    if next_step is not None:
        cleaned["next_step"] = next_step
    category = value.get("error_category")
    if type(category) is str and category in OPERATION_ERROR_CATEGORIES:
        cleaned["error_category"] = category
    delay = value.get("retry_after_seconds")
    if type(delay) is int and 0 <= delay <= 86400:
        cleaned["retry_after_seconds"] = delay
    retryable = value.get("retryable")
    if type(retryable) is bool:
        cleaned["retryable"] = retryable
    return cleaned


def _public_operation_error(value):
    """Emit only a bounded allowlist of known operation error codes or exception names."""
    if type(value) is not str:
        return None
    if value in _PUBLIC_OPERATION_ERRORS or value in _PUBLIC_EXCEPTION_ERRORS:
        return value
    if _PUBLIC_SOURCE_HTTP_ERROR.fullmatch(value):
        return value
    return None


def operation_public_record(row):
    """Preserve the legacy record shape using only verified safe fields."""
    result = dict(row)
    params = result.get("params")
    public_params = {}
    if isinstance(params, dict):
        for key, value in params.items():
            if key not in _PUBLIC_OPERATION_PARAM_KEYS:
                continue
            if key == "campaign_snapshot":
                item = _public_campaign_snapshot(value)
            elif key == "preparation_priority":
                item = _public_preparation_priority(value)
            elif key == "collection_contract":
                item = _public_collection_contract(value)
            elif key == "browser_admission_binding":
                item = _public_browser_admission_binding(value)
            elif key in {"discovery_request_id", "discovery_request_revision", "native_posting_id"}:
                item = _public_containment_param(key, value)
            else:
                item = _public_operation_param(key, value)
            if item is not _DROP:
                public_params[key] = item
    result["params"] = public_params
    # Hash only the emitted allowlisted projection; raw parameter integrity
    # bindings remain internal and are never exposed on ordinary readbacks.
    result["public_params_sha256"] = (
        _public_params_digest(public_params) if isinstance(params, dict) else None)
    metadata = _public_recovery_metadata(result.get("recovery_metadata"))
    result["recovery_metadata"] = metadata
    if "error" in result:
        result["error"] = _public_operation_error(result["error"])
    result["current_step"] = _public_step_code(result.get("current_step"))
    category = metadata.get("error_category")
    result["error_category"] = (category if type(category) is str and category in OPERATION_ERROR_CATEGORIES
                                else operation_error_category(result.get("error")))
    if result.get("state") in {"COMPLETED", "CANCELLED"}:
        result["error_category"] = None
    return result


def _read_model(row, *, job_id=None):
    from services.matching.preparation_priority import public_priority
    priority = public_priority(row, now() if row["state"] == "QUEUED" else row["started_at"] or now())
    metadata = _sanitize_recovery_metadata(operation_public_record(row)["recovery_metadata"] or {})
    current_step = _public_step_code(row["current_step"])
    result = {
        "operation_id": row["id"],
        "operation_type": row["kind"],
        "entity_id": row["entity_id"],
        "state": row["state"],
        "current_step": current_step,
        "progress": row["progress"],
        "started_at": row["started_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
        "next_attempt_at": row["next_attempt_at"],
        "retry_count": row["retry_count"],
        "recovery_summary": _recovery_summary(metadata),
        "error_category": operation_public_record(row)["error_category"],
        **({"preparation_priority": priority} if priority is not None else {}),
    }
    if (row.get("kind") == "PREPARE" and isinstance(job_id, str)
            and 0 < len(job_id) <= 128 and job_id.isprintable()):
        result["job_id"] = job_id
    return result


def operation_progress_read_model(row, *, job_id=None):
    """Project a persisted operation row to safe progress fields."""
    return _read_model(row, job_id=job_id)


def get_operation_progress(store, operation_id):
    """Read one operation's safe status fields without params, errors, or metadata."""
    if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128:
        raise ValueError("OPERATION_ID_INVALID")
    with store.engine.connect() as connection:
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one_or_none()
    if row is None:
        raise ValueError("OPERATION_NOT_FOUND")
    return operation_progress_read_model(row)


def operation_progress_read_model(row, *, job_id=None):
    """Project a persisted operation row to safe progress fields."""
    return _read_model(row, job_id=job_id)


def record_operation_progress(store, operation_id, *, current_step, progress, state=None,
                              error=None, retry_count=None, recovery_metadata=None):
    """Persist monotonic progress and validated lifecycle metadata atomically."""
    if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128:
        raise ValueError("OPERATION_ID_INVALID")
    if current_step is not None and (not isinstance(current_step, str)
                                     or not _STEP_CODE.fullmatch(current_step)):
        raise ValueError("CURRENT_STEP_INVALID")
    if type(progress) is not int or not 0 <= progress <= 100:
        raise ValueError("PROGRESS_INVALID")
    if state is not None and (
        not isinstance(state, str) or state not in _TERMINAL_STATES | {"QUEUED", "RUNNING"}
    ):
        raise ValueError("OPERATION_STATE_INVALID")
    if error is not None:
        _validate_code(error, "OPERATION_ERROR")
    if retry_count is not None and (type(retry_count) is not int or retry_count < 0):
        raise ValueError("RETRY_COUNT_INVALID")
    clean_metadata = None if recovery_metadata is None else _sanitize_recovery_metadata(recovery_metadata)

    timestamp = now()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id).with_for_update()).mappings().one_or_none()
        if row is None:
            raise ValueError("OPERATION_NOT_FOUND")
        row = dict(row)
        if row["state"] in _TERMINAL_STATES:
            raise ValueError("OPERATION_TERMINAL")
        next_state = row["state"] if state is None else state
        if row["kind"] == "MANUAL_AUTH" and next_state in _TERMINAL_STATES:
            raise ValueError("MANUAL_AUTH_REQUIRES_OWNER_RELEASE")
        if next_state not in _TRANSITIONS.get(row["state"], set()):
            raise ValueError("OPERATION_TRANSITION_INVALID")
        if progress < row["progress"]:
            raise ValueError("PROGRESS_REGRESSION")
        next_retry_count = row["retry_count"] if retry_count is None else retry_count
        if next_retry_count < row["retry_count"]:
            raise ValueError("RETRY_COUNT_REGRESSION")
        if next_state == "COMPLETED" and progress != 100:
            raise ValueError("COMPLETED_PROGRESS_INVALID")

        next_step = row["current_step"] if current_step is None else current_step
        values = {
            "current_step": next_step,
            "progress": progress,
            "state": next_state,
            "updated_at": timestamp,
            "retry_count": next_retry_count,
        }
        if error is not None:
            values["error"] = error
        elif next_state == "COMPLETED":
            values["error"] = None
        if clean_metadata is not None:
            metadata = dict(clean_metadata)
            existing = row["recovery_metadata"]
            if isinstance(existing, dict) and "manual_auth_owner" in existing:
                metadata["manual_auth_owner"] = existing["manual_auth_owner"]
            values["recovery_metadata"] = metadata
        if next_state == "RUNNING" and row["started_at"] is None:
            values["started_at"] = timestamp
        if next_state in _TERMINAL_STATES:
            values["completed_at"] = timestamp
        connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.state == row["state"],
        ).values(**values))
        updated = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
        store._audit(connection, operation_id, "OPERATION_PROGRESS_UPDATED", {
            "state": next_state,
            "current_step": _public_step_code(next_step),
            "progress": progress,
            "retry_count": next_retry_count,
            # Preserve the existing safe public summary when this update omits
            # recovery metadata; validate legacy persisted data before exposing it.
            "recovery_summary": _recovery_summary(_public_recovery_metadata(
                clean_metadata if clean_metadata is not None else row["recovery_metadata"])),
        })
    return _read_model(updated)


def record_running_operation_progress(store, operation_id, *, attempt_count, current_step, progress):
    """Persist a worker step only while its exact running lease still owns the row.

    Unlike the compatibility helper above, this worker boundary cannot change
    lifecycle state or lease. The attempt, cancellation, state, lease deadline,
    and monotonic progress are all part of the conditional write itself.
    """
    if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128:
        raise ValueError("OPERATION_ID_INVALID")
    if type(attempt_count) is not int or attempt_count < 1:
        raise ValueError("ATTEMPT_COUNT_INVALID")
    if current_step is not None and (not isinstance(current_step, str)
                                     or not _STEP_CODE.fullmatch(current_step)):
        raise ValueError("CURRENT_STEP_INVALID")
    if type(progress) is not int or not 0 <= progress <= 100:
        raise ValueError("PROGRESS_INVALID")

    def persist_progress():
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            elif connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT set_config('lock_timeout', "
                    "CAST(LEAST(NULLIF(setting, '0')::integer, :budget) AS text), true) "
                    "FROM pg_settings WHERE name = 'lock_timeout'"
                ), {"budget": 100})
            locked_row = connection.execute(select(
                m.operations.c.id, m.operations.c.kind,
                m.operations.c.entity_id, m.operations.c.params,
            ).where(m.operations.c.id == operation_id).with_for_update()).mappings().one_or_none()
            if locked_row is None:
                return False
            if locked_row["kind"] == "APPLICATION_FORM_REVIEW":
                from workers.application_form_review import form_review_saved
                if form_review_saved(connection, dict(locked_row)):
                    return False
            # Sample only after any database serialization or row-lock wait, so a
            # lease that expired while this transaction waited cannot authorize a
            # progress write.
            timestamp = now()
            changed = connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
                m.operations.c.attempt_count == attempt_count,
                m.operations.c.state == "RUNNING",
                m.operations.c.cancel_requested.is_(False),
                m.operations.c.lease_expires_at.is_not(None),
                m.operations.c.lease_expires_at > timestamp,
                m.operations.c.progress <= progress,
            ).values(current_step=current_step, progress=progress, updated_at=timestamp))
            if changed.rowcount != 1:
                return False
            updated = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            store._audit(connection, operation_id, "OPERATION_PROGRESS_UPDATED", {
                "state": "RUNNING",
                "current_step": _public_step_code(current_step),
                "progress": progress,
                "retry_count": updated["retry_count"],
            })
        return True

    bounded = getattr(store, "run_bounded", None)
    if callable(bounded):
        return bounded(persist_progress, timeout=10.0)
    return persist_progress()


__all__ = ["get_operation_progress", "operation_progress_read_model", "record_operation_progress",
           "record_running_operation_progress"]
