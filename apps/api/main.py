"""Local-first product API; mock submission is explicit and external is off."""
import asyncio
import hashlib
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import Literal, Annotated
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from redis import Redis
from rq import Worker
from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.exc import NoResultFound, SQLAlchemyError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.datastructures import MutableHeaders

from packages.persistence import models as m
from packages.persistence.store import ProfileVersionConflict, Store, identity, now
from packages.domain.operation_mode import parse_operation_mode, operation_mode_from_env
from packages.domain.profile import LEGAL_DECLARATION_FIELDS, ContactDetails, JobPreferences
from apps.api.owner_screen import require_owner_screen_action
from apps.api.automation_global_switches import (
    create_automation_global_switches_router,
    require_company_discovery_profile,
    require_profile_automation_switch,
)
from apps.api.source_submission_policy import create_source_submission_policy_router
from services.career_profile.durable_extraction import (
    DurableExtractionError, OPERATION_KIND as DURABLE_RESUME_EXTRACT_KIND,
    read_extraction as read_durable_extraction, queue_extraction as queue_durable_extraction,
)
from services.discovery.pipeline import MockClient
from services.discovery.sources.collect import configure_source
from services.discovery.sources.registry import (
    configured_extension_registry_module,
    configured_source_registry,
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    SourceAdapterRegistry,
)
from services.discovery.search_profiles import (
    FixtureSearchUnavailable, get_fixture_search_profile, get_search_profile, list_search_profiles, save_search_profile,
)
from services.discovery.jobs_query_policy import JobsMembershipContext, JobsMembershipQuery, resolve_jobs_membership
from services.discovery.skill_taxonomy import SKILL_TAXONOMY
from services.documents.answers import (
    DEFAULT_ANSWER_CONFIDENCE_POLICY, get_answer_confidence_policy,
    save_answer_confidence_policy, validate_answer_export_application_id,
)
from services.dedupe.reviews import list_duplicate_reviews, record_review_decision
from services.dedupe.routes import (application_channel_policy,
                                    application_destination_explanation,
                                    application_route_explanation,
                                    load_job_routes, list_route_choices,
                                    plan_application_routes,
                                    plan_preparation_application,
                                    project_route_canonical_ats_identity,
                                    project_route_plan_canonical_ats_identity,
                                    qualify_route_authority, route_authority, save_verified_redirect_destination,
                                    source_provenance_inventory, route_channel_proof)
from services.dedupe.route_redirects import resolve_aggregator_redirect
from services.company_discovery.triggers import queue_company_discovery
from services.applications.knowledge import (application_adapter_knowledge,
                                            application_adapter_knowledge_many)
from services.applications.provider_registry import (
    ApplicationAdapterRegistry,
    configured_application_registry,
    DEFAULT_APPLICATION_ADAPTER_REGISTRY,
)
from services.ai.providers import AIProviderError, create_provider
from services.ai.tasks import AI_TASKS, AITaskConfiguration, AITaskRouter, fallback_capabilities
from services.ai.cost_controls import AICostPolicy, CandidateScore
from apps.api.credential_errors import credential_error_boundary
from services.credentials.vault import CredentialCipher
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.sources import (list_company_job_sources, list_company_job_sources_page,
    set_company_source_watch, list_company_source_view_page, set_company_source_pin,
    set_company_source_enabled, list_company_catalog)
from services.documents.uploads import MAX_UPLOAD_BYTES, UploadIntegrityError, list_resumes, save_resume, read_resume
from services.documents.alignment_preview import build_alignment_preview
from services.documents.tailor import target_fingerprint
from services.audit_history import list_audit_history
from services.operations.profile_scope import operation_profile_scope
from workers.dispatch import enqueue_operation
from workers.operations import (
    NON_RETRYABLE_KINDS, QUEUES, OperationActionError, request_cancel, retry_dead_letter, discard_dead_letter,
)


class _SuppressHttpAccessLog(logging.Filter):
    """Drop HTTP access log records so request lines never reach normal logs."""

    def filter(self, record):
        return False


def install_http_access_log_guard():
    """Idempotently suppress HTTP access logs for every launcher path."""
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(existing, _SuppressHttpAccessLog)
               for existing in access_logger.filters):
        access_logger.addFilter(_SuppressHttpAccessLog())


class FactInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=10000)
    source: str = Field(min_length=1, max_length=1000)
    verified: bool
    user_approved: bool
    confidence: float = Field(ge=0, le=100)


class CareerFactInput(FactInput):
    kind: Literal["skill", "experience", "responsibility", "education", "certification", "project", "accomplishment", "summary", "technology_experience"] = "skill"


def _uploaded_comparison_entity_id(profile_id, application_id, base_revision_id, tailored_document_id):
    scope = "\0".join((profile_id, application_id, base_revision_id, tailored_document_id))
    return "uploaded-comparison:" + hashlib.sha256(scope.encode("utf-8")).hexdigest()


def _daily_confirmed_real_submission_count(connection, profile_id, *, evaluated_at=None):
    """Return a bounded UTC rolling-24h count, or None when receipt evidence is inconclusive.

    Only aggregate metadata is selected: receipt text is not returned by this
    query or included in its response fields. A two-day lexical margin admits
    valid offset-bearing ISO timestamps before exact aware-time parsing.
    """
    dialect = connection.dialect.name
    confirmation = m.applications.c.confirmation
    if dialect == "sqlite":
        receipt_kind = func.json_type(confirmation, "$.receipt") == "text"
        receipt_value = func.json_extract(confirmation, "$.receipt")
    elif dialect == "postgresql":
        receipt_json = confirmation["receipt"]
        receipt_kind = func.json_typeof(receipt_json) == "string"
        receipt_value = receipt_json.as_string()
    else:
        return None

    submitted_at_column = m.applications.c.submitted_at
    if dialect == "sqlite":
        chronology_degraded = and_(submitted_at_column.is_not(None),
                                   or_(func.typeof(submitted_at_column) != "text",
                                       func.datetime(submitted_at_column).is_(None)))
    else:
        iso_timestamp = submitted_at_column.op("~")(
            r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?(Z|[+-](0[0-9]|1[0-9]|2[0-3]):[0-5][0-9])$")
        chronology_degraded = and_(submitted_at_column.is_not(None),
                                   ~iso_timestamp)

    # Match str.strip() in Store.transition, including tabs, line breaks, and
    # Unicode whitespace, without selecting the receipt text into Python.
    receipt_whitespace = (
        "\t\n\v\f\r \x1c\x1d\x1e\x1f\u0085\u00a0\u1680"
        "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
        "\u2028\u2029\u202f\u205f\u3000"
    )
    trimmed_receipt = (func.trim(receipt_value, receipt_whitespace) if dialect == "sqlite"
                       else func.btrim(receipt_value, receipt_whitespace))
    has_receipt = case((and_(receipt_kind, func.length(trimmed_receipt) > 0), True),
                       else_=False).label("has_receipt")
    evaluated_at = evaluated_at or datetime.now(timezone.utc)
    if evaluated_at.tzinfo is None or evaluated_at.utcoffset() is None:
        return None
    if profile_id and connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).first() is None:
        return None
    lower_bound = evaluated_at - timedelta(days=1)
    broad_lower_bound = (lower_bound - timedelta(days=2)).isoformat()
    statement = select(
        m.applications.c.state,
        submitted_at_column,
        has_receipt,
    ).where(
        m.applications.c.target == "REAL",
        m.applications.c.state.in_(
            ("CONFIRMED", "SUBMITTING", "SUBMISSION_UNCONFIRMED")),
        or_(submitted_at_column.is_(None),
            submitted_at_column >= broad_lower_bound,
            chronology_degraded),
    )
    if profile_id:
        statement = statement.where(m.applications.c.profile_id == profile_id)
    # This bounds returned rows and Python work; without a submitted_at index,
    # it does not bound the database's scan work for chronology-degraded rows.
    rows = connection.execute(statement.limit(1001)).mappings().all()
    if len(rows) > 1000:
        return None

    count = 0
    for row in rows:
        value = row["submitted_at"]
        if not isinstance(value, str) or not value or len(value) > 64:
            return None
        try:
            submitted_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, OverflowError):
            return None
        if submitted_at.tzinfo is None or submitted_at.utcoffset() is None:
            return None
        if submitted_at > evaluated_at:
            return None
        if submitted_at < lower_bound:
            continue
        if row["state"] != "CONFIRMED" or row["has_receipt"] is not True:
            return None
        count += 1
    return count


BROWSER_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'"
    ),
}
PUBLIC_HOST_SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}

CREDENTIAL_PROBE_MAX_IN_FLIGHT = 4


def _referrer_origin(value: str) -> tuple[str, str, int] | None:
    """Read only a well-formed HTTP(S) origin; never trust a URL prefix match."""
    if not value or any(ord(char) <= 32 or ord(char) >= 127 for char in value):
        return None
    if "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment or parsed.netloc.endswith(":")):
            return None
        port = parsed.port
        if port is not None and not 1 <= port <= 65535:
            return None
        return parsed.scheme, parsed.hostname, port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


class LocalOriginMiddleware:
    """Apply local-origin guards without wrapping the request receive channel."""

    def __init__(self, app, public_host=""):
        self.app = app
        self.public_host = public_host

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        public_request = bool(self.public_host and request.url.hostname == self.public_host)
        if public_request:
            # Cloudflare terminates TLS at the edge and forwards plain HTTP to
            # the API. Treat the configured public host as its HTTPS origin so
            # generated absolute URLs and redirects never downgrade to http://.
            scope["scheme"] = "https"

        async def send_with_security_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(BROWSER_SECURITY_HEADERS)
                if public_request:
                    headers.update(PUBLIC_HOST_SECURITY_HEADERS)
            await send(message)

        # Different HTTP components can select different duplicate values. Never
        # authorize a request using only the first security-relevant header.
        if any(len(request.headers.getlist(name)) > 1 for name in
               ("host", "origin", "referer", "sec-fetch-site")):
            response = JSONResponse({"detail": "Ambiguous request security headers"}, status_code=400)
            await response(scope, receive, send_with_security_headers)
            return

        origin = request.headers.get("origin")
        referer = request.headers.get("referer")
        unsafe_method = request.method not in ("GET", "HEAD", "OPTIONS")
        expected_origin = str(request.base_url).rstrip("/")
        if public_request:
            # The authenticated Cloudflare HTTPS origin terminates TLS at the edge.
            expected_origin = f"https://{self.public_host}"
        foreign_origin = origin is not None and origin != expected_origin
        trusted_referrer = False
        if origin is None and referer is not None:
            referrer_origin = _referrer_origin(referer)
            trusted_referrer = (referrer_origin is not None
                                and referrer_origin == _referrer_origin(expected_origin))
            foreign_origin = not trusted_referrer
        fetch_site = request.headers.get("sec-fetch-site")
        # Another port on localhost is same-site, but does not own this API.
        # Headerless native clients retain the local API contract. Public-host
        # mutations additionally require affirmative same-origin context below.
        # Direct address-bar navigation is identified as "none".
        foreign_browser = fetch_site is not None and fetch_site not in {"same-origin", "none"}
        if unsafe_method and (foreign_origin or foreign_browser):
            response = JSONResponse({"detail": "Cross-origin mutation blocked"}, status_code=403)
            await response(scope, receive, send_with_security_headers)
            return
        trusted_source = origin == expected_origin or trusted_referrer or fetch_site == "same-origin"
        if public_request and unsafe_method and not trusted_source:
            response = JSONResponse({"detail": "Same-origin browser context required"}, status_code=403)
            await response(scope, receive, send_with_security_headers)
            return
        # API namespaces grow as new workflows are added. Protect them by
        # default; only the public shell/assets and health probes are exempt.
        public_read = (request.url.path in ("/", "/health", "/ready", "/readiness",
                                           "/favicon.ico", "/favicon.svg", "/__deployment")
                       or request.url.path.startswith("/assets/"))
        if public_request and not unsafe_method and not public_read and not trusted_source:
            response = JSONResponse({"detail": "Same-origin browser context required"}, status_code=403)
            await response(scope, receive, send_with_security_headers)
            return
        if (foreign_origin or foreign_browser) and not public_read:
            response = JSONResponse({"detail": "Cross-site personal data access blocked"}, status_code=403)
            await response(scope, receive, send_with_security_headers)
            return

        await self.app(scope, receive, send_with_security_headers)


class AnswerInput(FactInput):
    question: str | None = Field(default=None, min_length=1, max_length=2000)


class ProfileInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    facts: list[CareerFactInput] = Field(default_factory=list, max_length=200)
    answers: list[AnswerInput] = Field(default_factory=list, max_length=200)
    expected_version: str | None = Field(default=None, min_length=64, max_length=64)
    contact: ContactDetails = Field(default_factory=ContactDetails)
    preferences: JobPreferences = Field(default_factory=JobPreferences)


def public_profile(profile: dict) -> dict:
    """Return the owner-visible profile with only provenanced ordinary marks active."""
    from services.answers.question_sensitivity import (
        provenanced_reviewed_ordinary_questions,
        unprovenanced_reviewed_ordinary_questions,
    )

    data = dict(profile)
    preferences = data.get("preferences")
    if isinstance(preferences, dict):
        prefs = dict(preferences)
        effective = provenanced_reviewed_ordinary_questions(profile)
        ignored = unprovenanced_reviewed_ordinary_questions(profile)
        prefs.pop("reviewed_ordinary_question_proofs", None)
        if effective:
            prefs["reviewed_ordinary_questions"] = effective
        else:
            prefs.pop("reviewed_ordinary_questions", None)
        data["preferences"] = prefs
        if ignored:
            data["ordinary_question_reviews"] = {
                "ignored_reviewed_ordinary_questions": ignored,
            }
    return data


class AITaskSettingsInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    # Validate nested keys/values through AITaskConfiguration so FastAPI's
    # default validation response cannot echo a rejected credential value.
    tasks: dict[str, dict[str, object]] = Field(max_length=16)


class AICostPolicyInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    minimum_score: int = Field(ge=0, le=100)
    max_input_candidates: int = Field(ge=1, le=100_000)
    max_ai_candidates: int = Field(ge=0, le=75)
    max_document_candidates: int = Field(ge=0, le=20)

    @model_validator(mode="after")
    def document_work_must_fit_ai_cap(self):
        if self.max_document_candidates > self.max_ai_candidates:
            raise ValueError("AI_FUNNEL_POLICY_INVALID")
        return self


class AnswerConfidencePolicyInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    minimum_saved_answer_confidence: int = Field(ge=80, le=100)
    minimum_question_match_confidence: float = Field(ge=0.75, le=1)


class ApplicationAnswerReviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    question_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]{1,80}$")
    question: str = Field(min_length=1, max_length=2000)
    answer_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]{1,80}$")
    form_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProviderCredentialInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    secret: SecretStr = Field(min_length=1, max_length=16_384)


class AIEvaluationRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(min_length=1, max_length=128)
    search_profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    preview_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class PipelineEvaluationRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class PipelineMockRunRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    submit: bool = False
    confirm_mock_submission: bool = False
    expected_input_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class PipelineTrackingRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    status: str | None = Field(default=None, min_length=1, max_length=64)
    user_reported: bool = False


class DiscoveryBaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(min_length=1, max_length=128)
    request_id: str | None = Field(default=None, min_length=1, max_length=64)
    search_profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    query: str | None = Field(default=None, max_length=2000)
    filters: dict[str, object] | None = Field(default=None, max_length=50)


class CollectionContractInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_count: int | None = Field(default=None, strict=True, ge=0, le=100_000)
    tail_key: str | None = Field(default=None, strict=True, min_length=1, max_length=128)
    expected_tail: str | int | None = None
    required_item_fields: list[Annotated[
        str, Field(strict=True, min_length=1, max_length=128)
    ]] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def expected_tail_requires_tail_key(self):
        if self.expected_tail is not None and self.tail_key is None:
            raise ValueError("An expected tail requires a tail key")
        return self


class DiscoveryInput(DiscoveryBaseInput):
    source_id: str | None = Field(default=None, strict=True, min_length=1, max_length=128)
    max_pages: int | None = Field(default=None, strict=True, ge=1, le=100)
    collection_contract: CollectionContractInput | None = None

    @model_validator(mode="after")
    def collection_controls_are_atomic(self):
        if (self.max_pages is None) != (self.collection_contract is None):
            raise ValueError("Collection budget and contract must be supplied together")
        return self


class ResumeFactRewriteInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    fact_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=10000)
    reviewed: bool


class ResumeExtractionQueueInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(min_length=16, max_length=128)


class ApplicationInput(DiscoveryBaseInput):
    job_id: str = Field(min_length=64, max_length=64)
    campaign_id: str | None = Field(default=None, min_length=1, max_length=128)
    campaign_configuration_version: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$",
    )
    route_mode: Literal["DEFAULT", "THIS_ROUTE", "EMPLOYER_SITE", "ALL_DISTINCT"] = "DEFAULT"
    route_id: str | None = Field(default=None, min_length=1, max_length=128)
    tailor_resume: bool = Field(default=True, strict=True)
    include_resume_contact: bool = Field(default=False, strict=True)
    cover_letter_length: Literal["VERY_SHORT", "CONCISE", "NORMAL", "DETAILED"] = "NORMAL"
    cover_letter_style: Literal["professional", "warm", "technical", "direct", "conversational", "formal"] = "professional"
    source_language: str = Field(
        default="en", strict=True, min_length=2, max_length=35,
        pattern=r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$",
    )
    document_language: str | None = Field(
        default=None, strict=True, min_length=2, max_length=35,
        pattern=r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$",
    )
    tailor_fact_ids: list[Annotated[str,Field(strict=True,min_length=1,max_length=128)]] | None = Field(default=None,min_length=1,max_length=1000)
    tailor_fact_rewrites: list[ResumeFactRewriteInput] | None = Field(default=None,min_length=1,max_length=100)
    expected_profile_version: str | None = Field(default=None,min_length=64,max_length=64)
    expected_job_fingerprint: str | None = Field(default=None,min_length=64,max_length=64,pattern=r'^[0-9a-f]{64}$')
    ai_evaluation_run_id: str | None = Field(default=None, min_length=1, max_length=128)
    role_lens_id: str | None = Field(default=None, strict=True, min_length=1, max_length=32,
                                     pattern=r'^[a-z][a-z0-9_]{0,31}$')
    expected_role_lens_version: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    cover_letter_story_ids: list[Annotated[str,Field(strict=True,min_length=1,max_length=128)]] | None = Field(default=None,min_length=1,max_length=50)
    resume_story_ids: list[Annotated[str,Field(strict=True,min_length=1,max_length=128)]] | None = Field(default=None,min_length=1,max_length=50)

    @model_validator(mode='after')
    def selected_facts_require_tailoring_and_snapshot(self):
        if self.campaign_configuration_version is not None and self.campaign_id is None:
            raise ValueError('A campaign policy version requires a campaign')
        if self.tailor_fact_ids is not None and (not self.tailor_resume or not self.expected_profile_version):
            raise ValueError('Explicit resume facts require tailoring and the observed profile version')
        if self.tailor_fact_rewrites is not None and (
                not self.tailor_resume or self.tailor_fact_ids is None or not self.expected_profile_version):
            raise ValueError('Reviewed resume rewrites require selected facts, tailoring and the observed profile version')
        if self.expected_job_fingerprint is not None and (
                not (self.tailor_resume or self.cover_letter_story_ids or self.resume_story_ids)
                or not self.expected_profile_version):
            raise ValueError('A document preparation snapshot requires tailoring or selected stories and the observed profile version')
        if (self.role_lens_id is None) != (self.expected_role_lens_version is None):
            raise ValueError('A role lens requires its observed version')
        if self.cover_letter_story_ids is not None and (
                len(set(self.cover_letter_story_ids)) != len(self.cover_letter_story_ids)
                or not self.expected_profile_version or not self.expected_job_fingerprint):
            raise ValueError('Selected cover-letter stories require unique IDs and observed profile and job versions')
        if self.resume_story_ids is not None and (
                len(set(self.resume_story_ids)) != len(self.resume_story_ids)
                or not self.expected_profile_version or not self.expected_job_fingerprint):
            raise ValueError('Selected resume stories require unique IDs and observed profile and job versions')
        return self


class ApplicationReprepareInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_document_version: int = Field(ge=1, le=2147483647)
    expected_application_profile_version: str = Field(min_length=64, max_length=64, pattern=r'^[0-9a-f]{64}$')
    expected_profile_version: str = Field(min_length=64, max_length=64, pattern=r'^[0-9a-f]{64}$')
    expected_state: Literal["PREPARED", "DRY_RUN_COMPLETE", "REVIEW_REQUIRED"]
    reviewed_cover_letter_document_id: str | None = Field(
        default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
    )
    reviewed_cover_letter_sha256: str | None = Field(
        default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
    )

    @model_validator(mode="after")
    def complete_reviewed_cover_letter_selection(self):
        if ((self.reviewed_cover_letter_document_id is None)
                != (self.reviewed_cover_letter_sha256 is None)):
            raise ValueError("Reviewed cover-letter ID and hash must be selected together")
        return self


class PreferredApplicationRouteInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    route_id: str = Field(min_length=1, max_length=128)
    preferred: bool
    request_id: str = Field(min_length=1, max_length=128)


class ExternalApplicationInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    profile_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=64)
    company: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=500)
    source: Literal["MANUAL", "REFERRAL", "BROWSER", "OTHER"]
    applied_at: str = Field(min_length=20, max_length=40)
    application_url: str | None = Field(default=None, max_length=2000)
    source_url: str | None = Field(default=None, max_length=2000)
    discovery_origin: str | None = Field(default=None, max_length=253)
    observed_hops: list[str] = Field(default_factory=list, max_length=20)
    job_description: str | None = Field(default=None, max_length=50000)

    @model_validator(mode="after")
    def complete_user_report(self):
        if (not self.profile_id.strip() or not self.request_id.strip()
                or self.request_id != self.request_id.strip()
                or not self.company.strip() or not self.title.strip()):
            raise ValueError("Profile, request identifier, company, and title are required")
        try:
            parsed = datetime.fromisoformat(self.applied_at.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Application timestamp must be ISO 8601") from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("Application timestamp must include a timezone")
        if self.job_description is not None and not self.job_description.strip():
            raise ValueError("Job description must contain text when provided")
        return self


class SourceCandidateReviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    state: Literal["NEEDS_REVIEW", "INTEGRATION_QUEUED", "BLOCKED", "REJECTED"]
    site_type: Literal["JOB_BOARD", "EMPLOYER", "ATS", "UNKNOWN"]
    reason: str = Field(min_length=1, max_length=1000)
    api_feed_evidence_status: Literal["PUBLIC_DOCUMENTED", "UNKNOWN", "BLOCKED"]
    api_feed_evidence_reference: str | None = Field(default=None, max_length=2000)
    api_feed_evidence_note: str = Field(min_length=1, max_length=1000)
    access_terms_note: str = Field(min_length=1, max_length=1000)
    capabilities_limits_note: str = Field(min_length=1, max_length=1000)
    expected_value_maintenance_note: str = Field(min_length=1, max_length=1000)
    integration_issue: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    request_id: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def bounded_review(self):
        notes = (self.reason, self.api_feed_evidence_note, self.access_terms_note,
                 self.capabilities_limits_note, self.expected_value_maintenance_note)
        if (any(not note.strip() for note in notes)
                or self.request_id != self.request_id.strip()):
            raise ValueError("Every source evaluation note and unpadded request identifier are required")
        if self.api_feed_evidence_status == "PUBLIC_DOCUMENTED" and not self.api_feed_evidence_reference:
            raise ValueError("Public documented API/feed evidence requires a reference URL")
        if self.integration_issue is not None and self.state != "INTEGRATION_QUEUED":
            raise ValueError("An existing provider issue may only be linked while queueing integration")
        return self


class SourceCandidateCaptureInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=64)
    discovery_origin: str | None = Field(default=None, max_length=253)
    source_url: str | None = Field(default=None, max_length=2000)
    application_url: str | None = Field(default=None, max_length=2000)
    observed_hops: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def bounded_source_report(self):
        if (not self.profile_id.strip() or not self.request_id.strip()
                or self.request_id != self.request_id.strip()
                or not (self.source_url or self.application_url)):
            raise ValueError("Profile, request identifier, and at least one source URL are required")
        return self


class ApplicationAnswerItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    text: str = Field(min_length=1, max_length=10000)
    answer_id: str | None = Field(default=None, min_length=1, max_length=128)
    reviewed: bool

    @model_validator(mode='after')
    def explicit_review_and_text(self):
        if not self.reviewed or not self.question.strip() or not self.text.strip():
            raise ValueError('Every answer must contain user text and deliberate review')
        return self


class ApplicationAnswerStoryFactProvenanceInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    fact_id: str = Field(min_length=1, max_length=128)
    fingerprint: str = Field(min_length=64, max_length=64)


class ApplicationAnswerStoryCitationInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    item_index: int = Field(ge=0, le=99)
    story_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, le=2147483647)
    fact_provenance: list[ApplicationAnswerStoryFactProvenanceInput] = Field(
        min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_fact_references(self):
        if (not self.story_id.strip()
                or len({fact.fact_id for fact in self.fact_provenance}) != len(self.fact_provenance)
                or any(not fact.fact_id.strip() for fact in self.fact_provenance)):
            raise ValueError("APPLICATION_ANSWER_STORY_CITATION_INVALID")
        return self


class ApplicationAnswerExportInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_id: str = Field(min_length=1, max_length=128)
    items: list[ApplicationAnswerItem] = Field(min_length=1, max_length=100)
    citations: list[ApplicationAnswerStoryCitationInput] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def unique_story_citations(self):
        identities = [(row.item_index, row.story_id, row.revision) for row in self.citations]
        if len(set(identities)) != len(identities):
            raise ValueError("APPLICATION_ANSWER_STORY_CITATION_INVALID")
        return self


class SensitiveAnswerSuggestionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    question: str = Field(min_length=1, max_length=4000)


class AIDocumentReviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    job_ids: list[Annotated[str, Field(strict=True, min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=20)

    @model_validator(mode="after")
    def unique_review_candidates(self):
        if len(set(self.job_ids)) != len(self.job_ids):
            raise ValueError("AI_DOCUMENT_REVIEW_INPUT_INVALID")
        return self


class ManualJobCaptureInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="allow", allow_inf_nan=False)
    request_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=500)
    company: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=50000)
    location: str = Field(default="Unknown", min_length=1, max_length=1000)
    remote_type: Literal["UNKNOWN", "REMOTE_WORLDWIDE", "REMOTE_US", "REMOTE_COUNTRY",
                         "REMOTE_SPECIFIC_STATES", "HYBRID", "ONSITE"] = "UNKNOWN"
    reference_url: str | None = Field(default=None, max_length=2000)
    application_url: str | None = Field(default=None, max_length=2000)
    profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    discovery_origin: str | None = Field(default=None, max_length=253)
    observed_hops: list[str] | None = Field(default=None, max_length=20)
    source_details: dict[str, object] = Field(default_factory=dict)

    @model_validator(mode="after")
    def bounded_manual_capture(self):
        if not self.request_id.strip() or not self.title.strip() or not self.company.strip() or not self.description.strip():
            raise ValueError("Job title, company, description, and request identifier are required")
        if self.request_id != self.request_id.strip():
            raise ValueError("Request identifier cannot have surrounding whitespace")
        if not self.reference_url and not self.application_url:
            raise ValueError("Enter a job reference URL or an application URL")
        if len(self.__pydantic_extra__ or {}) > 20:
            raise ValueError("Manual job capture accepts at most 20 additional source fields")
        size = len(json.dumps(self.model_dump(mode="json"), ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8"))
        if size > 100_000:
            raise ValueError("Manual job source data exceeds the 100 KiB limit")
        return self


class JobDispositionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    disposition: Literal["ACTIVE", "SAVED", "HIDDEN", "NOT_INTERESTED"]
    request_id: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def bounded_request_id(self):
        if self.request_id != self.request_id.strip():
            raise ValueError("Tracking request identifier cannot have surrounding whitespace")
        return self


class JobNoteInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    request_id: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def bounded_request_id(self):
        if self.request_id != self.request_id.strip():
            raise ValueError("Tracking request identifier cannot have surrounding whitespace")
        return self


class CompanyNoteInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    request_id: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def bounded_note_and_request_id(self):
        if not self.text.strip():
            raise ValueError("Company note must contain 1 to 4000 characters")
        if self.request_id != self.request_id.strip():
            raise ValueError("Tracking request identifier cannot have surrounding whitespace")
        return self


class CompanyContextInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    source_url: str = Field(min_length=1, max_length=2000)
    request_id: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def bounded_company_context(self):
        if not self.text.strip() or self.text != self.text.strip():
            raise ValueError("Company context must contain 1 to 4000 trimmed characters")
        if self.request_id != self.request_id.strip():
            raise ValueError("Company context request identifier cannot have surrounding whitespace")
        return self


class CompanySourcePriorityRecomputeInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_id: str = Field(min_length=1, max_length=128)


class CompanyContextReviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    approved: bool
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ApplicationPipelineStatusInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    status: Literal["SAVED", "READY", "APPLIED", "RECRUITER_CONTACT", "INTERVIEW",
                    "TECHNICAL_INTERVIEW", "FINAL_INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN"] | None
    request_id: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def bounded_request_id(self):
        if self.request_id != self.request_id.strip():
            raise ValueError("Tracking request identifier cannot have surrounding whitespace")
        return self


class ApplicationNoteInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    request_id: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def bounded_request_id(self):
        if self.request_id != self.request_id.strip():
            raise ValueError("Tracking request identifier cannot have surrounding whitespace")
        return self


class MockRunInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    submit: bool = False
    request_id: str | None = Field(default=None, min_length=1, max_length=128,
                                   pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


class DedupeDecisionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    action: Literal["MERGE", "KEEP_SEPARATE", "NEVER_MERGE"]


class CompanyDiscoveryInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    company_name: str = Field(min_length=1, max_length=200)
    company_website: str | None = Field(default=None, max_length=2000)
    application_url: str | None = Field(default=None, max_length=2000)
    ats_tenant: str | None = Field(default=None, max_length=128)
    reason: Literal["PREVIOUSLY_UNSEEN_COMPANY", "HIGH_MATCH_JOB", "USER_SAVED_COMPANY",
                    "USER_PREFERRED_COMPANY", "USER_ADDED_COMPANY", "NEW_ATS_TENANT",
                    "REPEATED_AGGREGATOR_APPEARANCE", "KNOWN_SOURCE_BROKEN"]
    profile_id: str = Field(min_length=1, max_length=128)

    request_id: str | None = Field(default=None, min_length=1, max_length=128)


class VerifiedDestinationSaveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(min_length=1, max_length=128)
    expected_profile_version: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")


class CompanySourcePinInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    pinned: bool


class DiscoveryRequestRevisionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: int = Field(ge=1)


class DiscoveryRequestReviewInput(DiscoveryRequestRevisionInput):
    website: str = Field(min_length=1, max_length=2000)
    confirm_company_identity: bool = False
    confirmed_company_name: str | None = Field(default=None, min_length=1, max_length=200)


class CompanyMonitoringInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    revision: int = Field(ge=0)
    poll_interval: int = Field(ge=300, le=604800)
    request_timeout: int = Field(default=10, ge=2, le=10)
    rate_limit: int = Field(default=60, ge=15, le=60)
    concurrency: int = Field(default=1, ge=1, le=8)
    jitter_seconds: int = Field(default=0, ge=0, le=300)


class CompanyRefreshInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_id: str = Field(min_length=1, max_length=128)


class CompanyRediscoveryInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_id: str = Field(min_length=1, max_length=128)
    source_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    monitoring_revision: int = Field(ge=1)
    request_id: str = Field(min_length=1, max_length=128)


class CompanyVerifyInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    profile_id: str = Field(min_length=1, max_length=128)
    source_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    monitoring_revision: int = Field(ge=1)
    request_id: str = Field(min_length=1, max_length=128)


class CompanySourceEnabledInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    enabled: bool


class CompanySourceWatchInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    watched: bool


class SourceInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    provider: str = Field(
        default="greenhouse", min_length=1, max_length=64,
        pattern=r"^[a-z][a-z0-9_]{0,63}$",
    )
    tenant: str = Field(min_length=1, max_length=87)
    enabled: bool = True
    poll_interval: int = Field(default=300, ge=300, le=604800)
    concurrency: int = Field(default=1, ge=1, le=8)
    request_timeout: int = Field(default=10, ge=2, le=60)
    rate_limit: int = Field(default=60, ge=1, le=600)
    jitter_seconds: int = Field(default=30, ge=0, le=300)

    @model_validator(mode="after")
    def global_sources_use_canonical_tenant(self):
        if self.provider == "remote_ok":
            self.provider = "remoteok"
        if self.provider == 'lever':
            from services.discovery.sources.lever import tenant_identity
            self.tenant = tenant_identity(self.tenant)
        elif self.provider in {"remotive", "remoteok", "wwr", "yubhub", "arbeitnow", "usajobs"} and self.tenant != "default":
            raise ValueError("Global sources use the canonical default tenant")
        if self.provider == "yubhub":
            if "rate_limit" not in self.model_fields_set:
                self.rate_limit = 30
            elif self.rate_limit > 30:
                raise ValueError("YubHub permits up to 30 public search requests per minute")
        return self


class SearchProfileInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str = Field(min_length=1, max_length=128)
    profile_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    enabled: bool = True
    job_filters: dict[str, object] | None = None
    scheduler: dict[str, object] | None = None
    campaign_configuration: dict[str, object] | None = None
    include_titles: list[str] = Field(default_factory=list, max_length=100)
    exclude_titles: list[str] = Field(default_factory=list, max_length=100)
    required_keywords: list[str] = Field(default_factory=list, max_length=100)
    optional_keywords: list[str] = Field(default_factory=list, max_length=100)
    excluded_keywords: list[str] = Field(default_factory=list, max_length=100)
    exact_phrases: list[str] = Field(default_factory=list, max_length=100)
    technology_aliases: dict[str, list[str]] = Field(default_factory=dict)
    required_skills: list[str] = Field(default_factory=list, max_length=100)
    optional_skills: list[str] = Field(default_factory=list, max_length=100)
    excluded_skills: list[str] = Field(default_factory=list, max_length=100)
    company_include: list[str] = Field(default_factory=list, max_length=100)
    company_exclude: list[str] = Field(default_factory=list, max_length=100)
    remote: Literal["ANY", "REQUIRED", "EXCLUDED"] = "ANY"
    work_arrangements: list[Literal["REMOTE", "HYBRID", "ONSITE"]] = Field(default_factory=list, max_length=3)
    countries: list[str] = Field(default_factory=list, max_length=50)
    states: list[str] = Field(default_factory=list, max_length=100)
    cities: list[str] = Field(default_factory=list, max_length=100)
    remote_regions: list[str] = Field(default_factory=list, max_length=100)
    remote_residence_state: str | None = Field(default=None, min_length=2, max_length=2)
    radius_miles: float | None = Field(default=None, ge=1, le=10000)
    radius_latitude: float | None = Field(default=None, ge=-90, le=90)
    radius_longitude: float | None = Field(default=None, ge=-180, le=180)
    employment_types: list[Literal["FULL_TIME", "PART_TIME", "CONTRACT", "CONTRACT_TO_HIRE",
                                   "TEMPORARY", "INTERNSHIP", "OTHER", "UNKNOWN"]] = Field(default_factory=list, max_length=20)
    experience_levels: list[Literal["INTERNSHIP", "ENTRY", "JUNIOR", "ASSOCIATE", "MID", "SENIOR",
                                    "LEAD", "MANAGER", "DIRECTOR", "EXECUTIVE", "UNKNOWN"]] = Field(default_factory=list, max_length=20)
    salary_min: float | None = Field(default=None, ge=0, le=100000000)
    salary_max: float | None = Field(default=None, ge=0, le=100000000)
    salary_period: Literal["HOUR", "YEAR"] | None = None
    salary_known_only: bool = False
    salary_unknown_allowed: bool = True
    date_window: Literal["ANY", "LAST_HOUR", "TODAY", "LAST_24_HOURS", "LAST_3_DAYS", "LAST_7_DAYS", "LAST_30_DAYS", "CUSTOM"] = "ANY"
    date_start: str | None = Field(default=None, max_length=64)
    date_end: str | None = Field(default=None, max_length=64)
    clearance_levels: list[Literal["NONE_STATED", "PUBLIC_TRUST", "SECRET", "TOP_SECRET", "TS_SCI", "OTHER"]] = Field(default_factory=list, max_length=10)
    exclude_clearance_required: bool = False
    excluded_work_authorization_flags: list[Literal["US_CITIZENSHIP_REQUIRED", "SPONSORSHIP_AVAILABLE", "NO_SPONSORSHIP", "ALREADY_AUTHORIZED_REQUIRED"]] = Field(default_factory=list, max_length=20)
    excluded_conditions: list[Literal["ON_CALL", "NIGHT_SHIFT", "CONTRACT_1099", "COMMISSION", "DOOR_TO_DOOR", "CLEARANCE_REQUIRED", "MANDATORY_RELOCATION"]] = Field(default_factory=list, max_length=20)
    max_travel_percent: float | None = Field(default=None, ge=0, le=100)
    source_ids: list[str] = Field(default_factory=list, max_length=100)


class JobsListQuery(JobsMembershipQuery):
    # URL query values arrive as strings. The comparison JSON uses the strict base model.
    model_config = ConfigDict(strict=False, extra="ignore")
    profile_id: str | None = None
    search_profile_id: str | None = Field(default=None, max_length=128)
    sort: Literal["score", "newest", "company", "title", "salary_high", "salary_low",
                  "application_priority"] = "score"
    limit: int = Field(default=200, ge=1, le=500)
    cursor: str | None = Field(default=None, min_length=1, max_length=512)

    @staticmethod
    def max_cursor_offset(sort: str = "score") -> int:
        return 499 if sort == "application_priority" else 1_000_000

    @staticmethod
    def pagination_scope(profile_id: str | None, search_profile_id: str | None, sort: str,
                         query: JobsMembershipQuery, criteria: dict | None) -> str:
        payload = {
            "profile_id": profile_id,
            "search_profile_id": search_profile_id,
            "sort": sort,
            "query": query.model_dump(exclude_unset=True, mode="json"),
            "criteria": criteria,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def encode_cursor(scope: str, offset: int) -> str:
        import base64

        raw = json.dumps(
            {"v": 1, "scope": scope, "offset": offset},
            sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @classmethod
    def decode_cursor(cls, cursor: str, expected_scope: str, *, max_offset: int | None = None) -> int:
        import base64
        import binascii

        upper_bound = cls.max_cursor_offset() if max_offset is None else max_offset
        try:
            raw_bytes = cursor.encode("ascii")
            decoded = base64.b64decode(raw_bytes, altchars=b"-_", validate=True)
            if base64.urlsafe_b64encode(decoded).decode("ascii") != cursor:
                raise ValueError()
            payload = json.loads(decoded.decode("utf-8"))
            if (
                not isinstance(payload, dict)
                or set(payload) != {"v", "scope", "offset"}
                or type(payload["v"]) is not int
                or payload["v"] != 1
                or payload["scope"] != expected_scope
                or type(payload["offset"]) is not int
                or not 1 <= payload["offset"] <= upper_bound
            ):
                raise ValueError()
            return payload["offset"]
        except (ValueError, TypeError, UnicodeDecodeError, binascii.Error):
            raise HTTPException(422, "Invalid jobs pagination cursor") from None


COMPANY_CONTEXT_VIEW_LIMIT = 20
COMPANY_SOURCE_LEGACY_PAGE_SIZE = 100


def _company_sources_pagination_scope(profile_id: str | None) -> str:
    payload = {"profile_id": profile_id, "sort": "company_name,id"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _company_sources_registry_pagination_scope(company_id: str | None) -> str:
    payload = {"company_id": company_id, "sort": "company_id,provider,tenant,id"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _encode_company_sources_cursor(scope: str, offset: int) -> str:
    import base64

    raw = json.dumps(
        {"v": 1, "scope": scope, "offset": offset},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_company_sources_cursor(cursor: str, expected_scope: str, *, max_offset: int = 1_000_000) -> int:
    import base64
    import binascii

    try:
        raw_bytes = cursor.encode("ascii")
        decoded = base64.b64decode(raw_bytes, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(decoded).decode("ascii") != cursor:
            raise ValueError()
        payload = json.loads(decoded.decode("utf-8"))
        if (
            not isinstance(payload, dict)
            or set(payload) != {"v", "scope", "offset"}
            or type(payload["v"]) is not int
            or payload["v"] != 1
            or payload["scope"] != expected_scope
            or type(payload["offset"]) is not int
            or not 1 <= payload["offset"] <= max_offset
        ):
            raise ValueError()
        return payload["offset"]
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(422, "Invalid company sources pagination cursor") from None


def _application_history_scope(profile_id: str, limit: int) -> str:
    payload = {"profile_id": profile_id, "sort": "created_at_desc,id_desc", "limit": limit}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _encode_application_history_cursor(scope: str, created_at: str, application_id: str) -> str:
    import base64

    raw = json.dumps({
        "v": 1, "scope": scope, "created_at": created_at, "id": application_id,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_application_history_cursor(cursor: str, expected_scope: str) -> tuple[str, str]:
    import base64
    import binascii

    try:
        raw_bytes = cursor.encode("ascii")
        decoded = base64.b64decode(raw_bytes, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(decoded).decode("ascii") != cursor:
            raise ValueError()
        payload = json.loads(decoded.decode("utf-8"))
        if (
                not isinstance(payload, dict)
                or set(payload) != {"v", "scope", "created_at", "id"}
                or type(payload["v"]) is not int or payload["v"] != 1
                or payload["scope"] != expected_scope
                or not isinstance(payload["created_at"], str) or not payload["created_at"]
                or len(payload["created_at"]) > 64
                or not isinstance(payload["id"], str) or not payload["id"]
                or len(payload["id"]) > 128
        ):
            raise ValueError()
        return payload["created_at"], payload["id"]
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(422, "Invalid application history pagination cursor") from None


def create_app(store, mock_origin, output_dir, redis_url="redis://127.0.0.1:6379/0",
               operation_mode="PERSONAL", *,
               source_registry: SourceAdapterRegistry = DEFAULT_SOURCE_ADAPTER_REGISTRY,
               application_registry: ApplicationAdapterRegistry = DEFAULT_APPLICATION_ADAPTER_REGISTRY,
               company_context_client_factory=None,
               company_context_router_factory=None,
               agent_registry_factory=None):
    install_http_access_log_guard()
    from services.applications.configuration import configured_submission_policy
    submission_policy = configured_submission_policy()
    from services.applications.browser_profiles import configured_browser_profile
    browser_profile = configured_browser_profile()
    if (source_registry is DEFAULT_SOURCE_ADAPTER_REGISTRY
            or application_registry is DEFAULT_APPLICATION_ADAPTER_REGISTRY):
        registry_module = configured_extension_registry_module()
        if source_registry is DEFAULT_SOURCE_ADAPTER_REGISTRY:
            source_registry = configured_source_registry(registry_module)
        if application_registry is DEFAULT_APPLICATION_ADAPTER_REGISTRY:
            application_registry = configured_application_registry(registry_module)
    operation_mode = parse_operation_mode(operation_mode)
    public_host = os.environ.get("MJOBS_PUBLIC_HOST", "").strip().lower()
    if public_host and ("." not in public_host or not re.fullmatch(
        r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*",
        public_host,
    )):
        raise ValueError("MJOBS_PUBLIC_HOST_INVALID")
    deploy_sha = os.environ.get("MJOBS_DEPLOY_SHA", "").strip().lower()
    if deploy_sha and not re.fullmatch(r"[0-9a-f]{40}", deploy_sha):
        raise ValueError("MJOBS_DEPLOY_SHA_INVALID")
    notifications_enabled_value = os.environ.get("MJOBS_NOTIFICATIONS_ENABLED", "0")
    if notifications_enabled_value not in {"0", "1"}:
        raise ValueError("MJOBS_NOTIFICATIONS_ENABLED_INVALID")
    notifications_enabled = notifications_enabled_value == "1"
    if operation_mode == "FIXTURE":
        guard = MockClient(mock_origin)
        guard.close()
    store.bind_workspace_mode(operation_mode)
    app = FastAPI(title="MJobs", description="Local job discovery, factual preparation and tracking. External submission disabled.")
    app.state.credential_probe_slots = threading.BoundedSemaphore(
        CREDENTIAL_PROBE_MAX_IN_FLIGHT)
    from apps.api.search_history import create_search_history_router
    app.include_router(create_search_history_router(store))
    from apps.api.ai_usage_aggregate import create_ai_usage_aggregate_router
    app.include_router(create_ai_usage_aggregate_router(store))
    from apps.api.source_candidate_evaluation import create_source_candidate_evaluation_router
    app.include_router(create_source_candidate_evaluation_router(store))
    from apps.api.campaign_analytics import create_campaign_analytics_router
    app.include_router(create_campaign_analytics_router(store))
    from apps.api.dashboard_metrics import create_dashboard_metrics_router
    app.include_router(create_dashboard_metrics_router(store))
    from apps.api.job_inventory import create_job_inventory_router
    app.include_router(create_job_inventory_router(store))
    from apps.api.analytics import create_analytics_router
    app.include_router(create_analytics_router(store))
    from apps.api.collection_children import create_collection_children_router
    app.include_router(create_collection_children_router(store))
    from apps.api.fact_rejections import create_fact_rejections_router
    app.include_router(create_fact_rejections_router(store))
    from apps.api.recently_viewed import create_recently_viewed_router
    app.include_router(create_recently_viewed_router(store))
    from apps.api.resume_workspace_editor import create_resume_workspace_editor_router
    app.include_router(create_resume_workspace_editor_router(store))
    from apps.api.resume_workspace_preview import (
        REVISION_PREVIEW_PATH, create_resume_workspace_preview_router)
    app.include_router(create_resume_workspace_preview_router(store, path=REVISION_PREVIEW_PATH))
    from apps.api.job_risk_signals import create_job_risk_signals_router
    app.include_router(create_job_risk_signals_router(store))
    from apps.api.recruiter_classification import create_recruiter_classification_router
    app.include_router(create_recruiter_classification_router(store))
    from apps.api.application_priority import create_application_priority_router
    app.include_router(create_application_priority_router(store))
    from apps.api.application_multipage_state import create_application_multipage_state_router
    app.include_router(create_application_multipage_state_router(store))
    from apps.api.application_supporting_documents import create_application_supporting_documents_router
    app.include_router(create_application_supporting_documents_router(store))
    from apps.api.application_kit_manifest_routes import create_application_kit_manifest_router
    app.include_router(create_application_kit_manifest_router(store))
    from apps.api.application_attempt_history import create_application_attempt_history_router
    app.include_router(create_application_attempt_history_router(store))
    from apps.api.application_auto_submit_rule import create_application_auto_submit_rule_router
    app.include_router(create_application_auto_submit_rule_router(store))
    from apps.api.application_automation_modes import create_application_automation_modes_router
    app.include_router(create_application_automation_modes_router(store))
    app.include_router(create_automation_global_switches_router(store))
    from apps.api.application_rules import create_application_rules_router
    app.include_router(create_application_rules_router(store))
    app.include_router(create_source_submission_policy_router(store))
    from apps.api.daily_review_inbox_routes import create_daily_review_inbox_router
    app.include_router(create_daily_review_inbox_router(store))
    from apps.api.resume_outcomes import create_resume_outcomes_router
    app.include_router(create_resume_outcomes_router(store))
    from apps.api.resume_impact_analysis import create_resume_impact_analysis_router
    app.include_router(create_resume_impact_analysis_router(store))
    from apps.api.ats_resume_compatibility import create_ats_resume_compatibility_router
    app.include_router(create_ats_resume_compatibility_router(store, output_dir))
    from apps.api.company_context_refresh import create_company_context_refresh_router
    app.include_router(create_company_context_refresh_router(
        store,
        client_factory=company_context_client_factory,
        router_factory=company_context_router_factory,
    ))
    from apps.api.application_confirmation_recovery import create_application_confirmation_recovery_router
    app.include_router(create_application_confirmation_recovery_router(store, mock_origin, operation_mode))
    from apps.api.application_form_review import create_application_form_review_router
    app.include_router(create_application_form_review_router(
        store, registry=application_registry,
    ))
    from apps.api.controlled_application_dry_run import create_controlled_application_dry_run_router
    app.include_router(create_controlled_application_dry_run_router(store))
    from apps.api.mock_dynamic_review import create_mock_dynamic_review_router
    app.include_router(create_mock_dynamic_review_router(store))
    from apps.api.dynamic_application_fields import create_dynamic_application_fields_router
    app.include_router(create_dynamic_application_fields_router(store))
    from apps.api.document_archive import create_document_archive_router
    app.include_router(create_document_archive_router(store))
    from apps.api.manual_auth import create_manual_auth_router
    app.include_router(create_manual_auth_router(store, mock_origin, output_dir, operation_mode))
    from apps.api.fixture_company_monitoring import create_fixture_company_monitoring_router
    app.include_router(create_fixture_company_monitoring_router(store, mock_origin, operation_mode))
    from apps.api.fixture_company_identity import create_fixture_company_identity_router
    app.include_router(create_fixture_company_identity_router(store, operation_mode))
    from apps.api.company_discovery_activity import create_company_discovery_activity_router
    app.include_router(create_company_discovery_activity_router(store))
    from apps.api.company_discovery_queue import create_company_discovery_queue_router
    app.include_router(create_company_discovery_queue_router(store))
    from apps.api.company_search_intent import create_company_search_intent_router
    app.include_router(create_company_search_intent_router(store))
    from apps.api.company_route_discovery import create_company_route_discovery_router
    app.include_router(create_company_route_discovery_router(store))
    from apps.api.skill_gap_heatmap import create_skill_gap_heatmap_router
    app.include_router(create_skill_gap_heatmap_router(store))
    from apps.api.search_profile_suggestions import create_search_profile_suggestions_router
    app.include_router(create_search_profile_suggestions_router(store))
    from apps.api.cheap_prefilter import create_cheap_prefilter_router
    app.include_router(create_cheap_prefilter_router(store))
    from apps.api.resume_page_fit import create_resume_page_fit_router
    app.include_router(create_resume_page_fit_router(store, output_dir))
    from apps.api.resume_rewrite_review import create_resume_rewrite_review_router
    app.include_router(create_resume_rewrite_review_router(store))
    from apps.api.linkedin_profile_import import create_linkedin_profile_import_router
    app.include_router(create_linkedin_profile_import_router(store, output_dir))
    from apps.api.career_story_bank import create_career_story_bank_router
    app.include_router(create_career_story_bank_router(store))
    from apps.api.career_story_selection import create_career_story_selection_router
    app.include_router(create_career_story_selection_router(store))
    from apps.api.profile_section_recommendations import create_profile_section_recommendations_router
    app.include_router(create_profile_section_recommendations_router(store))
    from apps.api.cover_letter_preview import create_cover_letter_preview_router
    app.include_router(create_cover_letter_preview_router(store, output_dir))
    from apps.api.company_name_confirmation import create_company_name_confirmation_router
    app.include_router(create_company_name_confirmation_router(store))
    from apps.api.interview_preparation import create_interview_preparation_router
    app.include_router(create_interview_preparation_router(store))
    from apps.api.job_tasks import create_job_tasks_router, profile_job_authority
    from services.notifications.configuration import load_config as load_notification_config
    app.include_router(create_job_tasks_router(
        store, lambda _profile_id: load_notification_config().quiet_hours,
        profile_job_authority))
    from functools import partial
    from apps.api.networking_outreach import create_networking_outreach_router
    from packages.persistence.job_selection_authority import selected_job_authority
    from packages.persistence.networking_outreach import NetworkingOutreachRepository
    app.include_router(create_networking_outreach_router(
        store, NetworkingOutreachRepository(store, partial(selected_job_authority, store)),
    ))
    from apps.api.professional_contacts import create_professional_contacts_router
    app.include_router(create_professional_contacts_router(store))
    from apps.api.contact_proposals import create_contact_proposals_router
    app.include_router(create_contact_proposals_router(store))
    from apps.api.role_lenses import create_role_lenses_router
    app.include_router(create_role_lenses_router(store))
    from apps.api.browser_job_extraction import create_browser_job_extraction_router
    app.include_router(create_browser_job_extraction_router(store))
    from apps.api.application_answer_matching import create_application_answer_matching_router
    app.include_router(create_application_answer_matching_router(store))
    from apps.api.answer_question_review import create_ordinary_question_review_router
    app.include_router(create_ordinary_question_review_router(store))
    from apps.api.application_answer_resume import create_application_answer_resume_router
    app.include_router(create_application_answer_resume_router(
        store, operation_mode, mock_origin=mock_origin, output_dir=output_dir,
    ))
    from apps.api.scoring_profiles import create_scoring_profiles_router
    app.include_router(create_scoring_profiles_router(store))
    from apps.api.matching_explanations import create_matching_explanations_router
    app.include_router(create_matching_explanations_router(store))
    from apps.api.job_decision_brief import create_job_decision_brief_router
    app.include_router(create_job_decision_brief_router(store))
    from apps.api.job_comparison import create_job_comparison_router
    app.include_router(create_job_comparison_router(store))
    from apps.api.match_feedback import create_match_feedback_router
    app.include_router(create_match_feedback_router(store))
    from apps.api.company_preferences import create_company_preferences_router
    app.include_router(create_company_preferences_router(store))
    from apps.api.company_workspace import create_company_workspace_router
    app.include_router(create_company_workspace_router(store))
    from apps.api.source_relationship_graph import create_source_relationship_graph_router
    app.include_router(create_source_relationship_graph_router(store))
    from apps.api.data_export import create_data_export_router
    app.include_router(create_data_export_router(store, output_dir=output_dir))
    from apps.api.sheets_tracker import create_sheets_tracker_router
    app.include_router(create_sheets_tracker_router(store))
    from apps.api.transient_retention import create_transient_retention_router
    app.include_router(create_transient_retention_router(store=store))
    from apps.api.operation_progress import create_operation_progress_router
    app.include_router(create_operation_progress_router(store))
    from apps.api.agent_diagnostics import create_agent_diagnostics_router
    app.include_router(create_agent_diagnostics_router(
        store, registry_factory=agent_registry_factory,
    ))
    from apps.api.dice_preview import create_dice_preview_router
    app.include_router(create_dice_preview_router(store, operation_mode))
    hosts = ["127.0.0.1", "localhost", "api"]
    if public_host:
        hosts.append(public_host)
    else:
        hosts.append("testserver")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    app.add_middleware(LocalOriginMiddleware, public_host=public_host)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, error):
        # ServerErrorMiddleware emits unhandled 500s outside user middleware.
        # Apply the same privacy policy explicitly and never reflect exception
        # details, which can contain database parameters or applicant content.
        headers = dict(BROWSER_SECURITY_HEADERS)
        if public_host and request.url.hostname == public_host:
            headers.update(PUBLIC_HOST_SECURITY_HEADERS)
        return JSONResponse({"detail": "Internal server error"}, status_code=500,
                            headers=headers)

    @app.exception_handler(ValueError)
    async def invalid(_, error):
        if getattr(error, 'code', None) == 'AVOID_LIST_BLOCKED':
            return JSONResponse({"detail": {"code": error.code, "message": str(error)}}, status_code=422)
        return JSONResponse({"detail": str(error)}, status_code=422)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        if "/provider-credentials" in request.url.path:
            return JSONResponse({"detail": {"code": "CREDENTIAL_INPUT_INVALID"}}, status_code=422)
        if request.url.path.startswith("/profiles/") and request.url.path.endswith(
                ("/ai-task-settings", "/ai-cost-policy")):
            code = ("AI_TASK_CONFIG_INVALID" if request.url.path.endswith("/ai-task-settings")
                    else "AI_FUNNEL_POLICY_INVALID")
            return JSONResponse({"detail": {"code": code}}, status_code=422)
        # A dict key in a Pydantic error location, or text in a custom
        # validator message/type, can originate in applicant input. Do not
        # reflect any of those strings. Preserve a bounded structural shape,
        # numeric list indexes and a closed set of useful error categories.
        safe_messages = {
            "missing": "Required field missing",
            "extra_forbidden": "Unexpected field",
            "string_type": "Expected a string",
            "string_too_short": "String too short",
            "string_too_long": "String too long",
            "string_pattern_mismatch": "Invalid string format",
            "int_type": "Expected an integer",
            "int_parsing": "Expected an integer",
            "float_type": "Expected a number",
            "float_parsing": "Expected a number",
            "finite_number": "Expected a finite number",
            "bool_type": "Expected a boolean",
            "bool_parsing": "Expected a boolean",
            "literal_error": "Unsupported choice",
            "list_type": "Expected a list",
            "dict_type": "Expected an object",
            "greater_than": "Value too small",
            "greater_than_equal": "Value too small",
            "less_than": "Value too large",
            "less_than_equal": "Value too large",
            "json_invalid": "Invalid JSON",
            "value_error": "Invalid request value",
        }
        safe_errors = []
        for item in error.errors()[:32]:
            raw_location = item.get("loc", ())
            safe_location = []
            for index, part in enumerate(raw_location):
                if index >= 6:
                    break
                if index == 0 and part in ("body", "query", "path", "header", "cookie"):
                    safe_location.append(part)
                elif type(part) is int and 0 <= part <= 100_000:
                    safe_location.append(part)
                else:
                    safe_location.append("[field]")
            error_type = item.get("type")
            if not isinstance(error_type, str) or error_type not in safe_messages:
                error_type = "value_error"
            safe_errors.append({
                "loc": safe_location,
                "msg": safe_messages[error_type],
                "type": error_type,
            })
        return JSONResponse({"detail": safe_errors}, status_code=422)

    @app.exception_handler(NoResultFound)
    async def missing(_, error):
        return JSONResponse({"detail": "Entity not found"}, status_code=404)

    from apps.api.runtime_routes import create_runtime_router
    runtime_router = create_runtime_router(
        store=store,
        mock_origin=mock_origin,
        redis_url=redis_url,
        operation_mode=operation_mode,
        deploy_sha=deploy_sha,
        submission_policy=submission_policy,
        browser_profile=browser_profile,
        notifications_enabled=notifications_enabled,
        redis_client=Redis,
    )
    app.router.routes.extend(runtime_router.routes)

    def queued(kind, entity_id, params, *, connection=None, preparation_priority=None,
               reuse_saved_tailor_resume=False):
        try:
            operation_id = enqueue_operation(store, kind, entity_id, params, connection=connection,
                                             preparation_priority=preparation_priority,
                                             reuse_saved_tailor_resume=reuse_saved_tailor_resume)
        except ValueError as error:
            if str(error) == "SAVED_SEARCH_DELETED":
                raise HTTPException(409, "Saved search was deleted") from None
            if str(error) == "PROFILE_SCORING_IN_PROGRESS":
                raise HTTPException(409, {"code": str(error)}) from None
            if str(error) in {"PREPARATION_REQUEST_CONFLICT", "PREPARATION_INPUT_CHANGED"}:
                raise HTTPException(409, str(error)) from None
            raise
        if connection is None:
            with store.engine.connect() as owned_connection:
                state = owned_connection.execute(select(m.operations.c.state).where(
                    m.operations.c.id == operation_id)).scalar_one()
        else:
            state = connection.execute(select(m.operations.c.state).where(
                m.operations.c.id == operation_id)).scalar_one()
        return {"operation_id": operation_id, "state": state}

    @app.get("/profiles")
    def profiles():
        return {"profiles": store.profiles()}

    @app.get("/profiles/{profile_id}")
    def profile_read(profile_id: str):
        return public_profile(store.profile(profile_id))

    @app.get("/profiles/{profile_id}/audit-history")
    def profile_audit_history(profile_id: str, limit: int = Query(default=100, ge=1, le=200)):
        try:
            return list_audit_history(store, profile_id, limit)
        except NoResultFound as exc:
            raise HTTPException(404, "Profile not found") from exc

    @app.get("/profiles/{profile_id}/ai-task-settings")
    def ai_task_settings(profile_id: str):
        configured = store.ai_task_settings(profile_id)
        configuration = AITaskConfiguration.from_mapping(configured)
        return {"profile_id": profile_id, "tasks": {
            task: {"provider": configuration.for_task(task).provider,
                   "model": configuration.for_task(task).model}
            for task in AI_TASKS
        }, "fallback_capabilities": fallback_capabilities()}

    @app.put("/profiles/{profile_id}/ai-task-settings")
    def save_ai_task_settings(profile_id: str, value: AITaskSettingsInput):
        try:
            configuration = AITaskConfiguration.from_mapping({
                task: selection for task, selection in value.tasks.items()
            })
        except ValueError as error:
            raise HTTPException(422, {"code": str(error)}) from None
        for task in AI_TASKS:
            selection = configuration.for_task(task)
            if selection.provider == "disabled":
                continue
            try:
                create_provider(selection.provider)
            except AIProviderError as error:
                raise HTTPException(422, {"code": error.code}) from None
            except ValueError as error:
                raise HTTPException(422, {"code": str(error)}) from None
        selections = {
            task: {"provider": configuration.for_task(task).provider,
                   "model": configuration.for_task(task).model}
            for task in AI_TASKS
        }
        saved = store.save_ai_task_settings(profile_id, selections)
        return {"profile_id": profile_id, "tasks": saved,
                "fallback_capabilities": fallback_capabilities()}

    @app.get("/profiles/{profile_id}/provider-credentials")
    def list_provider_credentials(profile_id: str):
        with credential_error_boundary():
            return {"profile_id": profile_id, "credentials": store.provider_credentials(profile_id)}

    @app.put("/profiles/{profile_id}/provider-credentials/{provider}")
    def save_provider_credential(profile_id: str, provider: str, value: ProviderCredentialInput):
        with credential_error_boundary():
            if provider not in ("openai", "anthropic"):
                raise HTTPException(422, {"code": "CREDENTIAL_PROVIDER_UNSUPPORTED"})
            cipher = CredentialCipher.from_environment()
            encrypted = cipher.encrypt(profile_id, provider, value.secret.get_secret_value())
            metadata = store.save_provider_credential(profile_id, provider, encrypted)
            return {"profile_id": profile_id, "provider": provider, **metadata}

    @app.delete("/profiles/{profile_id}/provider-credentials/{provider}")
    def delete_provider_credential(profile_id: str, provider: str):
        with credential_error_boundary():
            if provider not in ("openai", "anthropic"):
                raise HTTPException(422, {"code": "CREDENTIAL_PROVIDER_UNSUPPORTED"})
            if not store.delete_provider_credential(profile_id, provider):
                raise HTTPException(404, {"code": "CREDENTIAL_NOT_FOUND"})
            return {"profile_id": profile_id, "provider": provider, "deleted": True}

    @app.post("/profiles/{profile_id}/provider-credentials/{provider}/test")
    async def test_provider_credential(profile_id: str, provider: str, request: Request):
        with credential_error_boundary():
            if provider not in ("openai", "anthropic"):
                raise HTTPException(422, {"code": "CREDENTIAL_PROVIDER_UNSUPPORTED"})
            encrypted = store.encrypted_provider_credential(profile_id, provider)
            if encrypted is None:
                raise HTTPException(404, {"code": "CREDENTIAL_NOT_FOUND"})
            secret = CredentialCipher.from_environment().decrypt(profile_id, provider, encrypted)
            from services.credentials.connection import (
                provider_connection_deadline, test_provider_connection,
            )

            cancellation_event = threading.Event()
            watcher_stopping = asyncio.Event()
            probe_deadline = provider_connection_deadline()
            probe_slots = app.state.credential_probe_slots
            if not probe_slots.acquire(blocking=False):
                raise HTTPException(503, {"code": "CREDENTIAL_PROVIDER_BUSY"})

            async def watch_disconnect():
                while not cancellation_event.is_set() and not watcher_stopping.is_set():
                    if await request.is_disconnected():
                        cancellation_event.set()
                        return
                    await asyncio.sleep(0.025)

            try:
                probe = asyncio.create_task(asyncio.to_thread(
                    test_provider_connection, provider, secret,
                    cancellation_event=cancellation_event, deadline=probe_deadline))
            except BaseException:
                probe_slots.release()
                raise
            # Keep capacity reserved through worker-thread cleanup even if the
            # ASGI task is cancelled while awaiting the shielded probe.
            def probe_finished(completed):
                try:
                    # Repeated request cancellation may abandon this shielded task.
                    # Retrieve late exceptions without formatting or logging them.
                    if not completed.cancelled():
                        completed.exception()
                finally:
                    probe_slots.release()

            probe.add_done_callback(probe_finished)
            disconnect_watcher = asyncio.create_task(watch_disconnect())
            request_cancelled = False
            try:
                # Shield the owned thread: ASGI task cancellation must signal the
                # probe and wait for its bounded transport cleanup, not orphan it.
                try:
                    result = await asyncio.shield(probe)
                except asyncio.CancelledError:
                    request_cancelled = True
                    cancellation_event.set()
                    try:
                        result = await asyncio.shield(probe)
                    except Exception:
                        # Cleanup failures cannot turn request cancellation into
                        # a response or disclose a late transport exception.
                        raise asyncio.CancelledError from None
            finally:
                # Starlette's non-blocking is_disconnected probe can absorb a raw
                # task cancellation while its receive cancel-scope unwinds. Give
                # the watcher an explicit exit condition before cancelling it.
                watcher_stopping.set()
                disconnect_watcher.cancel()
                try:
                    await disconnect_watcher
                except asyncio.CancelledError:
                    pass
            # Request cancellation can arrive during either probe cleanup or
            # watcher teardown. Do not publish metadata or let a store failure
            # replace cancellation with an HTTP response.
            current_task = asyncio.current_task()
            if request_cancelled or (current_task is not None and current_task.cancelling()):
                raise asyncio.CancelledError
            metadata = store.record_provider_credential_test(profile_id, provider, result["status"])
            if metadata is None:
                raise HTTPException(404, {"code": "CREDENTIAL_NOT_FOUND"})
            return {"profile_id": profile_id, "provider": provider,
                    "status": result["status"], "code": result["code"],
                    "last_tested_at": metadata["last_tested_at"]}

    @app.get("/profiles/{profile_id}/ai-cost-policy")
    def ai_cost_policy(profile_id: str):
        configured = store.ai_cost_policy(profile_id)
        policy = configured or asdict(AICostPolicy())
        return {"profile_id": profile_id, "policy": policy}

    @app.get("/profiles/{profile_id}/application-answer-confidence-thresholds")
    def application_answer_confidence_thresholds(profile_id: str):
        try:
            policy = get_answer_confidence_policy(store, profile_id)
        except NoResultFound as exc:
            raise HTTPException(404, "Profile not found") from exc
        return {"profile_id": profile_id, "policy": policy or DEFAULT_ANSWER_CONFIDENCE_POLICY}

    @app.put("/profiles/{profile_id}/application-answer-confidence-thresholds")
    def save_application_answer_confidence_thresholds(
        profile_id: str, value: AnswerConfidencePolicyInput,
    ):
        try:
            policy = save_answer_confidence_policy(store, profile_id, value.model_dump())
        except NoResultFound as exc:
            raise HTTPException(404, "Profile not found") from exc
        except ValueError as exc:
            raise HTTPException(422, {"code": str(exc)}) from None
        return {"profile_id": profile_id, "policy": policy}

    @app.put("/profiles/{profile_id}/ai-cost-policy")
    def save_ai_cost_policy(profile_id: str, value: AICostPolicyInput):
        try:
            policy = AICostPolicy(**value.model_dump())
        except ValueError as error:
            raise HTTPException(422, {"code": str(error)}) from None
        saved = store.save_ai_cost_policy(profile_id, asdict(policy))
        return {"profile_id": profile_id, "policy": saved}

    @app.get("/profiles/{profile_id}/pipeline/{operation_id}/review")
    def pipeline_review(profile_id: str, operation_id: str):
        from services.discovery.pipeline_review import preview_pipeline
        from services.ai.durable_evaluation import DurableEvaluationError
        try:
            return preview_pipeline(store, profile_id, operation_id)
        except DurableEvaluationError as error:
            raise HTTPException(404 if error.code.endswith("NOT_FOUND") else 409,
                                {"code": error.code}) from None
        except ValueError:
            raise HTTPException(422, {"code": "PIPELINE_REVIEW_INPUT_INVALID"}) from None

    @app.post("/profiles/{profile_id}/pipeline/{operation_id}/evaluate", status_code=202)
    def pipeline_evaluate(profile_id: str, operation_id: str, value: PipelineEvaluationRequest):
        from services.discovery.pipeline_review import queue_pipeline_evaluation
        from services.ai.durable_evaluation import DurableEvaluationError
        require_profile_automation_switch(store.profile(profile_id), "ai_processing_enabled")
        try:
            return queue_pipeline_evaluation(store, profile_id, operation_id,
                                             value.request_id, value.preview_fingerprint)
        except DurableEvaluationError as error:
            raise HTTPException(404 if error.code.endswith("NOT_FOUND") else 409,
                                {"code": error.code}) from None
        except ValueError:
            raise HTTPException(422, {"code": "PIPELINE_REVIEW_INPUT_INVALID"}) from None

    @app.get("/profiles/{profile_id}/pipeline/{operation_id}/flow")
    def pipeline_flow(profile_id: str, operation_id: str):
        from services.discovery.pipeline_execution import read_pipeline_flow
        from services.ai.durable_evaluation import DurableEvaluationError
        try:
            return read_pipeline_flow(store, profile_id, operation_id)
        except DurableEvaluationError as error:
            raise HTTPException(404 if error.code.endswith("NOT_FOUND") else 409,
                                {"code": error.code}) from None
        except ValueError:
            raise HTTPException(422, {"code": "PIPELINE_FLOW_INPUT_INVALID"}) from None

    @app.post(
        "/profiles/{profile_id}/pipeline/{operation_id}/applications/{application_id}/mock-run",
        status_code=202,
    )
    def pipeline_mock_run(
        profile_id: str,
        operation_id: str,
        application_id: str,
        value: PipelineMockRunRequest,
    ):
        if operation_mode != "FIXTURE":
            raise HTTPException(
                409,
                "Fictional application actions are available only in verification mode",
            )
        from packages.persistence.store import WorkspaceModeError
        from services.ai.durable_evaluation import DurableEvaluationError
        from services.applications.attempt_history import AttemptConflict
        from services.applications.rehearsal_store import RehearsalStoreError
        from services.discovery.pipeline_execution import queue_pipeline_mock_run
        try:
            return queue_pipeline_mock_run(
                store,
                profile_id,
                operation_id,
                application_id,
                request_id=value.request_id,
                submit=value.submit,
                confirm_mock_submission=value.confirm_mock_submission,
                expected_input_fingerprint=value.expected_input_fingerprint,
            )
        except WorkspaceModeError as error:
            raise HTTPException(409, {"code": error.code}) from None
        except DurableEvaluationError as error:
            raise HTTPException(404 if error.code.endswith("NOT_FOUND") else 409,
                                {"code": error.code}) from None
        except (AttemptConflict, RehearsalStoreError) as error:
            raise HTTPException(409, {"code": error.code}) from None
        except ValueError:
            raise HTTPException(422, {"code": "PIPELINE_MOCK_RUN_INPUT_INVALID"}) from None

    @app.post(
        "/profiles/{profile_id}/pipeline/{operation_id}/applications/{application_id}/track",
    )
    def pipeline_track(
        profile_id: str,
        operation_id: str,
        application_id: str,
        value: PipelineTrackingRequest,
    ):
        if operation_mode != "FIXTURE":
            raise HTTPException(
                409,
                "Fictional application actions are available only in verification mode",
            )
        from packages.persistence.store import WorkspaceModeError
        from services.ai.durable_evaluation import DurableEvaluationError
        from services.discovery.pipeline_execution import record_pipeline_tracking
        try:
            return record_pipeline_tracking(
                store,
                profile_id,
                operation_id,
                application_id,
                request_id=value.request_id,
                status=value.status,
                user_reported=value.user_reported,
            )
        except WorkspaceModeError as error:
            raise HTTPException(409, {"code": error.code}) from None
        except DurableEvaluationError as error:
            raise HTTPException(404 if error.code.endswith("NOT_FOUND") else 409,
                                {"code": error.code}) from None
        except ValueError as error:
            raise HTTPException(422, {"code": str(error)}) from None

    @app.get("/profiles/{profile_id}/ai-cost-plan")
    def ai_cost_plan(profile_id: str, search_profile_id: str | None = Query(default=None, min_length=1, max_length=128)):
        from services.ai.selected_search_candidates import build_inputs, public_preview
        from services.ai.durable_evaluation import DurableEvaluationError
        policy = AICostPolicy(**(store.ai_cost_policy(profile_id) or {}))
        configuration = AITaskConfiguration.from_mapping(store.ai_task_settings(profile_id))
        try:
            snapshot, plan, scanned = build_inputs(store, profile_id, policy, configuration, search_profile_id)
            return {'profile_id': profile_id, **public_preview(snapshot, plan, scanned)}
        except DurableEvaluationError as error:
            raise HTTPException(404 if error.code == 'AI_SEARCH_NOT_FOUND' else 422,
                                {'code': error.code}) from None
        except ValueError:
            raise HTTPException(422, {'code': 'AI_SEARCH_INPUT_INVALID'}) from None

    @app.get("/profiles/{profile_id}/ai-cost-plan/evaluations")
    def ai_cost_evaluation_history(profile_id: str,
                                   limit: int = Query(default=20, ge=1, le=100)):
        from services.ai.selected_search_candidates import evaluation_history
        return {"profile_id": profile_id, "runs": evaluation_history(store, profile_id, limit)}

    @app.post("/profiles/{profile_id}/ai-cost-plan/evaluations/{run_id}/review-documents")
    def review_ai_document_candidates(profile_id: str, run_id: str,
                                      value: AIDocumentReviewInput):
        try:
            return store.review_ai_document_candidates(profile_id, run_id, value.job_ids)
        except ValueError as error:
            code = str(error)
            status = 404 if code == "AI_EVALUATION_RUN_NOT_FOUND" else (
                409 if code in ("AI_EVALUATION_PROFILE_CHANGED", "AI_DOCUMENT_CANDIDATE_LIMIT",
                               "AI_EVALUATION_JOB_CHANGED", "AI_EVALUATION_INPUT_UNKNOWN")
                else 422)
            raise HTTPException(status, {"code": code}) from None

    @app.post('/profiles/{profile_id}/ai-cost-plan/evaluate/queued', status_code=202)
    def queue_ai_cost_evaluation(profile_id: str, value: AIEvaluationRequest):
        from services.ai.durable_evaluation import queue_evaluation, DurableEvaluationError
        require_profile_automation_switch(
            store.profile(profile_id), "ai_processing_enabled",
        )
        try:
            return queue_evaluation(store, profile_id, value.request_id,
                                    value.search_profile_id, value.preview_fingerprint)
        except DurableEvaluationError as error:
            status_code = 404 if error.code == 'AI_SEARCH_NOT_FOUND' else (
                409 if error.code in ('AI_PROVIDER_DISABLED', 'AI_EVALUATION_IDENTITY_CONFLICT',
                                      'AI_EVALUATION_PREVIEW_CHANGED', 'AI_EVALUATION_PROFILE_CHANGED',
                                      'AI_EVALUATION_JOB_CHANGED', 'AI_EVALUATION_INPUT_UNKNOWN',
                                      'AI_PROVIDER_CREDENTIAL_CHANGED') else 422)
            raise HTTPException(status_code, {'code': error.code}) from None
        except ValueError:
            raise HTTPException(422, {'code': 'AI_SEARCH_INPUT_INVALID'}) from None

    @app.get('/profiles/{profile_id}/ai-cost-plan/operations/{operation_id}')
    def ai_cost_evaluation_status(profile_id: str, operation_id: str):
        from services.ai.durable_evaluation import read_evaluation, DurableEvaluationError
        try:
            return read_evaluation(store, profile_id, operation_id)
        except DurableEvaluationError as error:
            raise HTTPException(404, {'code': error.code}) from None

    @app.get('/profiles/{profile_id}/ai-cost-plan/operations')
    def ai_cost_evaluation_operations(profile_id: str):
        from services.ai.durable_evaluation import KIND, status
        store.profile(profile_id)
        with store.engine.connect() as connection:
            rows = connection.execute(select(m.operations).where(
                m.operations.c.kind == KIND, m.operations.c.entity_id == profile_id,
            ).order_by(m.operations.c.updated_at.desc(), m.operations.c.id.desc()).limit(50)).mappings()
            return {'profile_id': profile_id, 'operations': [status(row) for row in rows]}

    @app.post('/profiles/{profile_id}/ai-cost-plan/operations/{operation_id}/cancel')
    def cancel_queued_ai_cost_evaluation(profile_id: str, operation_id: str):
        from services.ai.durable_evaluation import owned_operation, status, DurableEvaluationError
        from workers.operations import request_cancel
        try:
            owned_operation(store, profile_id, operation_id)
            return status(request_cancel(store, operation_id))
        except DurableEvaluationError as error:
            raise HTTPException(404, {'code': error.code}) from None

    @app.post("/profiles/{profile_id}/ai-cost-plan/evaluate", status_code=202)
    def evaluate_ai_cost_plan(profile_id: str, value: AIEvaluationRequest | None = None):
        # Preserve the original action URL while moving its contract to durable
        # admission. Clients follow the returned operation ID instead of holding
        # an inference request open. No provider executes in the API process.
        return queue_ai_cost_evaluation(profile_id, value or AIEvaluationRequest(request_id=uuid4().hex))

    @app.post("/profiles/{profile_id}/ai-cost-plan/evaluations/{request_id}/cancel")
    def cancel_ai_cost_evaluation(profile_id: str, request_id: str):
        from services.ai.durable_evaluation import KIND, owned_operation, DurableEvaluationError
        from workers.operations import request_cancel
        operation_id = identity(KIND, profile_id, request_id)
        try:
            owned_operation(store, profile_id, operation_id)
        except DurableEvaluationError:
            return {'cancelled': False}
        row = request_cancel(store, operation_id)
        return {'cancelled': row['cancel_requested'], 'operation_id': operation_id, 'state': row['state']}

    @app.put("/profiles")
    def profile(value: ProfileInput, request: Request):
        payload = value.model_dump()
        payload.pop('expected_version', None)
        for optional in ('contact', 'preferences'):
            if optional not in value.model_fields_set:
                payload.pop(optional)
        if ('preferences' in payload
                and 'form_preparation_enabled' not in value.preferences.model_fields_set):
            payload['preferences'].pop('form_preparation_enabled')
        if ('preferences' in payload
                and 'application_channel_policy' not in value.preferences.model_fields_set):
            payload['preferences'].pop('application_channel_policy')
        if ('preferences' in payload
                and 'automation_switches' not in value.preferences.model_fields_set):
            payload['preferences'].pop('automation_switches')
        if 'preferences' in payload:
            for field in LEGAL_DECLARATION_FIELDS:
                if field not in value.preferences.model_fields_set:
                    payload['preferences'].pop(field)
            # The model dump omits default rules, so restore an explicit value:
            # disabled-and-empty must clear saved rules, not look like omission.
            if 'application_rules' in value.preferences.model_fields_set:
                payload['preferences']['application_rules'] = (
                    value.preferences.application_rules.model_dump())
            else:
                payload['preferences'].pop('application_rules', None)
        if ('preferences' in payload
                and 'source_submission_policy'
                not in value.preferences.model_fields_set):
            payload['preferences'].pop('source_submission_policy')
        ordinary_additions = []
        if 'preferences' in payload:
            from services.answers.question_sensitivity import (
                can_mark_question_ordinary_from_screen,
                provenanced_reviewed_ordinary_questions,
            )
            preferences = payload['preferences']
            preferences.pop('reviewed_ordinary_question_proofs', None)
            if 'reviewed_ordinary_question_proofs' in value.preferences.model_fields_set:
                # Provenance is server-owned, even during a screen action.
                raise HTTPException(403, {'code': 'OWNER_SCREEN_PROOF_READ_ONLY'})
            if 'reviewed_ordinary_questions' in value.preferences.model_fields_set:
                desired = value.preferences.reviewed_ordinary_questions
                try:
                    existing_profile = store.profile(value.id)
                except NoResultFound:
                    existing_profile = None
                effective = provenanced_reviewed_ordinary_questions(existing_profile)
                if desired != effective:
                    require_owner_screen_action(request, 'mark-question-ordinary')
                    if not all(map(can_mark_question_ordinary_from_screen, desired)):
                        raise HTTPException(422, {
                            'code': 'ANSWER_QUESTION_CANNOT_BE_MARKED_ORDINARY',
                        })
                    preferences['reviewed_ordinary_questions'] = desired
                    ordinary_additions = [q for q in desired if q not in effective]
                else:
                    # Echoing the visible list must preserve inactive legacy entries.
                    preferences.pop('reviewed_ordinary_questions', None)
        incoming_preferences = payload.get('preferences')
        incoming_switches = (
            incoming_preferences.get('automation_switches')
            if isinstance(incoming_preferences, dict) else None
        )
        if (isinstance(incoming_switches, dict)
                and incoming_switches.get('auto_submit_enabled') is True):
            try:
                existing = store.profile(value.id)
            except NoResultFound:
                existing = None
            existing_enabled = bool(
                existing and (
                    ((existing.get('preferences') or {}).get('automation_switches') or {})
                    .get('auto_submit_enabled') is True
                )
            )
            if not existing_enabled:
                raise HTTPException(409, {
                    'code': 'AUTO_SUBMIT_REQUIRES_EXPLICIT_SWITCH_SAVE',
                })
        try:
            version = store.save_profile(
                payload, expected_version=value.expected_version,
                require_expected_version=True,
                owner_screen_ordinary_questions=ordinary_additions,
            )
        except ProfileVersionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"id": value.id, "version": version}

    @app.get("/profiles/{profile_id}/resumes")
    def profile_resumes(profile_id: str):
        return {"resumes": list_resumes(store, profile_id)}

    async def store_profile_document(profile_id: str, request: Request, document_kind: str,
                                     series_header: str, label_header: str):
        store.profile(profile_id)
        filename = unquote(request.headers.get("x-filename", ""))
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        length = request.headers.get("content-length")
        if length is not None and (not length.isdecimal() or int(length) > MAX_UPLOAD_BYTES):
            raise HTTPException(413, "Resume upload exceeds the 10 MiB limit")
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "Resume upload exceeds the 10 MiB limit")
            content.extend(chunk)
        try:
            return save_resume(store, output_dir, profile_id, filename, media_type, bytes(content),
                               series_id=request.headers.get(series_header) or None,
                               label=unquote(request.headers.get(label_header, '')) or None,
                               document_kind=document_kind)
        except UploadIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/profiles/{profile_id}/resumes", status_code=201)
    async def profile_resume_upload(profile_id: str, request: Request):
        return await store_profile_document(profile_id, request, 'BASE_RESUME', 'x-resume-series', 'x-resume-label')

    @app.get('/profiles/{profile_id}/document-library')
    def profile_document_library(profile_id: str, include_archived: bool = Query(default=False)):
        from services.documents.library import document_library
        from apps.api.document_archive import document_archive_metadata
        result = document_library(store, profile_id)
        for row in result['uploaded']:
            row.update(document_archive_metadata(store, profile_id, None, row['revision_id']))
        for row in result['generated']:
            row.update(document_archive_metadata(store, profile_id, row['application_id'], row['id']))
        if not include_archived:
            result['uploaded'] = [row for row in result['uploaded'] if not row['archived']]
            result['generated'] = [row for row in result['generated'] if not row['archived']]
        return result

    @app.post('/profiles/{profile_id}/document-library', status_code=201)
    async def profile_document_upload(profile_id: str, request: Request):
        return await store_profile_document(profile_id, request, request.headers.get('x-document-kind', ''),
                                            'x-document-series', 'x-document-label')

    @app.get('/profiles/{profile_id}/document-library/{revision_id}')
    def profile_document_download(profile_id: str, revision_id: str):
        from services.documents.library import read_library_document
        try:
            record, data = read_library_document(store, output_dir, profile_id, revision_id)
        except UploadIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(data, media_type='application/octet-stream', headers={
            'Content-Disposition':f'attachment; filename="document-{revision_id[:12]}.{record["format"]}"'})

    @app.get("/profiles/{profile_id}/resumes/{resume_id}")
    def profile_resume_download(profile_id: str, resume_id: str):
        try:
            record, data = read_resume(store, output_dir, profile_id, resume_id)
        except UploadIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(data, media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="base-resume-{record["id"][:12]}.{record["format"]}"'})

    @app.post('/profiles/{profile_id}/resumes/{resume_id}/extract', status_code=202)
    def profile_resume_extract(profile_id: str, resume_id: str, value: ResumeExtractionQueueInput | None = None):
        # Original clients now receive durable admission, never parser work bound
        # to the request lifetime. Explicit intent IDs make lost replies replayable.
        return profile_resume_extract_queued(profile_id, resume_id,
            value or ResumeExtractionQueueInput(request_id=uuid4().hex))

    @app.post('/profiles/{profile_id}/resumes/{resume_id}/extract/queued', status_code=202)
    def profile_resume_extract_queued(profile_id: str, resume_id: str, value: ResumeExtractionQueueInput):
        try:
            record, _ = read_resume(store, output_dir, profile_id, resume_id)
        except NoResultFound:
            raise HTTPException(404, "Resume not found") from None
        except UploadIntegrityError as error:
            raise HTTPException(409, str(error)) from None
        try:
            return queue_durable_extraction(store, profile_id, record, value.request_id)
        except DurableExtractionError as error:
            status = 409 if error.code.endswith("CONFLICT") else 422
            raise HTTPException(status, {"code": error.code}) from None

    def durable_resume_extraction_read(profile_id: str, resume_id: str, operation_id=None):
        try:
            return read_durable_extraction(store, output_dir, profile_id, resume_id, operation_id)
        except DurableExtractionError as error:
            status = 404 if error.code == "RESUME_EXTRACTION_NOT_FOUND" else 409
            raise HTTPException(status, {"code": error.code}) from None

    @app.get('/profiles/{profile_id}/resumes/{resume_id}/extract/queued')
    def profile_resume_extract_latest(profile_id: str, resume_id: str):
        return durable_resume_extraction_read(profile_id, resume_id)

    @app.get('/profiles/{profile_id}/resumes/{resume_id}/extract/queued/{operation_id}')
    def profile_resume_extract_result(profile_id: str, resume_id: str, operation_id: str):
        return durable_resume_extraction_read(profile_id, resume_id, operation_id)

    @app.post('/profiles/{profile_id}/resumes/{resume_id}/extract/cancel')
    def profile_resume_extract_cancel(profile_id: str, resume_id: str):
        if not any(resume['id'] == resume_id for resume in list_resumes(store, profile_id)):
            raise HTTPException(404, "Resume not found")
        with store.engine.connect() as connection:
            active_operations = list(connection.execute(select(
                m.operations.c.id, m.operations.c.cancel_requested,
            ).where(
                m.operations.c.kind.in_(("RESUME_EXTRACT", DURABLE_RESUME_EXTRACT_KIND)),
                m.operations.c.entity_id == resume_id,
                m.operations.c.state.in_(("QUEUED", "RUNNING")),
            )).mappings())
        durable_cancelled = False
        for operation in active_operations:
            if operation["cancel_requested"]:
                durable_cancelled = True
                continue
            result = request_cancel(store, operation["id"])
            durable_cancelled = durable_cancelled or bool(result.get("cancel_requested"))
        return {"cancelled": durable_cancelled}

    @app.post("/discovery", status_code=202)
    def discovery(value: DiscoveryInput):
        if operation_mode != "FIXTURE":
            raise HTTPException(409, "Fictional discovery is available only in verification mode")
        profile = store.profile(value.profile_id)
        require_profile_automation_switch(profile, "discovery_enabled")
        params = {"profile_version": profile["version"], "request_id": value.request_id}
        bounded_collection = value.max_pages is not None
        if bounded_collection != (value.source_id is not None):
            raise HTTPException(422, "A source and bounded collection controls must be supplied together")
        if bounded_collection and (value.query is not None or value.filters is not None):
            raise HTTPException(422, "Source collection cannot ignore query or filter descriptors")
        source = None
        saved_search = None
        if value.source_id is not None:
            with store.engine.connect() as connection:
                source = connection.execute(select(m.job_sources).where(
                    m.job_sources.c.id == value.source_id)).mappings().one_or_none()
            if source is None:
                raise HTTPException(404, "Source not found")
            params.update({
                "source_id": value.source_id,
                "max_pages": value.max_pages,
                "collection_contract": value.collection_contract.model_dump(mode="json"),
            })
        if value.search_profile_id:
            if value.source_id is not None:
                from services.discovery.browser_diagnostic import (
                    BrowserDiagnosticError, validate_saved_search_for_source,
                )
                try:
                    with store.engine.connect() as connection:
                        saved_search = validate_saved_search_for_source(
                            connection,
                            profile_id=value.profile_id,
                            source_id=value.source_id,
                            search_profile_id=value.search_profile_id,
                        )
                except BrowserDiagnosticError as exc:
                    raise HTTPException(exc.status_code, exc.code) from exc
            else:
                try:
                    get_fixture_search_profile(store, value.search_profile_id, value.profile_id)
                except FixtureSearchUnavailable as exc:
                    raise HTTPException(exc.status_code, str(exc)) from exc
            if value.query is not None or value.filters is not None:
                raise HTTPException(409, "Edit the selected saved search instead of supplying separate query or filter descriptors")
            params["search_profile_id"] = value.search_profile_id
        if source is not None:
            from services.discovery.browser_diagnostic import (
                BrowserDiagnosticError, bind_browser_collection_admission,
            )
            try:
                binding = bind_browser_collection_admission(
                    profile=profile,
                    source=dict(source),
                    max_pages=value.max_pages,
                    collection_contract=params["collection_contract"],
                    search_profile=saved_search,
                    source_registry=source_registry,
                )
            except BrowserDiagnosticError as exc:
                raise HTTPException(exc.status_code, exc.code) from exc
            if binding is not None:
                params["browser_admission_binding"] = binding
        if value.query is not None:
            params["query"] = value.query
        if value.filters is not None:
            params["filters"] = value.filters
        return queued("DISCOVER", value.profile_id, params)

    @app.post("/matches", status_code=202)
    def matches(value: DiscoveryBaseInput):
        # Share the profile lock with Pipeline PREPARE admission. Replay an
        # acknowledged or lost request without resetting its durable state,
        # even when the profile has subsequently changed.
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            statement = select(m.profiles.c.version).where(m.profiles.c.id == value.profile_id)
            if connection.dialect.name == "postgresql":
                statement = statement.with_for_update()
            version = connection.execute(statement).scalar_one_or_none()
            if version is None:
                raise HTTPException(404, {"code": "PIPELINE_PROFILE_NOT_FOUND"})
            if value.request_id:
                previous = connection.execute(select(m.operations).where(
                    m.operations.c.entity_id == value.profile_id,
                    m.operations.c.kind == "DISCOVER",
                    m.operations.c.params["rescore_only"].as_boolean() == True,
                    m.operations.c.params["request_id"].as_string() == value.request_id,
                )).mappings().first()
                if previous:
                    return {"operation_id": previous["id"], "state": previous["state"]}
            if connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER", m.operations.c.entity_id == value.profile_id,
                m.operations.c.state.in_(["QUEUED", "RUNNING"]),
                m.operations.c.params["rescore_only"].as_boolean() == True,
            ).limit(1)).scalar_one_or_none():
                raise HTTPException(409, {"code": "PROFILE_SCORING_IN_PROGRESS"})
            if connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "PREPARE", m.operations.c.entity_id == value.profile_id,
                m.operations.c.state.in_(["QUEUED", "RUNNING"]),
            ).limit(1)).scalar_one_or_none():
                raise HTTPException(409, {"code": "PROFILE_PREPARATION_IN_PROGRESS"})
            return queued("DISCOVER", value.profile_id, {
                "profile_version": version, "rescore_only": True, "request_id": value.request_id,
            }, connection=connection)

    @app.post("/companies/discovery", status_code=202)
    def company_discovery(value: CompanyDiscoveryInput):
        try:
            profile = store.profile(value.profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        require_profile_automation_switch(
            profile, "company_discovery_enabled",
        )
        candidate = value.model_dump(exclude={"reason", "profile_id", "request_id"})
        try:
            return queue_company_discovery(store, candidate, value.reason, value.profile_id, public=operation_mode == "PERSONAL", request_id=value.request_id)
        except (ValueError, PublicFetchError) as exc:
            code = str(exc)
            raise HTTPException(409 if code == 'COMPANY_DISCOVERY_REQUEST_CONFLICT' else 422, code) from exc

    @app.get("/companies")
    def company_catalog(
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0, le=1_000_000),
    ):
        return {
            "companies": list_company_catalog(store, query=q, limit=limit, offset=offset),
            "limit": limit,
            "offset": offset,
        }

    @app.get("/company-sources/view")
    def company_source_view(
        profile_id: str | None = Query(default=None, min_length=1, max_length=128),
        limit: int | None = Query(default=None, ge=1, le=100),
        cursor: str | None = Query(default=None, min_length=1, max_length=512),
    ):
        """List company sources, bounded even when cursor pagination is omitted.

        Legacy callers that omit both limit and cursor keep the original
        {company_sources: [...]} body while the result fits in one 100-row page;
        once truncated, the response carries explicit total_count/limit/has_more/
        next_cursor fields so remaining sources stay reachable.
        """
        from services.company_discovery.company_context import list_company_contexts_page
        paginated = limit is not None or cursor is not None
        scope = _company_sources_pagination_scope(profile_id)
        if not paginated:
            page_size = COMPANY_SOURCE_LEGACY_PAGE_SIZE
            offset = 0
            page = list_company_source_view_page(store, profile_id, limit=page_size, offset=offset)
            rows = page["company_sources"]
            total_count = page["total_count"]
            legacy_truncated = total_count > len(rows)
        else:
            page_size = 40 if limit is None else limit
            offset = _decode_company_sources_cursor(cursor, scope) if cursor is not None else 0
            page = list_company_source_view_page(store, profile_id, limit=page_size, offset=offset)
            rows = page["company_sources"]
            total_count = page["total_count"]
            if cursor is not None and (total_count == 0 or offset >= total_count):
                raise HTTPException(
                    409,
                    "Company sources pagination cursor points past available results; refresh the listing",
                )
            legacy_truncated = False
        if operation_mode == "FIXTURE" and profile_id:
            from apps.api.fixture_company_monitoring_view import fixture_company_monitoring_view
            for row in rows:
                overlay = fixture_company_monitoring_view(store, mock_origin, profile_id, row)
                if overlay is not None:
                    row.update(overlay)
        for row in rows:
            # Bounded history: the newest versions only; truncation is explicit.
            contexts, truncated = list_company_contexts_page(
                store, row["id"], limit=COMPANY_CONTEXT_VIEW_LIMIT)
            row["company_contexts"] = contexts
            row["company_contexts_truncated"] = truncated
        if not paginated and not legacy_truncated:
            return {"company_sources": rows}
        has_more = (offset + len(rows)) < total_count
        next_cursor = _encode_company_sources_cursor(scope, offset + len(rows)) if (has_more and rows) else None
        return {
            "company_sources": rows,
            "total_count": total_count,
            "limit": page_size,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    @app.post("/company-sources/{source_id}/contexts", status_code=201)
    def company_context_save(source_id: str, value: CompanyContextInput):
        from services.company_discovery.company_context import save_company_context
        try:
            return save_company_context(store, source_id, **value.model_dump())
        except ValueError as exc:
            code = str(exc)
            status = 404 if code == "COMPANY_CONTEXT_SOURCE_NOT_FOUND" else (
                409 if code == "COMPANY_CONTEXT_REQUEST_CONFLICT" else 422)
            raise HTTPException(status, code) from exc

    @app.post("/company-sources/{source_id}/contexts/{context_id}/review")
    def company_context_review(source_id: str, context_id: str,
                               value: CompanyContextReviewInput):
        from services.company_discovery.company_context import review_company_context
        try:
            return review_company_context(store, context_id, company_source_id=source_id,
                                          **value.model_dump())
        except ValueError as exc:
            code = str(exc)
            status = 404 if code == "COMPANY_CONTEXT_NOT_FOUND" else (
                409 if code in {"COMPANY_CONTEXT_SOURCE_UNVERIFIED",
                                "COMPANY_CONTEXT_CONTENT_CHANGED"} else 422)
            raise HTTPException(status, code) from exc

    @app.get('/company-discovery/requests')
    def discovery_requests(request: Request,
                           profile_id: str | None = Query(default=None, min_length=1, max_length=128)):
        from services.company_discovery.requests import list_discovery_requests
        header_profile_id = request.headers.get('X-Profile-ID')
        if header_profile_id is not None and (
                not header_profile_id or len(header_profile_id) > 128):
            raise HTTPException(404, 'Company discovery requests not found')
        if profile_id is not None and header_profile_id is not None and profile_id != header_profile_id:
            raise HTTPException(404, 'Company discovery requests not found')
        selected_profile_id = profile_id or header_profile_id
        if selected_profile_id is None:
            # Keep older single-profile local clients compatible. An ambiguous
            # unscoped read returns no applicant data.
            with store.engine.connect() as connection:
                profile_ids = connection.execute(select(m.profiles.c.id).order_by(
                    m.profiles.c.id).limit(2)).scalars().all()
            if len(profile_ids) != 1:
                return {'requests': [], 'limit': 100}
            selected_profile_id = profile_ids[0]
        with store.engine.connect() as connection:
            exists = connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == selected_profile_id)).scalar_one_or_none()
        if exists is None:
            raise HTTPException(404, 'Company discovery requests not found')
        return {'requests': list_discovery_requests(store, profile_id=selected_profile_id), 'limit': 100}

    def review_request_action(function, request_id, /, **values):
        if operation_mode != 'PERSONAL':
            raise HTTPException(409, 'Company website review requires a personal workspace')
        try:
            return function(store, request_id, **values)
        except (ValueError, PublicFetchError) as exc:
            code = str(exc)
            not_found = {'DISCOVERY_REQUEST_NOT_FOUND', 'COMPANY_SOURCE_NOT_FOUND',
                         'MONITOR_REDISCOVERY_SOURCE_OUT_OF_SCOPE'}
            raise HTTPException(404 if code in not_found else 409, code) from exc

    @app.post('/company-discovery/requests/{request_id}/review', status_code=202)
    def review_discovery_request(request_id: str, value: DiscoveryRequestReviewInput):
        from services.company_discovery.requests import approve_discovery_request
        if operation_mode != 'PERSONAL':
            raise HTTPException(409, 'Company website review requires a personal workspace')
        if value.confirm_company_identity and not value.confirmed_company_name:
            raise HTTPException(409, 'DISCOVERY_IDENTITY_NAME_CONFIRMATION_REQUIRED')
        with store.engine.connect() as connection:
            request_profile = connection.execute(select(
                m.company_discovery_requests.c.profile_id,
            ).where(
                m.company_discovery_requests.c.id == request_id,
            )).one_or_none()
        if request_profile is None:
            raise HTTPException(404, {"code": "DISCOVERY_REQUEST_NOT_FOUND"})
        profile_id = request_profile[0]
        if not profile_id:
            raise HTTPException(409, {
                "code": "AUTOMATION_COMPANY_DISCOVERY_PROFILE_REQUIRED",
            })
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        require_profile_automation_switch(profile, "company_discovery_enabled")
        return review_request_action(approve_discovery_request, request_id, **value.model_dump())

    @app.post('/company-discovery/requests/{request_id}/dismiss')
    def dismiss_discovery_request(request_id: str, value: DiscoveryRequestRevisionInput):
        from services.company_discovery.requests import dismiss_discovery_request
        return review_request_action(dismiss_discovery_request, request_id, **value.model_dump())

    def update_source_control(function, source_id, **value):
        try:
            return function(store, source_id, **value)
        except ValueError as exc:
            if str(exc) == "COMPANY_SOURCE_NOT_FOUND":
                raise HTTPException(404, "Company source not found") from exc
            raise

    @app.post("/company-sources/priority/recompute")
    def company_source_priority_recompute(value: CompanySourcePriorityRecomputeInput):
        from services.company_discovery.source_priority import recompute_source_priorities
        try:
            return {"results": recompute_source_priorities(store, value.profile_id)}
        except (NoResultFound, LookupError, KeyError) as exc:
            raise HTTPException(404, "Profile not found") from exc

    @app.put("/company-sources/{source_id}/pin")
    def company_source_pin(source_id: str, value: CompanySourcePinInput):
        return update_source_control(set_company_source_pin, source_id, pinned=value.pinned)

    @app.put("/company-sources/{source_id}/enabled")
    def company_source_enabled(source_id: str, value: CompanySourceEnabledInput):
        return update_source_control(set_company_source_enabled, source_id, enabled=value.enabled)

    @app.get("/company-sources")
    def company_sources(
        company_id: str | None = Query(default=None, min_length=1, max_length=128),
        limit: int | None = Query(default=None, ge=1, le=100),
        cursor: str | None = Query(default=None, min_length=1, max_length=512),
    ):
        """List company sources from the registry, bounded even when pagination is omitted.

        Legacy callers that omit both limit and cursor keep the original
        {company_sources: [...]} body while the result fits in one 100-row page;
        once truncated, the response carries explicit total_count/limit/has_more/
        next_cursor fields so remaining sources stay reachable.
        """
        paginated = limit is not None or cursor is not None
        scope = _company_sources_registry_pagination_scope(company_id)
        if not paginated:
            page_size = COMPANY_SOURCE_LEGACY_PAGE_SIZE
            offset = 0
            page = list_company_job_sources_page(store, company_id, limit=page_size, offset=offset)
            rows = page["company_sources"]
            total_count = page["total_count"]
            legacy_truncated = total_count > len(rows)
        else:
            page_size = 40 if limit is None else limit
            offset = _decode_company_sources_cursor(cursor, scope) if cursor is not None else 0
            page = list_company_job_sources_page(store, company_id, limit=page_size, offset=offset)
            rows = page["company_sources"]
            total_count = page["total_count"]
            if cursor is not None and (total_count == 0 or offset >= total_count):
                raise HTTPException(
                    409,
                    "Company sources pagination cursor points past available results; refresh the listing",
                )
            legacy_truncated = False
        if not paginated and not legacy_truncated:
            return {"company_sources": rows}
        has_more = (offset + len(rows)) < total_count
        next_cursor = _encode_company_sources_cursor(scope, offset + len(rows)) if (has_more and rows) else None
        return {
            "company_sources": rows,
            "total_count": total_count,
            "limit": page_size,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    @app.put('/company-sources/{source_id}/monitoring')
    def company_source_monitoring(source_id: str, value: CompanyMonitoringInput):
        from services.company_discovery.monitoring import configure_monitoring
        return review_request_action(configure_monitoring, source_id,
            **value.model_dump(exclude_unset=True, exclude={"source_version"}),
            expected_source_version=value.source_version)

    @app.post('/company-sources/{source_id}/refresh', status_code=202)
    def company_source_refresh(source_id: str, value: CompanyRefreshInput):
        from services.company_discovery.monitoring import queue_refresh
        if operation_mode == 'PERSONAL':
            require_company_discovery_profile(store, value.profile_id)
        return review_request_action(queue_refresh, source_id, profile_id=value.profile_id)

    @app.post('/company-sources/{source_id}/rediscover', status_code=202)
    def company_source_rediscover(source_id: str, value: CompanyRediscoveryInput):
        from services.company_discovery.monitoring import queue_rediscovery
        if operation_mode == 'PERSONAL':
            require_company_discovery_profile(store, value.profile_id)
        return review_request_action(queue_rediscovery, source_id, profile_id=value.profile_id,
            expected_source_version=value.source_version, monitoring_revision=value.monitoring_revision,
            request_id=value.request_id)

    @app.post('/company-sources/{source_id}/verify', status_code=202)
    def company_source_verify(source_id: str, value: CompanyVerifyInput):
        from services.company_discovery.monitoring import queue_verify
        if operation_mode == 'PERSONAL':
            require_company_discovery_profile(store, value.profile_id)
        response = review_request_action(queue_verify, source_id, profile_id=value.profile_id,
            expected_source_version=value.source_version, monitoring_revision=value.monitoring_revision,
            request_id=value.request_id)
        return {**response, 'profile_id': value.profile_id}

    @app.get('/profiles/{profile_id}/company-sources/{source_id}/verifications/{request_id}')
    def company_source_verify_status(profile_id: str, source_id: str, request_id: str):
        from services.company_discovery.monitoring import read_verify_status
        if operation_mode != 'PERSONAL':
            raise HTTPException(409, 'Company source verification requires a personal workspace')
        try:
            return read_verify_status(store, profile_id, source_id, request_id)
        except ValueError as exc:
            code = str(exc)
            if code == 'MONITOR_VERIFY_REQUEST_NOT_FOUND':
                raise HTTPException(404, 'Company source verification not found') from None
            raise HTTPException(409, 'Company source verification is invalid or stale') from None

    @app.put("/company-sources/{source_id}/watch")
    def company_source_watch(source_id: str, value: CompanySourceWatchInput):
        try:
            return set_company_source_watch(store, source_id, watched=value.watched)
        except ValueError as exc:
            if str(exc) == "COMPANY_SOURCE_NOT_FOUND":
                raise HTTPException(404, "Company source not found") from exc
            raise HTTPException(422, str(exc)) from exc

    @app.get("/sources")
    def sources():
        from services.company_discovery.quality import source_quality
        from services.discovery.scheduler import read_source_policy_schedule
        from services.discovery.source_timing import valid_duration_ms

        def source_health_projection(row):
            source = dict(row)
            captured_at = source.pop("last_collection_at", None)
            new_postings = source.pop("last_collection_new_postings", None)
            duplicates = source.pop("last_collection_duplicates", None)
            rejected = source.pop("last_collection_rejected", None)
            duration_ms = valid_duration_ms(source.pop("last_collection_duration_ms", None))
            # These are internal CAS/fencing fields, never part of the global
            # dashboard read model.
            operation_id = source.pop("last_collection_operation_id", None)
            operation_attempt = source.pop("last_collection_attempt", None)
            lineage_valid = ((operation_id is None and operation_attempt is None)
                             or (isinstance(operation_id, str) and bool(operation_id)
                                 and type(operation_attempt) is int and operation_attempt > 0))
            time_valid = False
            if isinstance(captured_at, str):
                try:
                    parsed_at = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
                    time_valid = parsed_at.tzinfo is not None and parsed_at.utcoffset() is not None
                except ValueError:
                    pass
            snapshot = None
            if (time_valid and lineage_valid
                    and all(type(value) is int and value >= 0
                            for value in (new_postings, duplicates, rejected))):
                snapshot = {
                    "captured_at": captured_at,
                    "new_postings": new_postings,
                    "duplicates": duplicates,
                    "rejected": rejected,
                    "partial": rejected > 0,
                    "duration_ms": duration_ms,
                    "scope": "OBSERVED_BATCH",
                }
            return {**source, "collection_snapshot": snapshot}

        with store.engine.connect() as connection:
            source_rows = [dict(row) for row in connection.execute(
                select(m.job_sources).order_by(m.job_sources.c.name)).mappings()]
            rows = []
            for row in source_rows:
                projected = source_health_projection(row)
                projected["quality"] = source_quality(connection, configured_source_id=row["id"])
                rows.append(projected)
        try:
            schedule = read_source_policy_schedule(store, source_rows)
        except SQLAlchemyError:
            # An unavailable readback cannot certify schedule eligibility.
            schedule = {"sources": []}
        schedules = {
            item["source_id"]: {"state": item["state"], "eligible_after": item["eligible_after"]}
            for item in schedule["sources"]
        }
        for row in rows:
            row["source_policy_schedule"] = schedules.get(row["id"])
        return {"sources": rows}

    @app.get("/search-profiles")
    def search_profiles(profile_id: str | None = None):
        return {"search_profiles": list_search_profiles(store, profile_id)}

    @app.get("/search-skills")
    def search_skills():
        return {"skills": [{"id": identifier, "label": entry[0]}
                           for identifier, entry in SKILL_TAXONOMY.items()]}

    @app.get("/search-profiles/{search_profile_id}")
    def search_profile_read(search_profile_id: str):
        return get_search_profile(store, search_profile_id)

    @app.delete("/search-profiles/{search_profile_id}")
    def search_profile_delete(search_profile_id: str, profile_id: str = Query(..., min_length=1, max_length=128)):
        from services.discovery.search_profiles import delete_search_profile
        result = delete_search_profile(store, search_profile_id, profile_id)
        if not result["deleted"]:
            raise HTTPException(404, "Search profile not found")
        return result

    @app.put("/search-profiles")
    def search_profile_save(value: SearchProfileInput):
        try:
            # Keep omitted fields omitted: saved-search cadence updates are partial,
            # and must not reset a profile's existing filters or scheduler settings.
            return {"id": save_search_profile(store, value.model_dump(exclude_unset=True))}
        except ValueError as error:
            if str(error) == "Search profile belongs to a different career profile":
                raise HTTPException(409, str(error)) from error
            raise HTTPException(422, str(error)) from error

    @app.get("/profiles/{profile_id}/settings/export")
    def profile_settings_export(profile_id: str):
        from services.settings_transfer import export_settings
        try:
            return export_settings(store, profile_id)
        except ValueError as error:
            if str(error) == "Career profile does not exist":
                raise HTTPException(404, "Career profile not found") from None
            raise HTTPException(422, "Settings export is unavailable") from None

    async def bounded_settings_document(request: Request):
        limit = 1024 * 1024
        length = request.headers.get("content-length")
        if length is not None and (not length.isdecimal() or int(length) > limit):
            raise HTTPException(413, "Settings document exceeds the 1 MiB limit")
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > limit:
                raise HTTPException(413, "Settings document exceeds the 1 MiB limit")
            content.extend(chunk)
        try:
            payload = json.loads(content.decode("utf-8"))
        except (ValueError, RecursionError):
            raise HTTPException(422, "Settings document is invalid or unsupported") from None
        if not isinstance(payload, dict):
            raise HTTPException(422, "Settings document is invalid or unsupported")
        return payload

    @app.post("/profiles/{profile_id}/settings/import")
    def profile_settings_import(profile_id: str, payload: dict = Depends(bounded_settings_document)):
        from services.settings_transfer import import_settings
        try:
            return import_settings(store, profile_id, payload)
        except ValueError as error:
            if str(error) == "Career profile does not exist":
                raise HTTPException(404, "Career profile not found") from None
            raise HTTPException(422, "Settings document is invalid or unsupported") from None

    @app.put("/sources")
    def source_configure(value: SourceInput):
        return {"id": configure_source(
            store, **value.model_dump(), registry=source_registry,
        )}

    @app.post("/sources/{source_id}/collect", status_code=202)
    def source_collect(source_id: str, value: DiscoveryBaseInput):
        profile = store.profile(value.profile_id)
        require_profile_automation_switch(profile, "discovery_enabled")
        with store.engine.connect() as connection:
            connection.execute(select(m.job_sources.c.id).where(m.job_sources.c.id == source_id)).one()
            saved_search = None
            if value.search_profile_id:
                saved_search = connection.execute(select(m.search_profiles).where(
                    m.search_profiles.c.id == value.search_profile_id
                )).mappings().one_or_none()
        if value.search_profile_id:
            if saved_search is None:
                raise HTTPException(404, "Saved search not found")
            if saved_search["profile_id"] != value.profile_id:
                raise HTTPException(409, "Saved search belongs to another profile")
            if not saved_search["enabled"]:
                raise HTTPException(409, "Saved search is disabled")
            if saved_search["source_ids"] and source_id not in saved_search["source_ids"]:
                raise HTTPException(409, "Saved search is not configured for this source")
        params = {"source_id": source_id, "profile_version": profile["version"], "request_id": value.request_id}
        if value.search_profile_id:
            params["search_profile_id"] = value.search_profile_id
            params["campaign_snapshot"] = {
                "id": saved_search["id"],
                "name": saved_search["name"],
                "criteria": saved_search["criteria"],
                "source_ids": saved_search["source_ids"],
                "updated_at": saved_search["updated_at"],
            }
        return queued("DISCOVER", value.profile_id, params)

    @app.post("/jobs/manual")
    def manual_job_capture(value: ManualJobCaptureInput, response: Response):
        from services.discovery.manual_capture import ManualCaptureConflict, capture_manual_job
        try:
            result = capture_manual_job(store, value.model_dump(mode="json"))
        except ManualCaptureConflict as error:
            raise HTTPException(409, str(error)) from error
        except NoResultFound:
            raise HTTPException(404, "Career profile not found") from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        response.status_code = 201 if result["created"] else 200
        return result

    @app.get("/source-candidates")
    def source_candidates(profile_id: str = Query(min_length=1, max_length=128)):
        from services.source_candidates.catalogue import list_candidates
        try:
            return list_candidates(store, profile_id)
        except NoResultFound:
            raise HTTPException(404, "Career profile not found") from None

    @app.post("/source-candidates")
    def source_candidate_capture(value: SourceCandidateCaptureInput, response: Response):
        from services.source_candidates.catalogue import SourceCandidateConflict, report_source_candidate
        try:
            result = report_source_candidate(
                store, profile_id=value.profile_id, request_id=value.request_id,
                discovery_origin=value.discovery_origin, source_url=value.source_url,
                application_url=value.application_url, observed_hops=value.observed_hops,
            )
        except NoResultFound:
            raise HTTPException(404, "Career profile not found") from None
        except SourceCandidateConflict as error:
            raise HTTPException(409, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        response.status_code = 201 if result["created"] else 200
        return result

    @app.put("/profiles/{profile_id}/source-candidates/{candidate_id}/review")
    def source_candidate_review(profile_id: str, candidate_id: str,
                                value: SourceCandidateReviewInput):
        from services.source_candidates.catalogue import SourceCandidateConflict, review_candidate
        try:
            return review_candidate(store, profile_id, candidate_id,
                                    value.state, value.site_type, value.reason, value.request_id,
                                    value.api_feed_evidence_status, value.api_feed_evidence_reference,
                                    value.api_feed_evidence_note, value.access_terms_note,
                                    value.capabilities_limits_note,
                                    value.expected_value_maintenance_note,
                                    value.integration_issue)
        except NoResultFound:
            raise HTTPException(404, "Source candidate not found") from None
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @app.get("/analytics/source-attribution")
    def source_attribution_analytics(profile_id: str = Query(min_length=1, max_length=128)):
        try:
            store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, "Profile not found") from None
        from services.analytics.source_attribution import source_attribution_analytics
        return source_attribution_analytics(store, profile_id)

    @app.get("/jobs")
    def jobs(request: Request, params: Annotated[JobsListQuery, Query()]):
        """Return bounded, scope-pinned /jobs pages.

        Continuation cursors encode an offset within the validated query scope;
        concurrent inserts, deletes, or match-score changes between page fetches
        can cause offset drift until the caller refreshes from page 1. When
        sort='application_priority', ranking runs across the top 500 candidates
        before slicing pages inside that 500-item window.
        """
        profile_id, search_profile_id, sort, limit, cursor = (
            params.profile_id, params.search_profile_id, params.sort, params.limit, params.cursor,
        )
        if sort == "application_priority" and not profile_id:
            raise HTTPException(422, "Application-priority sorting requires a career profile")
        search_profile = get_search_profile(store, search_profile_id) if search_profile_id else None
        if search_profile and search_profile["profile_id"] != profile_id:
            raise HTTPException(409, "Search profile belongs to a different career profile")
        query = JobsMembershipQuery.model_validate({
            key: getattr(params, key) for key in JobsMembershipQuery.model_fields
            if key in request.query_params
        })
        criteria = search_profile["criteria"] if search_profile else None
        evaluated_at = datetime.now(timezone.utc)
        try:
            options = resolve_jobs_membership(store, profile_id, criteria, query, at=evaluated_at)
        except LookupError:
            raise HTTPException(404, "Career profile not found") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        scope = JobsListQuery.pagination_scope(profile_id, search_profile_id, sort, query, criteria)
        max_offset = JobsListQuery.max_cursor_offset(sort)
        offset = JobsListQuery.decode_cursor(cursor, scope, max_offset=max_offset) if cursor is not None else 0
        if sort == "application_priority":
            candidates = store.jobs(
                profile_id=profile_id, sort="score", limit=500, offset=0,
                application_registry=application_registry, **options,
            )
            from apps.api.application_priority import rank_jobs_by_application_priority
            try:
                ranked = rank_jobs_by_application_priority(store, profile_id, candidates)
            except (LookupError, TypeError, ValueError):
                raise HTTPException(502, "Application-priority ranking is temporarily unavailable") from None
            if cursor is not None and offset >= len(ranked):
                raise HTTPException(409, "Jobs pagination cursor points past available results; refresh the listing")
            rows = ranked[offset:offset + limit]
            has_more_rows = offset + len(rows) < len(ranked)
            cursor_limit_reached = has_more_rows and (offset + limit > max_offset)
            next_cursor = (
                JobsListQuery.encode_cursor(scope, offset + limit)
                if has_more_rows and rows and not cursor_limit_reached
                else None
            )
        else:
            rows = store.jobs(
                profile_id=profile_id, sort=sort, limit=limit + 1, offset=offset,
                application_registry=application_registry, **options,
            )
            if cursor is not None and not rows:
                raise HTTPException(409, "Jobs pagination cursor points past available results; refresh the listing")
            has_more_rows = len(rows) > limit
            rows = rows[:limit]
            cursor_limit_reached = has_more_rows and (offset + limit > max_offset)
            next_cursor = (
                JobsListQuery.encode_cursor(scope, offset + limit)
                if has_more_rows and rows and not cursor_limit_reached
                else None
            )
        if profile_id and "row_filter" not in options and rows:
            from services.tracking.jobs import list_job_tracking
            tracking = list_job_tracking(store, profile_id, [row["id"] for row in rows])
            for row in rows:
                row["tracking"] = tracking[row["id"]]
        if rows:
            job_ids = [row["id"] for row in rows]
            with store.engine.connect() as connection:
                source_rows = connection.execute(
                    select(m.postings.c.job_id, m.postings.c.source)
                    .where(m.postings.c.job_id.in_(job_ids))
                    .distinct()
                    .order_by(m.postings.c.job_id, m.postings.c.source)
                ).all()
                raw_routes = [dict(route) for route in connection.execute(
                    select(m.routes).where(m.routes.c.job_id.in_(job_ids))
                    .order_by(m.routes.c.job_id, m.routes.c.id)
                ).mappings()]
                routes = qualify_route_authority(connection, raw_routes)
                card_routes = []
                adapter_knowledge = application_adapter_knowledge_many(
                    connection, routes, operation_mode=operation_mode,
                    registry=application_registry)
                for route, knowledge in zip(routes, adapter_knowledge):
                    card_routes.append({
                        "id": route["id"],
                        "job_id": route["job_id"],
                        "provider": route["provider"],
                        "authority": route["authority"],
                        "adapter_knowledge": {
                            "provider": knowledge.get("provider"),
                            "adapter_status": knowledge.get("adapter_status", "UNKNOWN"),
                            "external_submission_enabled": bool(
                                knowledge.get("external_submission_enabled", False)),
                        },
                    })
            sources_by_job = {}
            for job_id, source in source_rows:
                sources_by_job.setdefault(job_id, []).append(source)
            routes_by_job = {}
            for route in card_routes:
                routes_by_job.setdefault(route["job_id"], []).append(route)
            for row in rows:
                row["posting_sources"] = sources_by_job.get(row["id"], [])
                row["routes"] = routes_by_job.get(row["id"], [])
        response = {"jobs": rows, "next_cursor": next_cursor, "has_more": has_more_rows}
        if cursor_limit_reached:
            response["pagination_truncated"] = True
        if search_profile and profile_id:
            response["membership_context"] = JobsMembershipContext(
                version=2, profile_id=profile_id, search_profile_id=search_profile["id"], query=query,
            ).model_dump(exclude_unset=True)
        return response

    @app.get("/jobs/{job_id}/routes")
    def job_routes(job_id: str, profile_id: str | None = Query(default=None, min_length=1, max_length=128)):
        routes = load_job_routes(store, job_id, profile_id)
        with store.engine.connect() as connection:
            for route in routes:
                route["adapter_knowledge"] = application_adapter_knowledge(
                    connection, route["id"], operation_mode=operation_mode,
                    registry=application_registry)
        plan = plan_application_routes(routes, "ALL_DISTINCT")
        with store.engine.connect() as connection:
            postings = [dict(row) for row in connection.execute(select(m.postings).where(m.postings.c.job_id == job_id).order_by(m.postings.c.id)).mappings()]
        return {
            **project_route_plan_canonical_ats_identity(plan),
            "source_records": source_provenance_inventory(postings),
            "destination_explanation": application_destination_explanation(routes, postings),
        }

    @app.put("/profiles/{profile_id}/companies/{company_id}/preferred-application-route")
    def preferred_application_route(profile_id: str, company_id: str,
                                    value: PreferredApplicationRouteInput):
        from services.dedupe.route_trust import set_preferred_application_route
        try:
            return {"preferred_route": set_preferred_application_route(
                store, profile_id, company_id, value.route_id,
                value.preferred, value.request_id,
            )}
        except LookupError as error:
            raise HTTPException(404, str(error)) from None
        except ValueError as error:
            code = str(error)
            raise HTTPException(409 if code.endswith("CONFLICT") else 422, code) from None

    @app.post("/jobs/{job_id}/routes/{route_id}/resolve")
    def resolve_job_application_route(job_id: str, route_id: str):
        """Explicitly check one saved aggregator URL for a verified employer/ATS redirect."""
        with store.engine.connect() as connection:
            source = connection.execute(
                select(m.routes).where(m.routes.c.job_id == job_id, m.routes.c.id == route_id)
            ).mappings().first()
            if source is None:
                raise HTTPException(404, "Saved application route not found")
            source = dict(source)
            if route_authority(source) != "AGGREGATOR":
                raise HTTPException(409, "Only an aggregator route can be checked")
            domains = connection.execute(
                select(m.company_domains.c.domain).where(
                    m.company_domains.c.company_id == source["company_id"],
                    m.company_domains.c.verified.is_(True),
                ).order_by(m.company_domains.c.domain)
            ).scalars().all()
            tenants = [dict(row) for row in connection.execute(
                select(m.company_ats_tenants).where(
                    m.company_ats_tenants.c.company_id == source["company_id"]
                ).order_by(m.company_ats_tenants.c.id)
            ).mappings()]
        result = resolve_aggregator_redirect(
            source["url"], verified_domains=domains, ats_tenants=tenants,
        )
        return {"source_route_id": route_id, **result}

    @app.post("/jobs/{job_id}/routes/{route_id}/save-verified-destination")
    def save_job_application_route_destination(job_id: str, route_id: str,
                                               response: Response,
                                               body: VerifiedDestinationSaveInput | None = None):
        """Recheck and explicitly persist one verified destination as a selectable route."""
        with store.engine.connect() as connection:
            source = connection.execute(
                select(m.routes).where(m.routes.c.job_id == job_id, m.routes.c.id == route_id)
            ).mappings().first()
            if source is None:
                raise HTTPException(404, "Saved application route not found")
            source = dict(source)
            if route_authority(source) != "AGGREGATOR":
                raise HTTPException(409, "Only an aggregator route can be checked")
            if body is not None:
                from services.company_discovery.verified_route_intents import (
                    validate_verified_route_save_scope,
                )
                try:
                    validate_verified_route_save_scope(
                        connection, store, profile_id=body.profile_id,
                        profile_version=body.expected_profile_version,
                        job_id=job_id, source_route_id=route_id,
                    )
                except ValueError as error:
                    raise HTTPException(409, str(error)) from None
            domains = connection.execute(
                select(m.company_domains.c.domain).where(
                    m.company_domains.c.company_id == source["company_id"],
                    m.company_domains.c.verified.is_(True),
                ).order_by(m.company_domains.c.domain)
            ).scalars().all()
            tenants = [dict(row) for row in connection.execute(
                select(m.company_ats_tenants).where(
                    m.company_ats_tenants.c.company_id == source["company_id"]
                ).order_by(m.company_ats_tenants.c.id)
            ).mappings()]
        result = resolve_aggregator_redirect(
            source["url"], verified_domains=domains, ats_tenants=tenants,
        )
        try:
            discovery_intent = None
            with store.engine.begin() as connection:
                if body is not None and connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                discovery_eligible = False
                if body is not None:
                    from services.company_discovery.verified_route_intents import (
                        validate_verified_route_save_scope,
                    )
                    discovery_eligible = validate_verified_route_save_scope(
                        connection, store, profile_id=body.profile_id,
                        profile_version=body.expected_profile_version,
                        job_id=job_id, source_route_id=route_id, lock=True,
                    )
                current = connection.execute(
                    select(m.routes).where(
                        m.routes.c.job_id == job_id, m.routes.c.id == route_id,
                    )
                ).mappings().first()
                if (current is None or current["company_id"] != source["company_id"]
                        or current["url"] != source["url"]
                        or route_authority(dict(current)) != "AGGREGATOR"):
                    raise HTTPException(409, "APPLICATION_ROUTE_CHANGED")
                saved = save_verified_redirect_destination(connection, dict(current), result)
                if (body is not None and discovery_eligible
                        and result.get("status") == "RESOLVED_ATS_ROUTE"):
                    from services.company_discovery.verified_route_intents import (
                        create_verified_route_discovery_intent,
                    )
                    discovery_intent = create_verified_route_discovery_intent(
                        connection, store,
                        profile_id=body.profile_id,
                        profile_version=body.expected_profile_version,
                        job_id=job_id,
                        source_route_id=route_id,
                        destination_route_id=saved["route_id"],
                        resolver_result=result,
                        request_id=body.request_id,
                    )
                if saved["created"]:
                    store._audit(connection, job_id, "APPLICATION_ROUTE_DESTINATION_SAVED", {
                        "source_route_id": route_id,
                        "destination_route_id": saved["route_id"],
                        "provider": result.get("provider") or "employer",
                        "tenant": result.get("tenant") or "",
                    })
        except ValueError as error:
            code = str(error)
            status = (409 if code == "ROUTE_DESTINATION_NOT_VERIFIED"
                      or code.startswith("VERIFIED_ROUTE_DISCOVERY_") else 422)
            raise HTTPException(status, code) from None
        saved_route = next(
            route for route in load_job_routes(store, job_id)
            if route["id"] == saved["route_id"]
        )
        response.status_code = 201 if saved["created"] else 200
        return {
            "source_route_id": route_id,
            "status": result["status"],
            "created": saved["created"],
            "route": saved_route,
            "verified_route_discovery_intent": discovery_intent,
        }

    @app.get("/jobs/{job_id}")
    def job(job_id: str, profile_id: str | None = None):
        result = store.job(job_id, profile_id)
        attributes = result.get("attributes")
        if isinstance(attributes, dict) and "approved_company_context" in attributes:
            attributes = dict(attributes)
            attributes.pop("approved_company_context", None)
            result["attributes"] = attributes
        result["routes"] = load_job_routes(store, job_id, profile_id)
        result['alignment_fingerprint'] = target_fingerprint(result)
        from services.documents.cover_letter_preview import (
            cover_letter_preview_fingerprint_for_store,
        )
        from services.documents.errors import PreparationError
        try:
            result["cover_letter_preview_fingerprint"] = (
                cover_letter_preview_fingerprint_for_store(store, result, profile_id)
            )
        except PreparationError as error:
            raise HTTPException(422, {"code": error.code}) from None
        if profile_id:
            from services.tracking.jobs import read_job_tracking
            result["tracking"] = read_job_tracking(store, profile_id, job_id)
            application = store.job_application_summary(profile_id, job_id)
            result["application"] = application
            applications = store.job_application_summaries(profile_id, job_id)
            if application:
                from services.tracking.applications import list_application_tracking
                tracking = list_application_tracking(
                    store, profile_id, [application["id"]],
                )[application["id"]]
                application["pipeline_status"] = tracking["status"]
                application["pipeline_attribution"] = tracking["attribution"]
            if applications:
                from services.tracking.applications import list_application_tracking
                tracking = list_application_tracking(
                    store, profile_id, [row["id"] for row in applications],
                )
                for row in applications:
                    row["pipeline_status"] = tracking[row["id"]]["status"]
                    row["pipeline_attribution"] = tracking[row["id"]]["attribution"]
            result["applications"] = applications
        result["routes"] = [
            project_route_canonical_ats_identity(route)
            for route in result["routes"]
        ]
        match = result.get("match")
        if isinstance(match, dict):
            from services.matching.explainable_breakdown import (
                build_saved_match_breakdown,
            )
            try:
                result["match_explanation"] = build_saved_match_breakdown(
                    match.get("score"), match.get("components"),
                )
            except (TypeError, ValueError):
                # A malformed saved score cannot be projected without inventing
                # evidence. Keep the job read intact and omit the additive view.
                result["match_explanation"] = None
        return result

    class ResumeAlignmentPreviewInput(BaseModel):
        model_config = ConfigDict(strict=True, extra='forbid')
        expected_profile_version: str = Field(min_length=64, max_length=64, pattern=r'^[0-9a-f]{64}$')
        expected_job_fingerprint: str = Field(min_length=64, max_length=64, pattern=r'^[0-9a-f]{64}$')
        selected_fact_ids: list[Annotated[str, Field(strict=True, min_length=1, max_length=128)]] | None = Field(default=None, max_length=1000)

    @app.post('/profiles/{profile_id}/jobs/{job_id}/resume-alignment-preview')
    def resume_alignment_preview(profile_id: str, job_id: str, value: ResumeAlignmentPreviewInput):
        profile = store.profile(profile_id)
        if profile['version'] != value.expected_profile_version:
            raise HTTPException(409, 'Profile changed; reload approved facts before previewing')
        job = store.job(job_id)
        if job['id'] != job_id:
            raise HTTPException(404, 'Saved target job not found')
        try:
            return build_alignment_preview(profile, job, value.expected_profile_version,
                                           value.expected_job_fingerprint, value.selected_fact_ids)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @app.get("/profiles/{profile_id}/jobs/{job_id}/tracking")
    def job_tracking_read(profile_id: str, job_id: str):
        from services.tracking.jobs import read_job_tracking
        return read_job_tracking(store, profile_id, job_id)

    @app.put("/profiles/{profile_id}/jobs/{job_id}/tracking/disposition")
    def job_disposition_update(profile_id: str, job_id: str, value: JobDispositionInput):
        from services.tracking.jobs import set_job_disposition
        return set_job_disposition(store, profile_id, job_id, value.disposition, value.request_id)

    @app.post("/profiles/{profile_id}/jobs/{job_id}/tracking/notes", status_code=201)
    def job_note_create(profile_id: str, job_id: str, value: JobNoteInput):
        from services.tracking.jobs import add_job_note
        return add_job_note(store, profile_id, job_id, value.text, value.request_id)

    @app.get("/profiles/{profile_id}/companies/{company_id}/tracking")
    def company_tracking_read(profile_id: str, company_id: str):
        from services.tracking.companies import read_company_tracking
        try:
            return read_company_tracking(store, profile_id, company_id)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None

    @app.post("/profiles/{profile_id}/companies/{company_id}/tracking/notes", status_code=201)
    def company_note_create(profile_id: str, company_id: str, value: CompanyNoteInput):
        from services.tracking.companies import add_company_note
        try:
            return add_company_note(store, profile_id, company_id, value.text, value.request_id)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None
        except ValueError as error:
            status = 409 if "already used for different content" in str(error) else 422
            raise HTTPException(status, str(error)) from None

    @app.get("/profiles/{profile_id}/advisor/company-report")
    def advisor_company_report_read(
            profile_id: str,
            start_date: date = Query(...),
            end_date: date = Query(...)):
        from services.tracking.advisor_company_report import advisor_company_report
        try:
            return advisor_company_report(store, profile_id, start_date, end_date)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @app.get("/duplicate-reviews")
    def duplicate_reviews(state: str | None = Query(default=None, max_length=64)):
        return {"duplicate_reviews": list_duplicate_reviews(store, state)}

    @app.put("/duplicate-reviews/{review_id}")
    def duplicate_review_decision(review_id: str, value: DedupeDecisionInput):
        return record_review_decision(store, review_id, value.action)

    @app.get("/applications")
    def applications(profile_id: str | None = None,
                     include_daily_submission_count: bool = Query(default=False),
                     view: Literal["history"] | None = None,
                     limit: int = 40,
                     cursor: str | None = Query(default=None, min_length=1, max_length=1024),
                     history_application_id: str | None = Query(default=None, min_length=1, max_length=128)):
        history_metadata = None
        targeted_history_summary = False
        if view == "history":
            if not profile_id:
                raise HTTPException(422, "Application history requires a profile_id")
            if not 1 <= limit <= 100:
                raise HTTPException(422, "Application history limit must be between 1 and 100")
            if history_application_id and cursor:
                raise HTTPException(422, "Application history summary cannot include a cursor")
            try:
                store.profile(profile_id)
            except NoResultFound:
                raise HTTPException(404, "Profile not found") from None
            scope = _application_history_scope(profile_id, limit)
            after_created_at, after_id = (
                _decode_application_history_cursor(cursor, scope) if cursor else (None, None)
            )
            page = store.application_history_page(
                profile_id,
                limit=limit,
                after_created_at=after_created_at,
                after_id=after_id,
                application_id=history_application_id,
            )
            rows = page["applications"]
            if history_application_id:
                if not rows:
                    raise HTTPException(404, "Application not found")
                targeted_history_summary = True
            else:
                next_cursor = None
                if page["has_more"] and rows:
                    last = rows[-1]
                    next_cursor = _encode_application_history_cursor(scope, last["created_at"], last["id"])
                history_metadata = {
                    "profile_id": profile_id,
                    "total_count": page["total_count"],
                    "limit": limit,
                    "has_more": page["has_more"],
                    "next_cursor": next_cursor,
                }
        else:
            # Keep the established capped summary feed and its response shape for
            # refresh, review-queue, job-card, and duplicate checks.
            rows = store.applications(profile_id)
        terminal_application_states = {
            "CONFIRMED", "EXTERNALLY_APPLIED", "FAILED", "CANCELLED",
            "REJECTED", "DISCARDED",
        }
        pending_states = set(m.APPLICATION_STATES) - terminal_application_states
        pending_statement = select(func.count()).select_from(m.applications).where(
            m.applications.c.state.in_(pending_states))
        if profile_id:
            pending_statement = pending_statement.where(
                m.applications.c.profile_id == profile_id)
        with store.engine.connect() as connection:
            pending_count = int(connection.execute(pending_statement).scalar_one())
        daily_submission_metadata = {}
        if include_daily_submission_count:
            try:
                with store.engine.connect() as connection:
                    daily_submission_count = _daily_confirmed_real_submission_count(
                        connection, profile_id)
            except Exception:
                # A failed or inconclusive history read is Unknown, never a synthetic zero.
                daily_submission_count = None
            daily_submission_metadata = {
                "daily_submission_count": daily_submission_count,
                "daily_submission_count_window": "ROLLING_24H_UTC",
                "daily_submission_count_scope": "PROFILE" if profile_id else "WORKSPACE",
            }
        if profile_id:
            from services.tracking.applications import list_application_tracking
            tracking = list_application_tracking(store, profile_id, [row["id"] for row in rows])
            for row in rows:
                value = tracking[row["id"]]
                row["pipeline_status"] = value["status"]
                row["pipeline_attribution"] = value["attribution"]
                row["external_reports"] = value.get("external_reports", [])
        if targeted_history_summary:
            return {"profile_id": profile_id, "application": rows[0]}
        response = {
            "applications": rows,
            "pending_count": pending_count,
            **daily_submission_metadata,
        }
        if history_metadata is not None:
            response.update(history_metadata)
        return response

    @app.get("/profiles/{profile_id}/application-follow-up-drafts")
    def application_follow_up_drafts(
            profile_id: str, quiet_days: int = Query(default=7, ge=1, le=90)):
        from services.tracking.follow_up_drafts import draft_follow_up_candidates
        try:
            return draft_follow_up_candidates(store, profile_id, quiet_days)
        except NoResultFound:
            raise HTTPException(404, "Profile or application not found") from None

    @app.post("/applications/external")
    def external_application_create(value: ExternalApplicationInput, response: Response):
        from services.applications.external_capture import (
            ExternalCaptureConflict, capture_external_application,
        )
        try:
            result = capture_external_application(
                store, value.model_dump(mode="json"))
        except ExternalCaptureConflict as error:
            raise HTTPException(409, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        response.status_code = 201 if result["created"] else 200
        return result

    @app.get("/profiles/{profile_id}/applications/{application_id}/tracking")
    def application_tracking_read(profile_id: str, application_id: str):
        from services.tracking.applications import read_application_tracking
        return read_application_tracking(store, profile_id, application_id)

    @app.put("/profiles/{profile_id}/applications/{application_id}/tracking/status")
    def application_pipeline_status_update(profile_id: str, application_id: str,
                                           value: ApplicationPipelineStatusInput):
        from services.tracking.applications import set_application_pipeline_status
        return set_application_pipeline_status(store, profile_id, application_id,
                                               value.status, value.request_id)

    @app.post("/profiles/{profile_id}/applications/{application_id}/tracking/notes", status_code=201)
    def application_note_create(profile_id: str, application_id: str,
                                value: ApplicationNoteInput):
        from services.tracking.applications import add_application_note
        return add_application_note(store, profile_id, application_id,
                                    value.text, value.request_id)

    def prepare_application(value: ApplicationInput, *, operation_connection=None):
        from services.dedupe.source_values import require_route_review
        from services.documents.tailor import eligible_rows, select_resume_rows, validate_user_rewrites
        from services.documents.errors import PreparationError
        from services.documents.language import document_language_metadata
        try:
            language_metadata = document_language_metadata(
                value.source_language, value.document_language,
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        profile = store.profile(value.profile_id)
        require_profile_automation_switch(profile, "application_prep_enabled")
        require_profile_automation_switch(profile, "document_generation_enabled")
        if value.ai_evaluation_run_id:
            try:
                store.require_reviewed_ai_document_candidate(
                    value.profile_id, value.ai_evaluation_run_id, value.job_id)
            except ValueError as error:
                code = str(error)
                status = 404 if code == "AI_EVALUATION_RUN_NOT_FOUND" else 409
                raise HTTPException(status, code) from None
        if value.expected_profile_version and value.expected_profile_version != profile['version']:
            raise HTTPException(409,'Profile changed; reload the approved facts before preparing')
        job = store.job(value.job_id)
        if value.expected_job_fingerprint and value.expected_job_fingerprint != target_fingerprint(job):
            raise HTTPException(409, 'Target job changed; reload and preview the saved job before preparing')
        manual_postings = [posting for posting in job.get("postings", [])
                           if posting.get("source") == "manual"]
        if manual_postings and not any(
                (posting.get("raw") or {}).get("submitted_fields", {}).get("application_url")
                for posting in manual_postings):
            raise HTTPException(422, "Add an application URL before preparing this manually captured job")
        try:
            select_resume_rows(eligible_rows(profile),value.tailor_resume,value.tailor_fact_ids)
            if value.tailor_fact_rewrites is not None:
                validate_user_rewrites(eligible_rows(profile), value.tailor_fact_ids,
                    [rewrite.model_dump() for rewrite in value.tailor_fact_rewrites])
        except PreparationError as error:
            raise HTTPException(409,str(error)) from error
        if value.cover_letter_story_ids is not None:
            from services.career_profile.story_selection import StorySelectionError, select_stories_for_job
            try:
                selection = select_stories_for_job(
                    store, value.profile_id, value.job_id, "COVER_LETTER",
                    value.cover_letter_story_ids,
                )
            except StorySelectionError as error:
                raise HTTPException(error.status_code, {"code": error.code}) from None
            if any(story["profile_version"] != profile["version"]
                   for story in selection["stories"]):
                raise HTTPException(409, {"code": "STORY_SELECTION_CONTEXT_STALE"})
        if value.resume_story_ids is not None:
            from services.career_profile.story_selection import StorySelectionError, select_stories_for_job
            try:
                selection = select_stories_for_job(
                    store, value.profile_id, value.job_id, "RESUME",
                    value.resume_story_ids,
                )
            except StorySelectionError as error:
                raise HTTPException(error.status_code, {"code": error.code}) from None
            if any(story["profile_version"] != profile["version"]
                   for story in selection["stories"]):
                raise HTTPException(409, {"code": "STORY_SELECTION_CONTEXT_STALE"})
        campaign_configuration_version = None
        with store.engine.connect() as connection:
            connection.execute(select(m.jobs.c.id).where(m.jobs.c.id == value.job_id)).one()
            try:
                require_route_review(connection, value.job_id, value.route_mode, value.route_id)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            if value.campaign_id is not None:
                from services.applications.campaign_policy import (
                    CampaignPolicyError, document_policy_for_campaign,
                )
                try:
                    campaign_policy = document_policy_for_campaign(
                        connection, value.campaign_id, value.profile_id,
                        user_requested=True,
                    )
                except CampaignPolicyError as error:
                    raise HTTPException(409, {"code": str(error)}) from None
                if (value.campaign_configuration_version is not None
                        and value.campaign_configuration_version
                        != campaign_policy["configuration_version"]):
                    raise HTTPException(
                        409, {"code": "APPLICATION_CAMPAIGN_POLICY_CHANGED"},
                    )
                campaign_configuration_version = campaign_policy["configuration_version"]
        route_preference = (profile.get("preferences") or {}).get(
            "application_route_preference", "PREFER_VERIFIED")
        if route_preference == "USER_CHOICE" and value.route_mode != "THIS_ROUTE":
            raise HTTPException(409, "APPLICATION_ROUTE_SELECTION_REQUIRED")
        routes = load_job_routes(store, value.job_id, value.profile_id)
        try:
            route_plan = plan_application_routes(
                routes, value.route_mode, value.route_id, route_preference)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        selected_routes = [option["preferred_route"] for option in route_plan["selected"]]
        if operation_mode == "PERSONAL" and any(route["provider"] == "mock-ats" for route in selected_routes):
            raise HTTPException(409, "Fictional applications are unavailable in personal mode")
        try:
            channel_policy = application_channel_policy(profile)
            with store.engine.connect() as connection:
                existing_applications = [
                    dict(row) for row in connection.execute(
                        select(m.applications).where(
                            m.applications.c.job_id == value.job_id,
                            m.applications.c.profile_id == value.profile_id,
                        ).order_by(m.applications.c.created_at, m.applications.c.id)
                    ).mappings()
                ]
            channel_fanout_routes = []
            if (value.route_mode == "ALL_DISTINCT"
                    and channel_policy == "SEPARATE_APPLICATIONS"
                    and len(selected_routes) > 1):
                seen_channel_proofs = set()
                for route in selected_routes:
                    proof = route_channel_proof(route)
                    if proof is None:
                        raise ValueError("APPLICATION_CHANNEL_EVIDENCE_REQUIRED")
                    if proof not in seen_channel_proofs:
                        seen_channel_proofs.add(proof)
                        channel_fanout_routes.append(route)
                if len(channel_fanout_routes) < 2:
                    channel_fanout_routes = []
            else:
                channel_fanout_routes = []

            planned_targets = []
            planning_applications = list(existing_applications)
            planning_routes = {route["id"]: route for route in routes}
            targets = channel_fanout_routes or selected_routes[:1]
            for target_route in targets:
                planned = plan_preparation_application(
                    value.job_id, value.profile_id, target_route,
                    planning_applications, planning_routes, channel_policy,
                )
                planned_targets.append(planned)
                if planned["existing"] is None:
                    planning_applications.append({
                        "id": planned["application_id"],
                        "job_id": value.job_id,
                        "profile_id": value.profile_id,
                        "route_id": target_route["id"],
                        "created_at": "",
                    })
            planned_target = planned_targets[0]
        except ValueError as error:
            code = str(error)
            status = 409 if code in {
                "APPLICATION_CHANNEL_EVIDENCE_REQUIRED",
                "APPLICATION_CHANNEL_AMBIGUOUS",
                "APPLICATION_CHANNEL_POLICY_INVALID",
            } else 422
            raise HTTPException(status, code) from None
        from services.matching.preparation_priority import admission_snapshot
        from services.matching.user_match_feedback import (
            list_feedback_preferences, list_feedback_preferences_on,
        )
        feedback_preferences = (
            list_feedback_preferences_on(operation_connection, value.profile_id)
            if operation_connection is not None
            else list_feedback_preferences(store, value.profile_id)
        )["items"]
        priority = (
            admission_snapshot(
                job, profile, now(), feedback_preferences=feedback_preferences,
            )
            if feedback_preferences
            else admission_snapshot(job, profile, now())
        )
        operation = queued("PREPARE", value.profile_id, {
            "job_id": value.job_id, "profile_version": profile["version"], "request_id": value.request_id,
            **({"campaign_id": value.campaign_id,
                "campaign_configuration_version": campaign_configuration_version}
               if value.campaign_id is not None else {}),
            **({'ai_evaluation_run_id': value.ai_evaluation_run_id} if value.ai_evaluation_run_id else {}),
            "route_mode": value.route_mode, "route_id": value.route_id,
            **({"application_channel_fanout": True,
                "application_channel_route_ids": [
                    route["id"] for route in channel_fanout_routes
                ]} if channel_fanout_routes else {}),
            "tailor_resume": value.tailor_resume,
            "include_resume_contact": value.include_resume_contact,
            "cover_letter_length": value.cover_letter_length,
            "cover_letter_style": value.cover_letter_style,
            "source_language": language_metadata["source_language"],
            "document_language": language_metadata["document_language"],
            **({'cover_letter_story_ids': value.cover_letter_story_ids,
                'cover_letter_story_job_fingerprint': value.expected_job_fingerprint}
               if value.cover_letter_story_ids is not None else {}),
            **({'resume_story_ids': value.resume_story_ids,
                'resume_story_job_fingerprint': value.expected_job_fingerprint}
               if value.resume_story_ids is not None else {}),
            **({'tailor_fact_ids':value.tailor_fact_ids} if value.tailor_fact_ids is not None else {}),
            **({'tailor_fact_rewrites':[rewrite.model_dump() for rewrite in value.tailor_fact_rewrites]} if value.tailor_fact_rewrites is not None else {}),
            **({'role_lens_id': value.role_lens_id,
                'expected_role_lens_version': value.expected_role_lens_version}
               if value.role_lens_id is not None else {}),
        }, connection=operation_connection, preparation_priority=priority,
            reuse_saved_tailor_resume="tailor_resume" not in value.model_fields_set)
        return {**operation, "application_id": planned_target["application_id"],
                **({"application_ids": [
                    item["application_id"] for item in planned_targets
                ]} if channel_fanout_routes else {}),
                "route_mode": route_plan["mode"], "route_ids": [route["id"] for route in selected_routes],
                "application_channel_mode": planned_target["mode"]}

    @app.post("/applications", status_code=202)
    def application(value: ApplicationInput):
        return prepare_application(value)

    @app.post("/profiles/{profile_id}/applications/{application_id}/reprepare")
    def application_reprepare(profile_id: str, application_id: str,
                              value: ApplicationReprepareInput):
        from services.documents.generate import application_preparation_config, prepare
        from services.documents.errors import PreparationError
        application_row = store.application(application_id)
        if application_row["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        if (not isinstance(application_row["id"], str)
                or re.fullmatch(r"[0-9a-f]{64}", application_row["id"]) is None
                or application_row["document_version"] != value.expected_document_version
                or application_row["profile_version"] != value.expected_application_profile_version
                or application_row["state"] != value.expected_state):
            raise HTTPException(409, {"code": "APPLICATION_REPREPARE_STALE"})
        profile = store.profile(profile_id)
        require_profile_automation_switch(profile, "application_prep_enabled")
        require_profile_automation_switch(profile, "document_generation_enabled")
        if profile["version"] != value.expected_profile_version:
            raise HTTPException(409, {"code": "APPLICATION_REPREPARE_STALE"})
        try:
            config = application_preparation_config(store, application_row)
            if (application_row["profile_version"] != profile["version"]
                    and config.get("tailor_fact_rewrites")):
                raise PreparationError(
                    "APPLICATION_REPREPARE_REVIEW_REQUIRED",
                    "Reviewed resume rewrites are tied to the previous profile. Review their wording again before preparing this revision.",
                )
            prepare(
                store, application_row["job_id"], profile_id, output_dir,
                application_registry=application_registry,
                profile_version=value.expected_profile_version,
                preserve_fact_ids=config.pop("preserve_fact_ids", None),
                reviewed_cover_letter_document_id=value.reviewed_cover_letter_document_id,
                reviewed_cover_letter_sha256=value.reviewed_cover_letter_sha256,
                **config,
                reprepare_expected={
                    "application_id": application_id,
                    "document_version": value.expected_document_version,
                    "application_profile_version": value.expected_application_profile_version,
                    "profile_version": value.expected_profile_version,
                    "state": value.expected_state,
                },
            )
        except PreparationError as error:
            status = 409 if error.code.startswith("APPLICATION_REPREPARE_") else 422
            raise HTTPException(status, {"code": error.code, "message": str(error)}) from None
        return application_read(profile_id, application_id)

    @app.get("/profiles/{profile_id}/applications/{application_id}")
    def application_read(profile_id: str, application_id: str):
        data = store.application(application_id)
        if data["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        from services.applications.preflight import latest_preflight
        data["question_preflight"] = latest_preflight(store, application_id)
        from services.applications.review_queue import derive_review_blockers
        data["review_blockers"] = derive_review_blockers(store, data, operation_mode)
        with store.engine.connect() as connection:
            data["adapter_knowledge"] = application_adapter_knowledge(
                connection, data["route_id"], operation_mode=operation_mode,
                registry=application_registry)
            data["attempts"] = [dict(row) for row in connection.execute(select(m.attempts).where(m.attempts.c.application_id == application_id).order_by(m.attempts.c.started_at)).mappings()]
            route_row = connection.execute(select(m.routes).where(
                m.routes.c.id == data["route_id"],
                m.routes.c.job_id == data["job_id"],
            )).mappings().one_or_none()
            if route_row is not None:
                qualified_route = qualify_route_authority(connection, [dict(route_row)])[0]
                data["channel_identity"] = route_channel_proof(qualified_route)
                data["channel_evidence_authority"] = qualified_route.get("authority")
            else:
                data["channel_identity"] = None
                data["channel_evidence_authority"] = None
        data["route_choices"] = list_route_choices(store, application_id)
        has_route_plan = bool(data.get("job_id"))
        if has_route_plan:
            routes = load_job_routes(store, data["job_id"], profile_id)
            with store.engine.connect() as connection:
                postings = [dict(row) for row in connection.execute(
                    select(m.postings).where(m.postings.c.job_id == data["job_id"])
                    .order_by(m.postings.c.id)
                ).mappings()]
            data["route_explanation"] = application_route_explanation(
                routes, postings, data["route_choices"], data.get("route_id"),
            )
        return data

    @app.get("/profiles/{profile_id}/applications/{application_id}/documents")
    def profile_documents(profile_id: str, application_id: str):
        from services.documents.history import application_documents
        application = store.application(application_id)
        if application["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        from services.documents.history import application_omitted_documents
        return {"documents": application_documents(store, application_id, output_dir),
                "omitted_documents": application_omitted_documents(store, application_id)}

    @app.get("/profiles/{profile_id}/applications/{application_id}/answers")
    def application_answer_bank(profile_id: str, application_id: str):
        application = store.application(application_id)
        if application["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        # Expose only the active profile bank inside its profile-scoped route.
        return {"answers": store.profile(profile_id).get("answers", [])}

    @app.post("/profiles/{profile_id}/applications/{application_id}/answers/review", status_code=201)
    def review_application_answer(profile_id: str, application_id: str,
                                  value: ApplicationAnswerReviewInput):
        from services.applications.answer_review_gate import record_application_answer_review

        application = store.application(application_id)
        if application["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        try:
            review = record_application_answer_review(
                store,
                profile_id,
                application_id,
                question_id=value.question_id,
                question=value.question,
                answer_id=value.answer_id,
                form_fingerprint=value.form_fingerprint,
            )
        except ValueError as error:
            raise HTTPException(422, {"code": str(error)}) from None
        return review

    @app.get("/profiles/{profile_id}/applications/{application_id}/answers/reviews")
    def list_application_answer_reviews_api(profile_id: str, application_id: str):
        from services.applications.answer_review_gate import list_application_answer_reviews

        application = store.application(application_id)
        if application["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        try:
            reviews = list_application_answer_reviews(store, profile_id, application_id)
        except ValueError as error:
            raise HTTPException(404, {"code": str(error)}) from None
        return {"reviews": reviews}

    @app.post("/profiles/{profile_id}/applications/{application_id}/sensitive-answer-suggestion")
    def sensitive_answer_suggestion(profile_id: str, application_id: str,
                                    value: SensitiveAnswerSuggestionInput):
        from services.documents.sensitive_answer_policy import (
            matching_sensitive_suggestion_categories,
            resolve_sensitive_answer,
        )

        application = store.application(application_id)
        if application["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        profile = store.profile(profile_id)
        # A configured response is meaningful only when this question names
        # one distinct sensitive category. The broader classifier used by
        # safety gates remains conservative for compound questions.
        categories = matching_sensitive_suggestion_categories(value.question)
        category = categories[0] if len(categories) == 1 else None
        category_keys = {
            "race_ethnicity": "RACE_ETHNICITY",
            "religion": "RELIGION",
            "sex_gender": "SEX_GENDER",
            "disability": "DISABILITY",
            "veteran_status": "VETERAN_STATUS",
            "other_voluntary_demographics": "OTHER_VOLUNTARY_DEMOGRAPHIC",
        }
        profile_category = category_keys.get(category) if category else None
        policies = (profile.get("preferences") or {}).get("sensitive_answer_policies", {})
        stored_policy = policies.get(profile_category) if profile_category else None
        policy = dict(stored_policy) if isinstance(stored_policy, dict) else None
        if policy is not None and policy.get("response") is None:
            policy.pop("response", None)
        proposal = resolve_sensitive_answer(category, {category: policy} if policy else {})
        return {"category": profile_category, **proposal}

    @app.post("/profiles/{profile_id}/applications/{application_id}/answers/export", status_code=201)
    def export_application_answers(profile_id: str, application_id: str, value: ApplicationAnswerExportInput):
        validate_answer_export_application_id(application_id)
        from services.documents.answers import export_answers
        from services.documents.answer_story_citations import (
            AnswerStoryCitationError,
            record_answer_story_citations,
            validate_answer_story_citations,
        )
        application = store.application(application_id)
        if application["profile_id"] != profile_id or value.profile_id != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        try:
            citations = validate_answer_story_citations(
                store, profile_id, value.items, value.citations)
        except AnswerStoryCitationError as error:
            raise HTTPException(422, {"code": error.code}) from None
        record = export_answers(
            store, application_id, output_dir, value.items,
            require_profile_gate=lambda profile: require_profile_automation_switch(
                profile, "document_generation_enabled"),
        )
        record_answer_story_citations(
            store, application_id=application_id, document_id=record["id"],
            document_version=record["version"], citations=citations)
        return {"document_id": record["id"], "version": record["version"],
                "sha256": record["sha256"]["txt"], "external_submission": "OFF",
                "story_citation_count": len(citations)}

    @app.get('/profiles/{profile_id}/applications/{application_id}/document-comparison')
    def document_comparison(profile_id: str, application_id: str, base_document_id: str, tailored_document_id: str):
        from services.documents.comparison import compare_resumes, ComparisonUnavailable
        if store.application(application_id)["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        try:
            return compare_resumes(store, output_dir, application_id, base_document_id, tailored_document_id)
        except ComparisonUnavailable as error:
            raise HTTPException(409, str(error)) from error

    def comparison_error(error):
        from services.documents.durable_comparison import DurableComparisonError
        if isinstance(error, DurableComparisonError):
            raise HTTPException(404 if error.code == 'COMPARISON_NOT_FOUND' else 409,
                                {'code': error.code, 'message': str(error)}) from None
        raise error

    @app.post('/profiles/{profile_id}/applications/{application_id}/uploaded-resume-comparison/operations', status_code=202)
    def queue_uploaded_comparison(profile_id: str, application_id: str, base_revision_id: str,
                                 tailored_document_id: str, request_id: str):
        from services.documents.durable_comparison import queue_comparison, DurableComparisonError
        try:
            admitted = queue_comparison(store, output_dir, profile_id, application_id,
                                       base_revision_id, tailored_document_id, request_id)
        except DurableComparisonError as error:
            comparison_error(error)
        return admitted

    @app.get('/profiles/{profile_id}/applications/{application_id}/uploaded-resume-comparison/operations')
    def read_uploaded_comparison(profile_id: str, application_id: str, base_revision_id: str,
                                tailored_document_id: str, operation_id: str | None = None):
        from services.documents.durable_comparison import read_comparison, DurableComparisonError
        try:
            return read_comparison(store, output_dir, profile_id, application_id,
                                   base_revision_id, tailored_document_id, operation_id)
        except DurableComparisonError as error:
            comparison_error(error)

    @app.post('/profiles/{profile_id}/applications/{application_id}/uploaded-resume-comparison/operations/{operation_id}/cancel')
    def cancel_queued_comparison(profile_id: str, application_id: str, operation_id: str):
        from services.documents.durable_comparison import owned_operation, status, DurableComparisonError
        try:
            owned_operation(store, profile_id, application_id, operation_id)
            return status(request_cancel(store, operation_id))
        except DurableComparisonError as error:
            comparison_error(error)

    @app.get('/profiles/{profile_id}/applications/{application_id}/uploaded-resume-comparison')
    def uploaded_resume_comparison(profile_id: str, application_id: str, base_revision_id: str,
                                   tailored_document_id: str, operation_id: str | None = None):
        # GET is a read: admission is exclusively POST /operations. Reuse the
        # same immutable-input and ownership validation as the durable UI path.
        return read_uploaded_comparison(profile_id, application_id, base_revision_id,
                                        tailored_document_id, operation_id)

    @app.post('/profiles/{profile_id}/applications/{application_id}/uploaded-resume-comparison/cancel')
    def cancel_uploaded_resume_comparison(profile_id: str, application_id: str,
                                          base_revision_id: str, tailored_document_id: str):
        if store.application(application_id)["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        entity_id = _uploaded_comparison_entity_id(
            profile_id, application_id, base_revision_id, tailored_document_id)
        with store.engine.connect() as connection:
            active_operations = list(connection.execute(select(
                m.operations.c.id, m.operations.c.cancel_requested,
            ).where(
                m.operations.c.state.in_(("QUEUED", "RUNNING", "RETRY_WAIT")),
                ((m.operations.c.kind == "UPLOADED_RESUME_COMPARE") &
                 (m.operations.c.entity_id == entity_id)) |
                ((m.operations.c.kind == "UPLOADED_RESUME_COMPARE_QUEUED") &
                 (m.operations.c.entity_id == application_id) &
                 (m.operations.c.params['profile_id'].as_string() == profile_id) &
                 (m.operations.c.params['base_revision_id'].as_string() == base_revision_id) &
                 (m.operations.c.params['tailored_document_id'].as_string() == tailored_document_id)),
            )).mappings())
        durable_cancelled = False
        for operation in active_operations:
            if operation["cancel_requested"]:
                durable_cancelled = True
            else:
                result = request_cancel(store, operation["id"])
                durable_cancelled = durable_cancelled or bool(result.get("cancel_requested"))
        return {"cancelled": durable_cancelled}

    def serve_document(document, format):
        document = dict(document)
        root = Path(output_dir).resolve()
        if document["kind"] == "resume":
            from services.documents.history import validated_resume_preview
            from services.documents.errors import PreparationError
            try:
                validated_resume_preview(store, document, output_dir)
            except (OSError, ValueError, KeyError, TypeError, PreparationError) as error:
                if getattr(error, 'code', None) == 'AVOID_LIST_BLOCKED':
                    raise HTTPException(409, {"code": error.code, "message": str(error)}) from error
                raise HTTPException(409, "Resume validation failed; revise and prepare a new version") from error
        if document["kind"] == "cover-letter":
            from services.documents.history import validated_letter_preview
            from services.documents.errors import PreparationError
            try:
                validated_letter_preview(store, document, output_dir)
            except (OSError, ValueError, KeyError, TypeError, PreparationError) as error:
                if getattr(error, 'code', None) == 'AVOID_LIST_BLOCKED':
                    raise HTTPException(409, {"code": error.code, "message": str(error)}) from error
                raise HTTPException(409, "Cover-letter validation failed; revise and prepare a new version") from error
        app_root = (root / document["application_id"]).resolve()
        relative = document["files"].get(format)
        path = (app_root / relative).resolve() if isinstance(relative, str) else root
        if not app_root.is_relative_to(root) or not path.is_relative_to(app_root) or not path.is_file():
            raise HTTPException(409, "Document unavailable or path invalid; regenerate for review")
        media = {"pdf": "application/pdf", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "txt": "text/plain"}[format]
        if document["kind"] == "application-answer-export" and format == "txt" and os.name == "nt":
            from services.documents.history import MAX_ANSWER_EXPORT_HISTORY_BYTES
            from services.documents.private_storage import (
                PrivateStorageError,
                read_private_file_bytes,
            )
            try:
                snapshot = read_private_file_bytes(
                    root / document["application_id"] / relative,
                    expected_root=root,
                    max_bytes=MAX_ANSWER_EXPORT_HISTORY_BYTES,
                    expected_sha256=document["sha256"].get("txt"),
                )
            except PrivateStorageError:
                raise HTTPException(
                    409, "Document unavailable or path invalid; regenerate for review"
                ) from None
            try:
                text = snapshot.decode("utf-8")
            except UnicodeDecodeError:
                raise HTTPException(
                    409, "Document integrity check failed; regenerate for review"
                ) from None
            from services.documents.avoid_list import validate_content as validate_avoid_list
            application = store.application(document["application_id"])
            current_profile = store.profile(application["profile_id"])
            try:
                validate_avoid_list(text, current_profile.get("preferences"), "application answer")
            except ValueError as error:
                if getattr(error, "code", None) == "AVOID_LIST_BLOCKED":
                    raise HTTPException(409, {"code": error.code, "message": str(error)}) from error
                raise
            filename = f"{document['kind']}-v{document['version']}.{format}"
            header_response = FileResponse(path, media_type=media, filename=filename)
            return Response(
                content=snapshot, media_type=media,
                headers={"Content-Disposition": header_response.headers["content-disposition"]},
            )
        file_bytes = path.read_bytes()
        if hashlib.sha256(file_bytes).hexdigest() != document["sha256"].get(format):
            raise HTTPException(409, "Document integrity check failed; regenerate for review")
        from services.documents.avoid_list import validate_content as validate_avoid_list
        application = store.application(document['application_id'])
        current_profile = store.profile(application['profile_id'])
        text_relative = document['files'].get('txt')
        text_path = (app_root / text_relative).resolve() if isinstance(text_relative, str) else root
        if text_path.is_relative_to(app_root) and text_path.is_file() and hashlib.sha256(
                text_path.read_bytes()).hexdigest() == document['sha256'].get('txt'):
            try:
                validate_avoid_list(text_path.read_text(encoding='utf-8'),
                    current_profile.get('preferences'),
                    'application answer' if document['kind'] == 'application-answer-export'
                    else 'resume' if document['kind'] == 'resume' else 'cover letter')
            except ValueError as error:
                if getattr(error, 'code', None) == 'AVOID_LIST_BLOCKED':
                    raise HTTPException(409, {"code": error.code, "message": str(error)}) from error
                raise
        filename = f"{document['kind']}-v{document['version']}.{format}"
        if document["kind"] == "application-answer-export":
            # Serve the exact bytes whose hash was just verified, as one whole body: a
            # private answer export is never range-served or re-read after validation.
            return Response(
                content=file_bytes, media_type=media,
                headers={"Content-Disposition": FileResponse(
                    path, media_type=media, filename=filename).headers["content-disposition"]},
            )
        return FileResponse(path, media_type=media, filename=filename)

    @app.get("/profiles/{profile_id}/documents/{document_id}/{format}")
    def profile_download(profile_id: str, document_id: str, format: Literal["pdf", "docx", "txt"]):
        with store.engine.connect() as connection:
            document = connection.execute(select(m.documents).where(
                m.documents.c.id == document_id)).mappings().one_or_none()
        if document is None:
            raise NoResultFound("Document is unavailable")
        application = store.application(document["application_id"])
        if application["profile_id"] != profile_id:
            raise NoResultFound("Document is not owned by this profile")
        return serve_document(document, format)

    @app.post("/profiles/{profile_id}/applications/{application_id}/mock-run", status_code=202)
    def mock_run(profile_id: str, application_id: str, value: MockRunInput):
        if operation_mode != "FIXTURE":
            raise HTTPException(409, "Fictional application actions are available only in verification mode")
        application = store.application(application_id)
        if application["profile_id"] != profile_id:
            raise NoResultFound("Application is not owned by this profile")
        if application["target"] != "MOCK":
            raise HTTPException(409, "External submission is disabled; this application supports manual preparation only")
        from services.applications.attempt_history import AttemptConflict
        from services.applications.automation_mode_gate import automation_mode_blocker
        from services.applications.run_requests import (
            intervention_run_blocker,
            queue_mock_run,
            reject_ashby_mock_submit,
        )
        blocker = intervention_run_blocker(application, {
            "submit": value.submit,
            "run_contract_version": 1 if value.request_id is not None else None,
        })
        if blocker:
            raise HTTPException(409, {"code": blocker})
        try:
            reject_ashby_mock_submit(store, application, submit=value.submit)
        except AttemptConflict as error:
            raise HTTPException(409, {"code": error.code}) from None
        from services.applications.rehearsal_store import (
            RehearsalStoreError, require_application_unpaused,
        )
        if value.request_id is None:
            # Existing clients retain their original deterministic outbox identity.
            try:
                with store.engine.begin() as connection:
                    require_application_unpaused(
                        connection, profile_id, application_id, lock=True,
                    )
                    blocker = automation_mode_blocker(
                        connection, application_id, submit=value.submit)
                    if blocker:
                        # Replaying an earlier request returns its receipt and
                        # queues nothing, as the request_id contract does.
                        prior = connection.execute(select(
                            m.operations.c.id, m.operations.c.state,
                        ).where(m.operations.c.id == identity(
                            "APPLY_MOCK", application_id, {"submit": value.submit},
                        ))).one_or_none()
                        if prior is None:
                            raise HTTPException(409, {"code": blocker})
                        return {"operation_id": prior.id, "state": prior.state}
                    return queued("APPLY_MOCK", application_id,
                                  {"submit": value.submit}, connection=connection)
            except RehearsalStoreError as error:
                raise HTTPException(409, {"code": error.code}) from None
        operation_id = identity(
            "application-run-request-v1", profile_id, application_id, value.request_id,
        )
        with store.engine.connect() as connection:
            existing = connection.execute(select(m.operations.c.id).where(
                m.operations.c.id == operation_id,
                m.operations.c.kind == "APPLY_MOCK",
                m.operations.c.entity_id == application_id,
            )).scalar_one_or_none()
        if existing is None:
            try:
                with store.engine.begin() as connection:
                    require_application_unpaused(
                        connection, profile_id, application_id, lock=True,
                    )
            except RehearsalStoreError as error:
                raise HTTPException(409, {"code": error.code}) from None
        try:
            return queue_mock_run(store, profile_id, application_id,
                                  submit=value.submit, request_id=value.request_id)
        except RehearsalStoreError as error:
            raise HTTPException(409, {"code": error.code}) from None
        except AttemptConflict as error:
            raise HTTPException(409, {"code": error.code}) from None

    @app.get("/profiles/{profile_id}/applications/{application_id}/mock-runs/{request_id}")
    def mock_run_request(profile_id: str, application_id: str, request_id: str):
        if operation_mode != "FIXTURE":
            raise HTTPException(409, "Fictional application actions are available only in verification mode")
        from services.applications.run_requests import read_mock_run
        from services.applications.attempt_history import AttemptConflict
        try:
            return read_mock_run(store, profile_id, application_id, request_id)
        except AttemptConflict as error:
            raise HTTPException(409, {"code": error.code}) from None

    @app.get("/operations")
    def operations(request: Request, profile_id: str | None = None, request_id: str | None = None):
        from services.discovery.search_history import is_search_history_profile_id
        from services.operations.progress import operation_public_record
        if request_id is not None:
            # A lost collection response must be recoverable beyond the latest
            # history page. Preserve opaque profile identity and reject ambiguous
            # query selectors instead of silently choosing their last value.
            if (len(request.query_params.getlist("profile_id")) != 1
                    or len(request.query_params.getlist("request_id")) != 1
                    or not is_search_history_profile_id(profile_id)
                    or not request_id or len(request_id) > 64 or request_id != request_id.strip()
                    or re.search(r"[\x00-\x1f\x7f]", request_id)):
                raise HTTPException(422, "COLLECTION_REQUEST_SELECTOR_INVALID")
            request_is_string = (
                func.json_type(m.operations.c.params, "$.request_id") == "text"
                if store.engine.dialect.name == "sqlite"
                else func.json_typeof(m.operations.c.params["request_id"]) == "string"
            )
            with store.engine.connect() as connection:
                matches = connection.execute(select(m.operations).where(
                    m.operations.c.kind == "DISCOVER", m.operations.c.entity_id == profile_id,
                    request_is_string, m.operations.c.params["request_id"].as_string() == request_id,
                ).order_by(m.operations.c.updated_at.desc(), m.operations.c.id).limit(2)).mappings()
                # Return two matches so the caller retains ambiguity. Never pick
                # one admission or append unrelated held rows to this exact lookup.
                return {"operations": [operation_public_record(row) for row in matches]}
        operation_filters = ([operation_profile_scope(
            profile_id, dialect_name=store.engine.dialect.name)] if profile_id else [])
        with store.engine.connect() as connection:
            statement = select(m.operations).where(*operation_filters)
            recent = list(connection.execute(statement.order_by(m.operations.c.updated_at.desc()).limit(100)).mappings())
            queue_counts = connection.execute(
                select(m.operations.c.state, func.count())
                .where(*operation_filters)
                .where(m.operations.c.state.in_(("QUEUED", "RUNNING")))
                .group_by(m.operations.c.state)
            ).all()
            queue_counts = {state: int(count) for state, count in queue_counts}
            # Recovery must remain reachable even after unrelated history grows.
            # Reuse the same profile fence and public serializer for held rows.
            held = connection.execute(statement.where(m.operations.c.kind == 'MANUAL_AUTH',
                (m.operations.c.state == 'RUNNING') | ((m.operations.c.state == 'BLOCKED')
                & (m.operations.c.error == 'BROWSER_RELEASE_UNCONFIRMED'))).order_by(
                    m.operations.c.updated_at.desc())).mappings()
            seen = {row['id'] for row in recent}
            recent.extend(row for row in held if row['id'] not in seen)
            queued = queue_counts.get("QUEUED", 0)
            running = queue_counts.get("RUNNING", 0)
            return {
                "operations": [operation_public_record(row) for row in recent],
                "queue_depth": {"queued": queued, "running": running, "total": queued + running},
            }

    @app.get("/operations/dead-letter-queue")
    def dead_letter_queue(profile_id: str | None = None):
        from services.operations.progress import operation_public_record
        statement = select(m.operations).where(m.operations.c.state == "DEAD_LETTERED")
        if profile_id:
            statement = statement.where(operation_profile_scope(
                profile_id, dialect_name=store.engine.dialect.name))
        with store.engine.connect() as connection:
            rows = list(connection.execute(statement.add_columns(func.count().over().label("queue_count")).order_by(
                m.operations.c.dead_lettered_at.desc().nullslast(), m.operations.c.updated_at.desc()).limit(100)).mappings())
            count = int(rows[0]["queue_count"]) if rows else 0
            operations = []
            for row in rows:
                item = operation_public_record(row)
                item.pop("queue_count", None)
                if item["kind"] == "APPLY_MOCK":
                    from services.applications.run_requests import application_retry_blocker
                    blocker = application_retry_blocker(connection, item, lock=False)
                    item["retryable"] = blocker is None
                    if blocker:
                        item["retry_blocked_reason"] = blocker
                else:
                    item["retryable"] = item["kind"] in QUEUES and item["kind"] not in NON_RETRYABLE_KINDS
                    if not item["retryable"]:
                        item["retry_blocked_reason"] = "OPERATION_NOT_RETRYABLE"
                    elif item["kind"] == "APPLICATION_DRY_RUN":
                        from services.applications.automation_mode_gate import dry_run_retry_blocker
                        blocker = dry_run_retry_blocker(connection, item, lock=False)
                        if blocker:
                            item["retryable"] = False
                            item["retry_blocked_reason"] = blocker
                operations.append(item)
            return {"count": count, "operations": operations}

    @app.get("/operations/{operation_id}")
    def operation(operation_id: str):
        from services.operations.progress import operation_public_record
        with store.engine.connect() as connection:
            return operation_public_record(connection.execute(select(m.operations).where(m.operations.c.id == operation_id)).mappings().one())

    @app.post("/operations/{operation_id}/retry", status_code=202)
    def retry_operation(operation_id: str):
        try:
            return retry_dead_letter(store, operation_id)
        except OperationActionError as error:
            status = 404 if error.code == "OPERATION_NOT_FOUND" else 409
            return JSONResponse({"detail": {"code": error.code}}, status_code=status)

    @app.post("/operations/{operation_id}/discard")
    def discard_operation(operation_id: str):
        try:
            return discard_dead_letter(store, operation_id)
        except OperationActionError as error:
            status = 404 if error.code == "OPERATION_NOT_FOUND" else 409
            return JSONResponse({"detail": {"code": error.code}}, status_code=status)

    @app.post("/operations/{operation_id}/cancel", status_code=202)
    def cancel(operation_id: str):
        from services.operations.progress import operation_public_record
        result = operation_public_record(request_cancel(store, operation_id))
        if result.get("reason") == "RECONCILIATION_REQUIRED":
            return JSONResponse(result, status_code=409)
        return result

    # Keep these routes before the static application fallback. All preparation
    # actions reuse the existing route, fact, and document validation boundary.
    from apps.api.application_rehearsal import create_application_rehearsal_router
    from apps.api.profile_restore import create_profile_restore_router
    from apps.api.pipeline_workbench import create_pipeline_workbench_router
    from apps.api.email_status import create_email_status_router
    from apps.api.gmail_verification import create_gmail_verification_router
    from apps.api.browser_diagnostics import create_browser_diagnostics_router
    app.include_router(create_application_rehearsal_router(store))
    app.include_router(create_profile_restore_router(store, output_dir))
    app.include_router(create_pipeline_workbench_router(
        store, prepare_callback=lambda values, connection: prepare_application(
            ApplicationInput(**values), operation_connection=connection)))
    app.include_router(create_email_status_router(store))
    app.include_router(create_gmail_verification_router(store))
    app.include_router(create_browser_diagnostics_router(store, source_registry=source_registry))

    web = Path(__file__).resolve().parents[1] / "web" / "dist"
    if web.is_dir():
        app.mount("/", StaticFiles(directory=web, html=True), name="web")
    return app


def create_from_env():
    from services.applications.configuration import configured_submission_policy
    operation_mode = operation_mode_from_env()
    configured_submission_policy()
    store = Store(os.environ["MJOBS_DATABASE_URL"])
    try:
        app = create_app(store, os.environ["MJOBS_MOCK_ORIGIN"], Path(os.environ["MJOBS_OUTPUT_DIR"]), os.environ["MJOBS_REDIS_URL"], operation_mode=operation_mode)
    except Exception:
        store.engine.dispose()
        raise

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            store.engine.dispose()
    app.router.lifespan_context = lifespan
    return app
