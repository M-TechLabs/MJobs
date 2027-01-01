"""One durable operation claim per job, with sanitized failure persistence."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import time

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import DBAPIError, NoResultFound

from packages.domain.operation_errors import ai_operation_error_category, operation_error_category
from packages.domain.operation_mode import operation_mode_from_env
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.applications.mock_adapter import FixtureMockBrowserSession, apply_mock
from services.applications.browser_profiles import BrowserProfileUnsafe
from services.applications.errors import ApplicationValidationError, application_failure_category
from services.applications.upload_integrity import UploadIntegrityError
from services.applications.attempt_history import AttemptConflict, timeout_failure_code
from services.applications.run_requests import validate_run_operation
from services.applications.answer_resume import (
    complete_resume_result,
    validate_resume_binding,
)
from services.discovery.browser_diagnostic import (
    KIND as BROWSER_DIAGNOSTIC_KIND,
    BrowserDiagnosticError,
    record_diagnostic_result_audit,
    revalidate_browser_discovery_admission,
    run_browser_collection_diagnostic,
)
from services.discovery.pipeline import discover, MockClient
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.company_discovery.requests import authorize_discovery_request
from services.discovery.sources.collect import collect_source
from services.discovery.sources.collect import SourceCollectionContractError
from services.agents.acceptance import CollectionContract
from services.agents.registry import PageBudget
from services.discovery.sources.greenhouse import SourceError
from services.discovery.sources.registry import (
    configured_source_registry,
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    SourceAdapterRegistry,
)
from services.discovery.matching import recalculate
from services.discovery.match_handoff import (
    consume_match_handoff,
    find_operation_match_handoff,
    stage_match_handoff,
)
from services.documents.generate import prepare, PreparationError
from services.documents.comparison import ComparisonUnavailable
from services.career_profile.durable_extraction import (
    DurableExtractionError, extract_for_operation, persist_result,
)
from services.audit_history import record_application_preparation_event
from services.documents.durable_comparison import (
    KIND as COMPARISON_KIND, DurableComparisonError, compare_for_operation, complete_result,
)
from services.ai.durable_evaluation import (
    KIND as AI_EVALUATION_KIND, DurableEvaluationError, evaluate_for_operation, complete_evaluation,
)
from services.ai.providers import AIProviderError, AIProviderDisabled
from services.ai.structured_output import StructuredOutputError
from services.automation.global_switches import (
    GlobalAutomationSwitchDisabled,
    require_operation_global_switches,
)
from services.discovery.search_history import record_search_history
from services.discovery.search_history_events import build_search_history_record
from services.discovery.search_profiles import FixtureSearchUnavailable
from services.operations.progress import record_running_operation_progress
from services.discovery.pause import (
    COMPANY_PAUSED_CODE, DISCOVERY_PAUSE_CODES, DiscoveryPaused,
    discovery_pause_reason, is_company_paused, saved_search_pause_reason,
)
from services.automation.queue_pause import (
    QUEUE_PAUSE_CODES, QUEUE_PAUSE_KINDS, QueuePaused, queue_pause_reason,
    typed_route_profile_is_stale,
)
from workers.operations import (
    claim, check_cancelled, check_source_transport_cancelled, company_refresh_saved, dry_run_saved,
    register_operation_cancellation, unregister_operation_cancellation,
    OperationCancelled, OperationControlUnavailable, OperationTimedOut, timeout,
)
from workers.structured_logging import log_operation_finished
from workers.retries import ai_not_sent_retry_plan, discovery_retry_plan
from workers.application_form_review import FormReviewError, handle_form_review
from services.applications.form_rendered_observer import observe_rendered_form
from services.applications.provider_registry import (
    ApplicationAdapterRegistry,
    configured_application_registry,
    DEFAULT_APPLICATION_ADAPTER_REGISTRY,
)
from services.applications.controlled_dry_run import ControlledDryRunError, execute as execute_controlled_dry_run
from services.applications.rehearsal_store import (
    RehearsalStoreError, require_application_unpaused,
)


class FixtureOperationDisabled(Exception):
    """A queued fixture task must not run after switching to personal mode."""


_RESUME_COLLECTION_CHECKPOINT = "resume_collection_checkpoint"
_RESUME_PREPARE_CHECKPOINT = "resume_prepare_checkpoint"


def _resume_collection_checkpoint(collection_result, baseline_counts=None):
    """Build a small, JSON-safe summary for resuming committed collection."""
    if not isinstance(collection_result, dict):
        return None
    jobs_seen = collection_result.get("jobs_seen")
    duplicates = collection_result.get("duplicates")
    posting_activity = collection_result.get("posting_activity")
    validation = collection_result.get("collection_result")
    if type(jobs_seen) is not int or jobs_seen < 0:
        return None
    if type(duplicates) is not int or duplicates < 0:
        return None
    if not isinstance(posting_activity, dict):
        return None
    if validation is not None and not isinstance(validation, dict):
        return None
    baseline = {}
    if isinstance(baseline_counts, dict):
        for profile_id, count in baseline_counts.items():
            if (isinstance(profile_id, str) and profile_id
                    and type(count) is int and count >= 0):
                baseline[profile_id] = count
    checkpoint = {
        "jobs_seen": jobs_seen,
        "duplicates": duplicates,
        "posting_activity": posting_activity,
        "collection_result": validation,
        "baseline_match_counts": baseline,
    }
    try:
        json.dumps(checkpoint, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return checkpoint


def _validated_resume_collection_checkpoint(params):
    """Return a trusted committed-collection checkpoint, or None if absent/invalid."""
    if not isinstance(params, dict):
        return None
    checkpoint = params.get(_RESUME_COLLECTION_CHECKPOINT)
    if not isinstance(checkpoint, dict):
        return None
    expected = {
        "jobs_seen", "duplicates", "posting_activity",
        "collection_result", "baseline_match_counts",
    }
    if set(checkpoint) != expected:
        return None
    if type(checkpoint.get("jobs_seen")) is not int or checkpoint["jobs_seen"] < 0:
        return None
    if type(checkpoint.get("duplicates")) is not int or checkpoint["duplicates"] < 0:
        return None
    if not isinstance(checkpoint.get("posting_activity"), dict):
        return None
    validation = checkpoint.get("collection_result")
    if validation is not None and not isinstance(validation, dict):
        return None
    baseline = checkpoint.get("baseline_match_counts")
    if not isinstance(baseline, dict):
        return None
    for profile_id, count in baseline.items():
        if (not isinstance(profile_id, str) or not profile_id
                or type(count) is not int or count < 0):
            return None
    return checkpoint


def _validated_resume_prepare_checkpoint(store, operation):
    """Return a committed application id only for a resumed PREPARE checkpoint."""
    if operation.get("attempt_count", 0) <= 1:
        return None
    params = operation.get("params") if isinstance(operation.get("params"), dict) else {}
    checkpoint = params.get(_RESUME_PREPARE_CHECKPOINT)
    if not isinstance(checkpoint, dict) or set(checkpoint) != {"application_id"}:
        return None
    application_id = checkpoint.get("application_id")
    if not isinstance(application_id, str) or not application_id:
        return None
    with store.engine.connect() as connection:
        row = connection.execute(select(
            m.applications.c.id, m.applications.c.job_id, m.applications.c.profile_id,
        ).where(m.applications.c.id == application_id)).mappings().one_or_none()
    if row is None or row["profile_id"] != operation.get("entity_id"):
        return None
    job_id = params.get("job_id")
    if isinstance(job_id, str) and row["job_id"] != job_id:
        return None
    return application_id


def _profile_id_resolved(profile_id):
    return isinstance(profile_id, str) and bool(profile_id)


def _application_row_exists(connection, application_id):
    return connection.execute(select(m.applications.c.id).where(
        m.applications.c.id == application_id,
    )).first() is not None


def _application_company_id(connection, application_id):
    return connection.execute(
        select(m.jobs.c.company_id)
        .join(m.applications, m.applications.c.job_id == m.jobs.c.id)
        .where(m.applications.c.id == application_id)
    ).scalar_one_or_none()


def _paused_application_operation(store, operation_id):
    """Leave a queued application operation untouched while its app or company is paused."""
    with store.engine.connect() as connection:
        operation = connection.execute(select(
            m.operations.c.kind, m.operations.c.entity_id,
            m.operations.c.params, m.operations.c.state,
            m.operations.c.cancel_requested,
        ).where(m.operations.c.id == operation_id)).mappings().one_or_none()
        if (operation is None or operation["kind"] not in {
                "APPLY_MOCK", "APPLICATION_DRY_RUN", "APPLICATION_FORM_REVIEW"}
                or operation["state"] != "QUEUED" or operation["cancel_requested"]):
            return None
        # No application row means no pause control can exist for it, whether or not
        # the params name a profile; the worker's own lookup still decides that run.
        if not _application_row_exists(connection, operation["entity_id"]):
            return None
        company_id = _application_company_id(connection, operation["entity_id"])
        if company_id is not None and is_company_paused(connection, company_id):
            return COMPANY_PAUSED_CODE
        if operation["kind"] == "APPLICATION_DRY_RUN":
            return None
        params = operation["params"] if isinstance(operation["params"], dict) else {}
        profile_id = params.get("profile_id")
        if not isinstance(profile_id, str) or not profile_id:
            profile_id = connection.execute(select(m.applications.c.profile_id).where(
                m.applications.c.id == operation["entity_id"],
            )).scalar_one_or_none()
        if not _profile_id_resolved(profile_id):
            # Other unresolved states keep failing closed.
            return "APPLICATION_AUTOMATION_CONTROL_UNAVAILABLE"
        try:
            require_application_unpaused(
                connection, profile_id, operation["entity_id"],
            )
        except RehearsalStoreError as error:
            return error.code
    return None


def _paused_discovery_operation(store, operation_id):
    """Leave a queued discovery/refresh operation untouched while its profile, search, source or company is paused."""
    with store.engine.connect() as connection:
        operation = connection.execute(select(
            m.operations.c.kind, m.operations.c.entity_id,
            m.operations.c.params, m.operations.c.state,
            m.operations.c.cancel_requested,
        ).where(m.operations.c.id == operation_id)).mappings().one_or_none()
        if (operation is None or operation["kind"] not in {
                "DISCOVER", "COMPANY_DISCOVER", "COMPANY_SOURCE_REFRESH"}
                or operation["state"] != "QUEUED" or operation["cancel_requested"]):
            return None
        return discovery_pause_reason(
            store, connection, operation["kind"], operation["entity_id"], operation["params"])


def _discovery_pause_now(store, operation):
    with store.engine.connect() as connection:
        return discovery_pause_reason(
            store, connection, operation["kind"], operation["entity_id"], operation["params"])


def _paused_queue_operation(store, operation_id):
    """Leave queued work untouched while its queue switch is OFF."""
    with store.engine.connect() as connection:
        operation = connection.execute(select(
            m.operations.c.kind, m.operations.c.entity_id,
            m.operations.c.params, m.operations.c.state,
            m.operations.c.cancel_requested,
        ).where(m.operations.c.id == operation_id)).mappings().one_or_none()
        if (operation is None or operation["kind"] not in QUEUE_PAUSE_KINDS
                or operation["state"] != "QUEUED" or operation["cancel_requested"]):
            return None
        if typed_route_profile_is_stale(store, operation):
            return None
        return queue_pause_reason(
            store, connection, operation["kind"], operation["entity_id"], operation["params"],
            operation_id=operation_id)


def _queue_pause_now(store, operation):
    with store.engine.connect() as connection:
        return queue_pause_reason(
            store, connection, operation["kind"], operation["entity_id"], operation["params"],
            operation_id=operation["id"])


def _requeue_paused_operation(store, operation_id, attempt_count, reason):
    """Return a claimed DISCOVER to the queue, fenced on attempt and cancellation.

    Returns QUEUED, CANCELLED (cancel arrived first, so the operation is terminal),
    or OWNERSHIP_EXPIRED when another owner has taken over the attempt.
    """
    timestamp = now()
    with store.engine.begin() as connection:
        requeued = connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id, m.operations.c.state == "RUNNING",
            m.operations.c.attempt_count == attempt_count,
            m.operations.c.cancel_requested.is_(False),
        ).values(
            state="QUEUED", error=reason, lease_expires_at=None, next_attempt_at=None,
            current_step="PAUSED", completed_at=None, updated_at=timestamp,
            recovery_metadata={"action": "RESUME"},
        )).rowcount
        if requeued == 1:
            return "QUEUED"
        cancelled = connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id, m.operations.c.state == "RUNNING",
            m.operations.c.attempt_count == attempt_count,
            m.operations.c.cancel_requested.is_(True),
        ).values(
            state="CANCELLED", error="CANCEL_REQUESTED", lease_expires_at=None,
            next_attempt_at=None, current_step="FINALIZING", completed_at=timestamp,
            updated_at=timestamp, recovery_metadata={},
        )).rowcount
        return "CANCELLED" if cancelled == 1 else "OWNERSHIP_EXPIRED"


_requeue_paused_discovery = _requeue_paused_operation


def _classify_unexpected_failure(error):
    """Persist only fixed timeout categories; keep legacy names ambiguous."""
    return timeout_failure_code(error) or type(error).__name__


def _profile_job_ids(store, profile_id):
    with store.engine.connect() as connection:
        return set(connection.execute(select(m.matches.c.job_id).where(
            m.matches.c.profile_id == profile_id,
        )).scalars())


def _history_source(store, params, operation_mode):
    source_id = params.get("source_id")
    if isinstance(source_id, str) and source_id:
        with store.engine.connect() as connection:
            row = connection.execute(select(
                m.job_sources.c.provider, m.job_sources.c.tenant,
            ).where(m.job_sources.c.id == source_id)).mappings().one_or_none()
        if row is not None:
            return f"{row['provider']}:{row['tenant']}"
        return source_id
    return "mock-fixture" if operation_mode == "FIXTURE" else "UNKNOWN"


def _collection_controls(params, check):
    """Build host-owned browser limits from bounded, queue-safe parameters."""
    if "max_pages" not in params and "collection_contract" not in params:
        return None, None
    maximum = params.get("max_pages")
    raw = params.get("collection_contract")
    if type(maximum) is not int or not 1 <= maximum <= 100 or not isinstance(raw, dict):
        raise ValueError("DISCOVER_COLLECTION_CONTROL_INVALID")
    allowed = {"expected_count", "tail_key", "expected_tail", "required_item_fields"}
    fields = raw.get("required_item_fields", [])
    if set(raw) - allowed or not isinstance(fields, list):
        raise ValueError("DISCOVER_COLLECTION_CONTROL_INVALID")
    has_explicit_completeness_anchor = (
        raw.get("expected_count") is not None or raw.get("expected_tail") is not None
    )
    try:
        contract = CollectionContract(
            items_key="items",
            # Without an explicit expected count or tail, the collector must
            # supply an authoritative count from a complete SearchBatch.
            count_key=None if has_explicit_completeness_anchor else "count",
            expected_count=raw.get("expected_count"),
            tail_key=raw.get("tail_key"),
            expected_tail=raw.get("expected_tail"),
            required_item_fields=tuple(fields),
        )
    except (TypeError, ValueError):
        raise ValueError("DISCOVER_COLLECTION_CONTROL_INVALID") from None
    budget = PageBudget(maximum)
    check.consume_page = budget.consume
    return budget, contract


def _record_supported_collection_candidates(store, operation_id, source_id, profile_ids):
    """Catalogue persisted cross-domain posting links for the authorized profiles."""
    from services.source_candidates.catalogue import record_supported_collection

    with store.engine.begin() as connection:
        rows = connection.execute(select(
            m.postings.c.id, m.postings.c.job_id, m.postings.c.source_url,
            m.postings.c.application_url, m.jobs.c.attributes,
        ).select_from(m.postings.join(
            m.jobs, m.jobs.c.id == m.postings.c.job_id,
        )).where(
            m.jobs.c.attributes["source_id"].as_string() == source_id,
            m.jobs.c.attributes["source_endpoint"].as_string() == m.postings.c.source_url,
        )).mappings()
        persisted = [dict(row) for row in rows]
        for profile_id in profile_ids:
            for posting in persisted:
                record_supported_collection(
                    connection, profile_id=profile_id,
                    request_id=identity("supported-collection-v2", operation_id, source_id,
                                         profile_id, posting["job_id"], posting["id"]),
                    job_id=posting["job_id"], posting_id=posting["id"],
                    source_url=posting["source_url"],
                    application_url=posting["application_url"],
                )


_PROFILE_VERSION_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _load_saved_search_for_discovery(store, source_id, profile_id, search_profile_id,
                                    campaign_snapshot=None, profile_version=None):
    from sqlalchemy.exc import NoResultFound

    from services.discovery.search_profiles import get_search_profile
    from services.discovery.campaign_configuration import validate_campaign_configuration

    if not isinstance(search_profile_id, str) or not search_profile_id:
        raise ValueError("DISCOVER_SEARCH_PROFILE_ID_INVALID")
    try:
        search_profile = get_search_profile(store, search_profile_id)
    except NoResultFound:
        # A settings replacement or other owner edit can remove the saved
        # search after admission. Fail closed with the stable missing-search
        # lineage code instead of leaking a generic database exception.
        raise FixtureSearchUnavailable(
            "FIXTURE_SEARCH_NOT_FOUND",
            "Search profile not found",
        ) from None
    if search_profile["profile_id"] != profile_id:
        raise ValueError("DISCOVER_SEARCH_PROFILE_PROFILE_MISMATCH")
    if not search_profile["enabled"]:
        raise DiscoveryPaused("DISCOVER_SEARCH_PROFILE_DISABLED")
    current_criteria = search_profile.get("criteria")
    current_configured = (isinstance(current_criteria, dict)
                          and "campaign_configuration" in current_criteria)
    snapshot_configured = (
        isinstance(campaign_snapshot, dict)
        and isinstance(campaign_snapshot.get("criteria"), dict)
        and "campaign_configuration" in campaign_snapshot["criteria"]
    )
    if current_configured or snapshot_configured or campaign_snapshot is not None:
        expected_fields = {"id", "name", "criteria", "source_ids", "updated_at"}
        try:
            if (not isinstance(campaign_snapshot, dict)
                    or set(campaign_snapshot) != expected_fields
                    or campaign_snapshot.get("id") != search_profile_id
                    or not isinstance(campaign_snapshot.get("name"), str)
                    or not isinstance(campaign_snapshot.get("criteria"), dict)
                    or not isinstance(campaign_snapshot.get("source_ids"), list)
                    or not isinstance(campaign_snapshot.get("updated_at"), str)
                    or current_configured != snapshot_configured):
                raise ValueError("Campaign snapshot fields are invalid")
            from services.discovery.search_history import normalize_campaign_snapshot
            normalize_campaign_snapshot(campaign_snapshot, search_profile_id)
            current_snapshot = {key: search_profile.get(key) for key in expected_fields}
            # Versioned campaigns pin their full queued policy. Legacy manual
            # selections keep using the current validated search after edits.
            if current_configured:
                queued_criteria = dict(campaign_snapshot["criteria"])
                queued_configuration = queued_criteria.pop("campaign_configuration")
                current_configuration = dict(current_criteria).pop("campaign_configuration")
                current_effective_criteria = dict(current_criteria)
                current_effective_criteria.pop("campaign_configuration")
                validate_campaign_configuration(
                    queued_configuration,
                    criteria=queued_criteria,
                    source_ids=campaign_snapshot["source_ids"],
                )
                validate_campaign_configuration(
                    current_configuration,
                    criteria=current_effective_criteria,
                    source_ids=search_profile["source_ids"],
                )
        except (TypeError, ValueError):
            failure = FixtureSearchUnavailable(
                "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",
                "Configured campaign snapshot is invalid or stale",
            )
            failure.malformed_campaign_snapshot = True
            raise failure from None
        # updated_at alone changes on pause/resume edits; the campaign policy is unchanged.
        if current_configured and {k: v for k, v in campaign_snapshot.items() if k != "updated_at"} != {
                k: v for k, v in current_snapshot.items() if k != "updated_at"}:
            raise FixtureSearchUnavailable(
                "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",
                "Configured campaign snapshot is stale",
            )
        if current_configured or snapshot_configured:
            if (not isinstance(profile_version, str)
                    or not _PROFILE_VERSION_PATTERN.fullmatch(profile_version)):
                raise FixtureSearchUnavailable(
                    "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",
                    "Configured campaign has no exact profile snapshot",
                )
            with store.engine.connect() as connection:
                current_profile_version = connection.execute(select(m.profiles.c.version).where(
                    m.profiles.c.id == profile_id,
                )).scalar_one_or_none()
                profile_snapshot_exists = connection.execute(select(m.profile_versions.c.id).where(
                    m.profile_versions.c.profile_id == profile_id,
                    m.profile_versions.c.version == profile_version,
                )).first() is not None
            if current_profile_version != profile_version or not profile_snapshot_exists:
                raise FixtureSearchUnavailable(
                    "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",
                    "Configured campaign profile snapshot is stale",
                )
    if search_profile["source_ids"] and source_id not in search_profile["source_ids"]:
        raise ValueError("DISCOVER_SEARCH_PROFILE_SOURCE_MISMATCH")
    return search_profile


def _saved_search_candidate_job_ids(store, source_id, search_profile, *, captured_job_ids=None,
                                    connection=None):
    """Filter only the current source or explicitly captured fixture jobs."""
    from services.discovery.cheap_prefilter_pipeline import prefilter_search_profile_postings
    from services.discovery.lifecycle import job_has_no_known_closure
    from services.discovery.search_semantics import filter_jobs

    # Canonical attributes belong to the winning source, which can differ from
    # this posting's collector. Use immutable collection lineage when present.
    lineage = select(m.posting_value_candidates.c.id).join(
        m.source_quality_observations,
        m.source_quality_observations.c.id == m.posting_value_candidates.c.quality_observation_id,
    ).where(m.posting_value_candidates.c.posting_id == m.postings.c.id)
    selected_lineage = lineage.where(
        m.source_quality_observations.c.configured_source_id == source_id,
        m.source_quality_observations.c.source_endpoint == m.postings.c.source_url,
    ).exists()

    statement = select(
        m.postings.c.id,
        m.postings.c.job_id,
        m.jobs.c.title,
        m.companies.c.name.label("company"),
        m.jobs.c.description,
        m.jobs.c.location,
        m.jobs.c.skills,
        m.jobs.c.remote_type,
        m.jobs.c.attributes,
    ).select_from(
        m.postings.join(m.jobs, m.jobs.c.id == m.postings.c.job_id).join(
            m.companies, m.companies.c.id == m.jobs.c.company_id,
        )
    ).where(
        m.jobs.c.id.in_(captured_job_ids) if captured_job_ids is not None else
        or_(selected_lineage, and_(
            # Older captured rows have no candidate provenance; retain their
            # existing source/endpoint check without overriding known lineage.
            ~lineage.exists(),
            m.jobs.c.attributes["source_id"].as_string() == source_id,
            m.jobs.c.attributes["source_endpoint"].as_string() == m.postings.c.source_url,
        )),
        job_has_no_known_closure(),
    ).order_by(m.postings.c.id)
    if connection is not None:
        postings = [dict(row) for row in connection.execute(statement).mappings()]
    else:
        with store.engine.connect() as reader:
            postings = [dict(row) for row in reader.execute(statement).mappings()]
    result = prefilter_search_profile_postings(postings, search_profile)
    candidates = filter_jobs(result["candidates"], search_profile["criteria"])
    return tuple(sorted({posting["job_id"] for posting in candidates}))


def _persist_campaign_evaluation(store, connection, run, evaluation):
    from services.matching.saved_search_results import persist_captured_results

    context = evaluation["context"]
    if (run["status"] != "COMPLETED" or run["profile_id"] != context["profile_id"]
            or run.get("profile_version") != context["profile_version"]
            or run.get("campaign_id") != context["search_profile_id"]):
        return
    try:
        with connection.begin_nested():
            persist_captured_results(
                store, connection=connection, request_id=identity("campaign-match-run", run["run_id"]),
                **evaluation,
            )
    except NoResultFound:
        # A deleted search cannot accept a new capture.
        return
    except ValueError as failure:
        # These pre-insert refusals leave discovery history valid and scoring
        # unknown. Storage failures and conflicting receipts must roll back.
        if str(failure) not in {
            "SEARCH_MATCH_CONTEXT_STALE", "SEARCH_MATCH_JOB_INPUTS_STALE",
            "SEARCH_MATCH_EVALUATION_NOT_NEWER", "SEARCH_MATCH_EVALUATION_TIME_INVALID",
            "SEARCH_MATCH_RESULT_BOUND", "SEARCH_MATCH_SCORE_INVALID",
        }:
            raise


def execute_operation(operation_id, *, registry_module=None,
                      source_registry: SourceAdapterRegistry = DEFAULT_SOURCE_ADAPTER_REGISTRY,
                      application_registry: ApplicationAdapterRegistry = DEFAULT_APPLICATION_ADAPTER_REGISTRY,
                      fixture_browser_session=None):
    if source_registry is DEFAULT_SOURCE_ADAPTER_REGISTRY:
        source_registry = configured_source_registry(registry_module)
    if application_registry is DEFAULT_APPLICATION_ADAPTER_REGISTRY:
        application_registry = configured_application_registry(registry_module)
    operation_mode = operation_mode_from_env()
    store = Store(os.environ["MJOBS_DATABASE_URL"])
    local_cancellation = None
    try:
        store.assert_workspace_mode(operation_mode)
        if fixture_browser_session is not None:
            if type(fixture_browser_session) is not FixtureMockBrowserSession:
                raise ValueError("FIXTURE_MOCK_SESSION_INVALID")
            if operation_mode != "FIXTURE":
                raise ValueError("FIXTURE_MOCK_SESSION_REQUIRES_FIXTURE_MODE")
            with store.engine.connect() as connection:
                requested_kind = connection.execute(select(m.operations.c.kind).where(
                    m.operations.c.id == operation_id)).scalar_one_or_none()
            if requested_kind != "APPLY_MOCK":
                raise ValueError("FIXTURE_MOCK_SESSION_APPLY_MOCK_ONLY")
            if fixture_browser_session.operation_id != operation_id:
                raise ValueError("FIXTURE_MOCK_SESSION_OPERATION_MISMATCH")
        pause_refusal = (_paused_application_operation(store, operation_id)
                         or _paused_discovery_operation(store, operation_id)
                         or _paused_queue_operation(store, operation_id))
        if pause_refusal:
            paused = (pause_refusal == "APPLICATION_AUTOMATION_PAUSED"
                      or pause_refusal in DISCOVERY_PAUSE_CODES
                      or pause_refusal in QUEUE_PAUSE_CODES)
            if paused:
                return {"operation_id": operation_id, "status": "PAUSED",
                        "error": pause_refusal}
            refusal_category = operation_error_category(pause_refusal)
            return {
                "operation_id": operation_id,
                "status": "BLOCKED",
                "error_category": pause_refusal,
                "failure": {"code": pause_refusal, "category": refusal_category},
            }
        operation = claim(store, operation_id, _return_diagnostic_refusal=True)
        if operation is None:
            return {"status": "ALREADY_CLAIMED_OR_CAPACITY"}
        if operation.get("_claim_refused"):
            refusal_code = operation["error"]
            refusal_category = operation_error_category(refusal_code)
            return {
                "operation_id": operation_id,
                "status": "BLOCKED",
                "error_category": refusal_code,
                "failure": {"code": refusal_code, "category": refusal_category},
            }
        if operation["kind"] in {"DISCOVER", "COMPANY_DISCOVER", "COMPANY_SOURCE_REFRESH"}:
            # A pause committed after the pre-claim check requeues before any search work.
            claimed_pause = _discovery_pause_now(store, operation)
        elif operation["kind"] in {"APPLY_MOCK", "APPLICATION_DRY_RUN", "APPLICATION_FORM_REVIEW"}:
            with store.engine.connect() as connection:
                app_company_id = _application_company_id(connection, operation["entity_id"])
                claimed_pause = (
                    COMPANY_PAUSED_CODE
                    if app_company_id is not None and is_company_paused(connection, app_company_id)
                    else None
                )
        elif operation["kind"] in QUEUE_PAUSE_KINDS:
            claimed_pause = _queue_pause_now(store, operation)
        else:
            claimed_pause = None
        if claimed_pause:
            outcome = _requeue_paused_operation(
                store, operation_id, operation["attempt_count"], claimed_pause)
            if outcome == "QUEUED":
                return {"operation_id": operation_id, "status": "PAUSED",
                        "error": claimed_pause}
            return {"operation_id": operation_id, "status": outcome,
                    "error": "CANCEL_REQUESTED" if outcome == "CANCELLED" else None}
        local_cancellation = register_operation_cancellation(operation_id)
        started_at = time.monotonic()
        params = operation["params"] if isinstance(operation.get("params"), dict) else {}
        records_search = (operation["kind"] == "DISCOVER"
                          and params.get("rescore_only") is not True)
        history_posting_activity = None
        history_duplicate_count = None
        # The operation entity is the profile that requested this run. Other
        # profile IDs in a source operation receive refreshed matches, but did
        # not independently request a search and must not inherit its history.
        history_profiles = [operation["entity_id"]]
        if records_search:
            search_started_at = operation.get("last_attempt_at") or now()
            history_source = _history_source(store, params, operation_mode)
            history_query = params.get("query") if isinstance(params.get("query"), str) else ""
            history_filters = params.get("filters") if isinstance(params.get("filters"), dict) else {}
            before_job_ids = {
                profile_id: _profile_job_ids(store, profile_id)
                for profile_id in history_profiles
            }
            history_results = None
            history_counts = {}
        else:
            search_started_at = None
            history_source = "UNKNOWN"
            history_query = ""
            history_filters = {}
            before_job_ids = {}
            history_results = None
        retry_failure = None
        pause_resume_safe = operation["kind"] in {"APPLY_MOCK", "APPLICATION_FORM_REVIEW"}
        pause_rescheduled = False
        malformed_campaign_history_suppressed = False
        canonical_error_category = None
        collection_budget = None
        collection_contract = None
        collection_started_at = None
        collection_stop_reason = None
        collection_validation = None
        durable_resume_result = None
        durable_comparison_result = None
        durable_ai_result = None
        diagnostic_outcome = None
        deadline = None
        collection_checkpoint = None
        campaign_request = None
        campaign_evaluation = None
        staged_checkpoint = None
        resumed_history_baseline = None
        prepared_application_id = None
        try:
            deadline = time.monotonic() + timeout()
            if operation["kind"] != "COMPANY_DISCOVER":
                require_operation_global_switches(store, operation)

            def remaining_seconds():
                if time.monotonic() >= deadline:
                    raise OperationTimedOut("OPERATION_TIMEOUT")
                check_cancelled(
                    store, operation_id, operation["attempt_count"], local_cancellation,
                )
                if (operation["kind"] == "DISCOVER"
                        and isinstance(params.get("search_profile_id"), str)
                        and params.get("search_profile_id")):
                    with store.engine.connect() as connection:
                        search_pause = saved_search_pause_reason(connection, params)
                    if search_pause:
                        raise DiscoveryPaused(search_pause)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OperationTimedOut("OPERATION_TIMEOUT")
                return remaining

            def check():
                remaining_seconds()
                if (operation["kind"] in QUEUE_PAUSE_KINDS
                        and not typed_route_profile_is_stale(store, operation)):
                    with store.engine.connect() as connection:
                        queue_pause = queue_pause_reason(
                            store, connection, operation["kind"],
                            operation["entity_id"], operation["params"],
                            operation_id=operation_id)
                    if queue_pause:
                        raise QueuePaused(queue_pause)
                if operation["kind"] in {"APPLY_MOCK", "APPLICATION_FORM_REVIEW"}:
                    profile_id = params.get("profile_id")
                    if not isinstance(profile_id, str) or not profile_id:
                        with store.engine.connect() as connection:
                            profile_id = connection.execute(
                                select(m.applications.c.profile_id).where(
                                    m.applications.c.id == operation["entity_id"],
                                )
                            ).scalar_one_or_none()
                    try:
                        with store.engine.connect() as connection:
                            if not _profile_id_resolved(profile_id) and not _application_row_exists(
                                    connection, operation["entity_id"]):
                                return
                            require_application_unpaused(
                                connection, profile_id, operation["entity_id"],
                            )
                    except RehearsalStoreError as failure:
                        raise ControlledDryRunError(failure.code) from None

            def source_transport_poll():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OperationTimedOut("OPERATION_TIMEOUT")
                check_source_transport_cancelled(
                    store, operation_id, operation["attempt_count"], local_cancellation,
                    timeout=min(1, remaining),
                )
                if time.monotonic() >= deadline:
                    raise OperationTimedOut("OPERATION_TIMEOUT")

            # Browser adapters use this same cancellation-aware monotonic
            # budget to cap each individual Playwright wait.
            check.remaining_seconds = remaining_seconds
            # Only request-owned source transport polling uses the explicit
            # local-commit pause. Ordinary execution keeps the durable check.
            check.source_transport_poll = source_transport_poll

            origin = os.environ.get("MJOBS_MOCK_ORIGIN", "")
            check()
            state, error = "COMPLETED", None
            if operation_mode == "PERSONAL":
                if operation["kind"] == "APPLY_MOCK" or (operation["kind"] == "COMPANY_DISCOVER"
                        and operation["params"].get("fetch_mode") != "PUBLIC_HTTPS") or (operation["kind"] == "DISCOVER"
                        and not operation["params"].get("source_id")
                        and not operation["params"].get("rescore_only")):
                    raise FixtureOperationDisabled()
                if operation["kind"] == "PREPARE":
                    with store.engine.connect() as connection:
                        if connection.execute(select(m.routes.c.id).where(
                                m.routes.c.job_id == operation["params"]["job_id"],
                                m.routes.c.provider == "mock-ats")).first():
                            raise FixtureOperationDisabled()
            elif operation["kind"] == "COMPANY_SOURCE_REFRESH":
                raise FixtureOperationDisabled()
            if operation["kind"] == "DISCOVER":
                params = operation["params"]
                if params.get("source_id"):
                    collection_budget, collection_contract = _collection_controls(params, check)
                    profile_ids = params.get("profile_ids") or [operation["entity_id"]]
                    if not isinstance(profile_ids, list) or not profile_ids or any(
                            not isinstance(profile_id, str) or not profile_id for profile_id in profile_ids):
                        raise ValueError("Invalid scheduled profile set")
                    primary = profile_ids[0]
                    if "campaign_snapshot" in params and "search_profile_id" not in params:
                        raise FixtureSearchUnavailable(
                            "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",
                            "Configured campaign snapshot has no saved search binding",
                        )
                    search_profile = (
                        _load_saved_search_for_discovery(
                            store, params["source_id"], primary, params["search_profile_id"],
                            campaign_snapshot=params.get("campaign_snapshot"),
                            profile_version=params.get("profile_version"),
                        )
                        if "search_profile_id" in params else None
                    )
                    if search_profile is not None and search_profile["profile_id"] in history_profiles:
                        # History describes the same validated worker-start snapshot
                        # used for filtering and scoring, even if the user edits the
                        # saved search while source collection is running.
                        history_filters = dict(search_profile["criteria"])
                    configured_campaign = (
                        search_profile is not None
                        and "campaign_configuration" in search_profile["criteria"]
                    )
                    # Ordinary saved-search collection defers matching to a durable
                    # handoff staged in the same transaction as normalization and
                    # deduplication. Campaign snapshots keep their existing replay
                    # checkpoint path.
                    handoff_enabled = (
                        search_profile is not None and not configured_campaign
                    )
                    staged_handoff_id = None
                    resumed_handoff = None
                    if handoff_enabled:
                        resumed_handoff = find_operation_match_handoff(
                            store, operation_id,
                        )
                        if resumed_handoff is not None and (
                                resumed_handoff["profile_id"] != primary
                                or resumed_handoff["source_id"] != params["source_id"]
                                or resumed_handoff["search_profile_id"]
                                != search_profile["id"]):
                            raise ValueError("MATCH_HANDOFF_SCOPE_MISMATCH")
                    handoff_to_consume = None
                    collection_options = {}
                    baseline_counts = {
                        profile_id: len(job_ids) for profile_id, job_ids in before_job_ids.items()
                    }
                    if configured_campaign:
                        # Only the collector's own committed checkpoint may change
                        # the admitted request before publication of run history.
                        campaign_request = deepcopy(params)

                        def persist_campaign_checkpoint(connection, result):
                            nonlocal staged_checkpoint
                            checkpoint = _resume_collection_checkpoint(result, baseline_counts)
                            if checkpoint is None:
                                raise ValueError("Invalid campaign collection checkpoint")
                            # The collector holds the live parent row lock in this transaction.
                            statement = m.operations.c.id == operation_id
                            current_params = connection.execute(select(m.operations.c.params).where(
                                statement,
                            )).scalar_one()
                            connection.execute(update(m.operations).where(statement).values(params={
                                **current_params, _RESUME_COLLECTION_CHECKPOINT: checkpoint,
                            }))
                            staged_checkpoint = deepcopy(checkpoint)

                        collection_options["persist_resume_checkpoint"] = persist_campaign_checkpoint
                    if handoff_enabled:
                        def persist_match_handoff(connection, job_ids, result):
                            nonlocal staged_handoff_id
                            summary = _resume_collection_checkpoint(
                                result, baseline_counts,
                            )
                            if summary is None:
                                raise ValueError("MATCH_HANDOFF_SUMMARY_INVALID")
                            candidates = _saved_search_candidate_job_ids(
                                store, params["source_id"], search_profile,
                                captured_job_ids=set(job_ids),
                                connection=connection,
                            )
                            # A resumed operation can collect only new postings,
                            # while edits to the profile/search apply to all
                            # currently eligible postings from this source.
                            candidates = tuple(sorted(set(candidates) | set(
                                _saved_search_candidate_job_ids(
                                    store, params["source_id"], search_profile,
                                    connection=connection,
                                )
                            )))
                            staged_profile_version = store.profile(
                                primary, params.get("profile_version"),
                                connection=connection,
                            )["version"]
                            staged = stage_match_handoff(
                                connection,
                                operation_id=operation_id,
                                profile_id=primary,
                                profile_version=staged_profile_version,
                                source_id=params["source_id"],
                                search_profile_id=search_profile["id"],
                                scoring_criteria=search_profile["criteria"],
                                job_ids=candidates,
                                collection_summary=summary,
                            )
                            staged_handoff_id = staged["handoff_id"]

                        collection_options["persist_match_handoff"] = (
                            persist_match_handoff
                        )
                    if source_registry is not DEFAULT_SOURCE_ADAPTER_REGISTRY:
                        collection_options["registry"] = source_registry
                    if collection_contract is not None:
                        collection_options["collection_contract"] = collection_contract
                    if "native_posting_id" in params:
                        if (operation_mode != "FIXTURE" or search_profile is not None
                                or params.get("profile_ids") or type(params["native_posting_id"]) is not int
                                or params["native_posting_id"] <= 0):
                            raise FixtureOperationDisabled()
                        collection_options["native_posting_id"] = params["native_posting_id"]
                    resume_checkpoint = (
                        _validated_resume_collection_checkpoint(params)
                        if operation["attempt_count"] > 1 else None
                    )
                    if resumed_handoff is not None:
                        # Collection committed with a durable normalization/dedupe
                        # handoff on an earlier attempt. Resume at matching without
                        # contacting the provider again.
                        checkpoint = _validated_resume_collection_checkpoint({
                            _RESUME_COLLECTION_CHECKPOINT:
                                resumed_handoff["collection_summary"],
                        })
                        if checkpoint is None:
                            raise ValueError("MATCH_HANDOFF_SUMMARY_INVALID")
                        if records_search:
                            # The resumed run scores with the staged criteria
                            # snapshot, so its search history must describe that
                            # snapshot rather than a later saved-search edit.
                            history_filters = dict(
                                resumed_handoff["scoring_criteria"],
                            )
                        collection_validation = checkpoint["collection_result"]
                        if collection_validation is not None:
                            collection_stop_reason = "SUCCESS_ARTIFACT_VERIFIED"
                        history_results = checkpoint["jobs_seen"]
                        history_duplicate_count = checkpoint["duplicates"]
                        history_posting_activity = checkpoint["posting_activity"]
                        resumed_history_baseline = checkpoint["baseline_match_counts"]
                        _record_supported_collection_candidates(
                            store, operation_id, params["source_id"], profile_ids)
                        handoff_to_consume = resumed_handoff
                    elif resume_checkpoint is not None:
                        # Collection already committed before a saved-search pause.
                        # Resume local scoring without re-collecting under cooldown.
                        collection_validation = resume_checkpoint["collection_result"]
                        if collection_validation is not None:
                            collection_stop_reason = "SUCCESS_ARTIFACT_VERIFIED"
                        history_results = resume_checkpoint["jobs_seen"]
                        history_duplicate_count = resume_checkpoint["duplicates"]
                        history_posting_activity = resume_checkpoint["posting_activity"]
                        resumed_history_baseline = resume_checkpoint["baseline_match_counts"]
                        if configured_campaign:
                            # A crash can interrupt cataloguing after collection commits.
                            # Capture keys are stable across attempts for this operation.
                            _record_supported_collection_candidates(
                                store, operation_id, params["source_id"], profile_ids)
                    else:
                        collection_started_at = time.monotonic()
                        revalidate_browser_discovery_admission(
                            store,
                            operation,
                            source_registry=source_registry,
                            check=check,
                        )
                        try:
                            progress_recorded = record_running_operation_progress(
                                store, operation_id,
                                attempt_count=operation["attempt_count"],
                                current_step="FETCHING_POSTINGS",
                                progress=max(1, operation.get("progress") or 0))
                        except DBAPIError:
                            # Progress is optional. The transaction has rolled back;
                            # only the durable authority check can decide whether
                            # this worker may continue to its collector.
                            progress_recorded = False
                        if not progress_recorded:
                            # This marker is ancillary. A declined monotonic update
                            # does not revoke a still-current worker's authority.
                            check_cancelled(store, operation_id, operation["attempt_count"])
                        if search_profile is not None and "campaign_snapshot" in params:
                            # Recheck immediately before provider access. Once this
                            # admission check succeeds, later edits govern the next
                            # admission; this operation keeps the admitted snapshot.
                            check()
                            search_profile = _load_saved_search_for_discovery(
                                store, params["source_id"], primary,
                                params["search_profile_id"],
                                campaign_snapshot=params["campaign_snapshot"],
                                profile_version=params.get("profile_version"),
                            )
                        collection_result = collect_source(
                            store, params["source_id"], primary, check=check,
                            profile_version=params.get("profile_version"),
                            parent_operation_id=operation_id,
                            parent_operation_attempt=operation["attempt_count"],
                            refresh_matches=search_profile is None,
                            **collection_options,
                        )
                        if campaign_request is not None and staged_checkpoint is not None:
                            campaign_request[_RESUME_COLLECTION_CHECKPOINT] = staged_checkpoint
                        collection_validation = collection_result.get("collection_result")
                        if collection_validation is not None:
                            collection_stop_reason = "SUCCESS_ARTIFACT_VERIFIED"
                        history_results = collection_result.get("jobs_seen")
                        history_duplicate_count = collection_result.get("duplicates")
                        history_posting_activity = collection_result.get("posting_activity")
                        _record_supported_collection_candidates(
                            store, operation_id, params["source_id"], profile_ids)
                        collection_checkpoint = _resume_collection_checkpoint(
                            collection_result, baseline_counts,
                        )
                        if handoff_enabled and staged_handoff_id is not None:
                            handoff_to_consume = {
                                "handoff_id": staged_handoff_id,
                            }
                    if search_profile is not None:
                        candidate_job_ids = _saved_search_candidate_job_ids(
                            store, params["source_id"], search_profile
                        )
                        scoring_options = {}
                        if configured_campaign and primary == operation["entity_id"]:
                            def capture_evaluation(profile, feedback, evaluated_at, results):
                                nonlocal campaign_evaluation
                                from services.matching.saved_search_results import context_from_inputs
                                campaign_evaluation = {
                                    "context": context_from_inputs(store, search_profile, profile, feedback),
                                    "evaluated_at": evaluated_at, "results": results,
                                }

                            scoring_options["on_evaluation"] = capture_evaluation
                        if handoff_to_consume is not None:
                            consume_match_handoff(
                                store, handoff_to_consume["handoff_id"],
                                check=check,
                                profile_version=params.get("profile_version"),
                                allow_source_less_discovery=False,
                                recalculate_fn=recalculate,
                                **scoring_options,
                            )
                        else:
                            recalculate(
                                store, primary, profile_version=params.get("profile_version"),
                                check=check, candidate_job_ids=candidate_job_ids,
                                scoring_criteria=search_profile["criteria"],
                                allow_source_less_discovery=False,
                                **scoring_options,
                            )
                    for profile_id in profile_ids[1:]:
                        check()
                        recalculate(store, profile_id, check=check,
                                    allow_source_less_discovery=False)
                elif params.get("rescore_only"):
                    # A queued rescore must use approvals current when the worker runs,
                    # so an intervening edit/revocation cannot publish a stale match.
                    recalculate(store, operation["entity_id"], check=check)
                else:
                    if params.get("search_profile_id"):
                        from services.discovery.search_profiles import get_fixture_search_profile
                        search_profile = get_fixture_search_profile(
                            store, params["search_profile_id"], operation["entity_id"])
                        if params.get("query") is not None or params.get("filters") is not None:
                            raise FixtureSearchUnavailable(
                                "FIXTURE_SEARCH_DESCRIPTORS_UNSUPPORTED",
                                "Use the selected saved search criteria instead of separate descriptors")
                        history_filters = dict(search_profile["criteria"])
                        captured = discover(
                            store, origin, operation["entity_id"], check=check,
                            profile_version=params.get("profile_version"), capture_only=True,
                        )
                        history_results = captured["postings_captured"]
                        candidates = _saved_search_candidate_job_ids(
                            store, None, search_profile, captured_job_ids=captured["job_ids"])
                        recalculate(
                            store, operation["entity_id"], profile_version=params.get("profile_version"),
                            check=check, candidate_job_ids=candidates,
                            scoring_criteria=search_profile["criteria"],
                            allow_source_less_discovery=False,
                        )
                    else:
                        discovery_jobs = discover(
                            store, origin, operation["entity_id"], check=check,
                            profile_version=params.get("profile_version"),
                        )
                        history_results = len(discovery_jobs)
            elif operation["kind"] == BROWSER_DIAGNOSTIC_KIND:
                diagnostic_outcome = run_browser_collection_diagnostic(
                    store,
                    operation,
                    check=check,
                    source_registry=source_registry,
                )
                state = diagnostic_outcome["state"]
                error = diagnostic_outcome["error"]
                collection_stop_reason = diagnostic_outcome["stop_reason"]
                collection_validation = diagnostic_outcome["collection_result"]
            elif operation["kind"] == "COMPANY_DISCOVER" and "aggregator_bootstrap" in operation["params"]:
                # Presence selects this restricted path even for malformed
                # markers. An unverified aggregator hint must never fall through
                # to a broader company-discovery handler.
                require_operation_global_switches(store, operation)
                from services.company_discovery.aggregator_bootstrap import bootstrap_schemas
                params = operation["params"]
                try:
                    schemas = bootstrap_schemas(params.get("aggregator_bootstrap_version"))
                except ValueError:
                    raise FixtureOperationDisabled() from None
                if (params.get("aggregator_bootstrap") != schemas[0]
                        or params.get("fetch_mode") != "PUBLIC_HTTPS"
                        or not params.get("discovery_request_id")
                        or any(key in params for key in (
                            "fixture_monitoring", "fixture_source_id", "fixture_native_acquisition",
                            "monitoring_source_id", "verification_policy", "verification_policy_override"))):
                    raise FixtureOperationDisabled()
                from services.company_discovery.aggregator_workflow import execute_aggregator_bootstrap
                result = execute_aggregator_bootstrap(
                    store, operation, check=check, total_timeout=min(90, timeout() - 5))
            elif operation["kind"] == "COMPANY_DISCOVER" and (
                    "fixture_monitoring" in params or "fixture_source_id" in params):
                # Presence selects the restricted handler even for a malformed
                # marker. It may never fall through to broad company discovery.
                if operation_mode != "FIXTURE":
                    raise FixtureOperationDisabled()
                paused_now = _discovery_pause_now(store, operation)
                if paused_now:
                    raise DiscoveryPaused(paused_now)
                require_operation_global_switches(store, operation)
                from services.company_discovery.fixture_monitoring import refresh_fixture_source
                try:
                    result = refresh_fixture_source(store, origin, operation, check=check)
                except ValueError as failure:
                    if str(failure) == COMPANY_PAUSED_CODE:
                        raise DiscoveryPaused(COMPANY_PAUSED_CODE) from None
                    raise
            elif operation["kind"] == "COMPANY_DISCOVER":
                params = operation["params"]
                try:
                    from services.company_discovery.verified_route_intents import (
                        validate_typed_route_dispatch,
                    )
                    from services.company_discovery.source_failure import (
                        validate_source_broken_dispatch,
                    )
                    with store.engine.connect() as authority_connection:
                        validate_typed_route_dispatch(authority_connection, operation)
                        source_broken_dispatch = validate_source_broken_dispatch(
                            authority_connection, store, operation)
                except ValueError as error:
                    raise PublicFetchError(str(error)) from None
                typed_route_dispatch = any(key in params for key in (
                    "verified_route_intent_id", "verified_route_intent_fingerprint",
                ))
                fixture_native = "fixture_native_acquisition" in params
                if fixture_native and (operation_mode != "FIXTURE" or not params.get("discovery_request_id")):
                    raise FixtureOperationDisabled()
                if (params.get("monitoring_source_id") or params.get("discovery_request_id")
                        or source_broken_dispatch):
                    if params.get("monitoring_source_id"):
                        from services.company_discovery.monitoring import authorize_rediscovery
                    if source_broken_dispatch:
                        from services.company_discovery.source_failure import (
                            authorize_source_broken_rediscovery,
                        )
                    cancellation_check = check
                    def check():
                        cancellation_check()
                        if source_broken_dispatch:
                            return authorize_source_broken_rediscovery(store, operation)
                        if params.get("monitoring_source_id"):
                            authorize_rediscovery(store, operation)
                        if params.get("discovery_request_id"):
                            return authorize_discovery_request(store, operation)
                    check()
                paused_now = _discovery_pause_now(store, operation)
                if paused_now:
                    raise DiscoveryPaused(paused_now)
                if not typed_route_profile_is_stale(store, operation):
                    require_operation_global_switches(store, operation)
                if operation_mode == "PERSONAL" or fixture_native:
                    # The existing request guard above revalidates native proof
                    # before client creation, on every read and at enrollment.
                    client = PublicCompanyClient(params["candidate"].get("company_website"), check=check, total_timeout=min(90, timeout()-5))
                else:
                    if params.get("fetch_mode") == "PUBLIC_HTTPS":
                        raise FixtureOperationDisabled()
                    client = MockClient(origin, check=check)
                try:
                    from services.company_discovery.search_intent import provider_for_profile
                    discovery_kwargs = dict(check=check, profile_id=params.get("profile_id"),
                                            search_provider=provider_for_profile(store, params.get("profile_id")),
                                            profile_version=params.get("profile_version"),
                                            operation_id=operation["id"])
                    if params.get("monitoring_source_id"):
                        from services.company_discovery.flywheel import MonitoredOperationContext
                        discovery_kwargs["preserve_source_id"] = params.get("monitoring_source_id")
                        discovery_kwargs["enrollment_guard"] = lambda connection: authorize_rediscovery(store, operation, connection=connection)
                        discovery_kwargs["monitored_operation"] = MonitoredOperationContext(
                            operation_id=operation["id"],
                            monitoring_revision=params.get("monitoring_revision"),
                        )
                    if params.get("discovery_request_id"):
                        def enrollment_guard(connection):
                            return authorize_discovery_request(
                                store, operation, connection=connection,
                            )
                        if typed_route_dispatch:
                            enrollment_guard.typed_route_intent = True
                        discovery_kwargs["enrollment_guard"] = enrollment_guard
                    if source_broken_dispatch:
                        from services.company_discovery.source_failure import SourceBrokenEnrollmentGuard
                        enrollment_guard = SourceBrokenEnrollmentGuard(store, operation)
                        discovery_kwargs["preserve_source_id"] = enrollment_guard.source_id
                        discovery_kwargs["enrollment_guard"] = enrollment_guard
                    result = discover_company_source(store, params["candidate"], client, **discovery_kwargs)
                finally:
                    client.close()
                if params.get("profile_id") and result.get("provider") == "mock-ats":
                    check()
                    discover(store, origin, params["profile_id"], check=check)
            elif operation["kind"] == "COMPANY_SOURCE_REFRESH":
                from services.company_discovery.monitoring import refresh_company_source
                result = refresh_company_source(store, operation, check=check)
            elif operation["kind"] == "APPLICATION_DRY_RUN":
                result = execute_controlled_dry_run(
                    store, Path(os.environ["MJOBS_OUTPUT_DIR"]), operation, check=check)
            elif operation["kind"] == "APPLICATION_FORM_REVIEW":
                route_url = operation["params"]["route_url"]

                def fetch_form_html(url):
                    check()
                    client = PublicCompanyClient(
                        url, check=check,
                        total_timeout=min(30, max(2, check.remaining_seconds())),
                    )
                    try:
                        response = client.get(url)
                        content_type = response.headers.get("content-type", "")
                        if (not client.allowed(str(response.url))
                                or content_type.split(";", 1)[0].strip().casefold() != "text/html"):
                            raise FormReviewError("FORM_REVIEW_CONTENT_TYPE_UNSUPPORTED")
                        return response.content
                    finally:
                        client.close()

                review_options = {}
                if application_registry is not DEFAULT_APPLICATION_ADAPTER_REGISTRY:
                    review_options["registry"] = application_registry
                result = handle_form_review(
                    store, operation, fetch_html=fetch_form_html, check=check,
                    observe_rendered_form=observe_rendered_form,
                    **review_options,
                )
            elif operation["kind"] == "PREPARE":
                prepared_application_id = _validated_resume_prepare_checkpoint(store, operation)
                if prepared_application_id is None:
                    preparation_options = {
                        "application_registry": application_registry,
                        "ai_evaluation_run_id": operation['params'].get('ai_evaluation_run_id'),
                        "expected_job_fingerprint": (operation["params"].get(
                            "preparation_priority") or {}).get("job_fingerprint"),
                        "check": check,
                        "profile_version": operation["params"].get("profile_version"),
                        "tailor_resume": operation["params"].get("tailor_resume", False),
                        "tailor_fact_ids": operation['params'].get('tailor_fact_ids'),
                        "tailor_fact_rewrites": operation['params'].get('tailor_fact_rewrites'),
                        "include_resume_contact": operation['params'].get(
                            'include_resume_contact', False),
                        "cover_letter_style": operation['params'].get(
                            'cover_letter_style', 'professional'),
                        "cover_letter_length": operation['params'].get(
                            'cover_letter_length', 'normal'),
                        "source_language": operation['params'].get('source_language', 'en'),
                        "document_language": operation['params'].get('document_language'),
                        "role_lens_id": operation['params'].get('role_lens_id'),
                        "expected_role_lens_version": operation['params'].get(
                            'expected_role_lens_version'),
                        "cover_letter_story_ids": operation['params'].get(
                            'cover_letter_story_ids'),
                        "cover_letter_story_job_fingerprint": operation['params'].get(
                            'cover_letter_story_job_fingerprint'),
                        "resume_story_ids": operation['params'].get('resume_story_ids'),
                        "resume_story_job_fingerprint": operation['params'].get(
                            'resume_story_job_fingerprint'),
                        "campaign_id": operation['params'].get('campaign_id'),
                        "campaign_configuration_version": operation['params'].get(
                            'campaign_configuration_version'),
                    }
                    if operation["params"].get("application_channel_fanout") is True:
                        route_ids = operation["params"].get(
                            "application_channel_route_ids")
                        if (not isinstance(route_ids, list) or len(route_ids) < 2
                                or any(not isinstance(route_id, str) or not route_id
                                       for route_id in route_ids)
                                or len(set(route_ids)) != len(route_ids)):
                            raise PreparationError(
                                "APPLICATION_CHANNEL_FANOUT_INVALID",
                                "The selected application channels must be reviewed again",
                            )
                        from services.dedupe.routes import (
                            application_channel_policy, load_job_routes,
                            route_channel_proof,
                        )
                        profile = store.profile(operation["entity_id"])
                        current_routes = {
                            route["id"]: route for route in load_job_routes(
                                store, operation["params"]["job_id"],
                                operation["entity_id"],
                            )
                        }
                        proofs = [
                            route_channel_proof(current_routes.get(route_id))
                            for route_id in route_ids
                        ]
                        if (application_channel_policy(profile)
                                != "SEPARATE_APPLICATIONS"
                                or any(proof is None for proof in proofs)
                                or len(set(proofs)) != len(proofs)):
                            raise PreparationError(
                                "APPLICATION_CHANNEL_FANOUT_STALE",
                                "The selected application channels changed; review them again",
                            )
                        application_ids = []
                        for route_id in route_ids:
                            check()
                            application_ids.append(prepare(
                                store, operation["params"]["job_id"],
                                operation["entity_id"],
                                Path(os.environ["MJOBS_OUTPUT_DIR"]),
                                route_mode="THIS_ROUTE", route_id=route_id,
                                **preparation_options,
                            ))
                        prepared_application_id = application_ids[0]
                    else:
                        prepared_application_id = prepare(
                            store, operation["params"]["job_id"],
                            operation["entity_id"],
                            Path(os.environ["MJOBS_OUTPUT_DIR"]),
                            route_mode=operation["params"].get("route_mode", "DEFAULT"),
                            route_id=operation["params"].get("route_id"),
                            **preparation_options,
                        )
            elif operation['kind'] == AI_EVALUATION_KIND:
                durable_ai_result = evaluate_for_operation(store, operation, check)
            elif operation["kind"] == COMPARISON_KIND:
                durable_comparison_result = compare_for_operation(
                    store, Path(os.environ["MJOBS_OUTPUT_DIR"]), operation, check)
            elif operation["kind"] == "RESUME_EXTRACT_QUEUED":
                durable_resume_result = extract_for_operation(
                    store, Path(os.environ["MJOBS_OUTPUT_DIR"]), operation, check)
            elif operation["kind"] == "APPLY_MOCK":
                validate_run_operation(store, operation)
                validate_resume_binding(store, operation)
                fixture_session_options = ({"fixture_browser_session": fixture_browser_session}
                                           if fixture_browser_session is not None else {})
                # Once the adapter starts, a pause can race physical actions.
                # Keep the existing manual-review outcome for that uncertain case.
                pause_resume_safe = False
                application = apply_mock(store, operation["entity_id"], origin, Path(os.environ["MJOBS_OUTPUT_DIR"]),
                           submit=operation["params"].get("submit", False), check=check,
                           debug_capture=os.environ.get("MJOBS_BROWSER_DEBUG_CAPTURE", "0") == "1",
                           request_id=operation_id,
                           expected_fingerprint=operation["params"].get("input_fingerprint"),
                           **fixture_session_options)
                if application["state"] not in ("CONFIRMED", "DRY_RUN_COMPLETE"):
                    state, error = "BLOCKED", application["state"]
                    canonical_error_category = application_failure_category(store, application)
            else:
                raise ValueError("Unsupported operation")
            # A completed synchronous stage may omit an internal checkpoint. Do
            # not report success after the operation budget expires. Application
            # confirmation is already authoritative and must remain visible.
            if (operation["kind"] != "APPLY_MOCK"
                    or application["state"] not in ("CONFIRMED", "SUBMISSION_UNCONFIRMED")):
                check()
            if records_search and history_results is not None:
                for profile_id in history_profiles:
                    # Profile matching counts are an independent read and keep
                    # their existing unknown-on-failure behavior.
                    if (isinstance(resumed_history_baseline, dict)
                            and type(resumed_history_baseline.get(profile_id)) is int):
                        history_counts[profile_id] = max(
                            0, len(_profile_job_ids(store, profile_id))
                            - resumed_history_baseline[profile_id],
                        )
                    else:
                        history_counts[profile_id] = len(
                            _profile_job_ids(store, profile_id)
                            - before_job_ids.get(profile_id, set())
                        )
        except BrowserProfileUnsafe as failure:
            # The durable APPLY_MOCK request remains owned and reviewable, but a
            # failed profile privacy admission is terminal BLOCKED, never retried.
            state, error = "BLOCKED", failure.code
        except AttemptConflict as failure:
            state, error = "BLOCKED", failure.code
        except ControlledDryRunError as failure:
            error = failure.code
            if error == "APPLICATION_AUTOMATION_PAUSED" and pause_resume_safe:
                state, pause_rescheduled = "QUEUED", True
            else:
                state = "BLOCKED"
        except RehearsalStoreError as failure:
            error = failure.code
            if (error == "APPLICATION_AUTOMATION_PAUSED"
                    and operation["kind"] == "APPLICATION_FORM_REVIEW"
                    and pause_resume_safe):
                state, pause_rescheduled = "QUEUED", True
            else:
                state = "BLOCKED"
        except GlobalAutomationSwitchDisabled as failure:
            state, error = "BLOCKED", failure.code
        except OperationTimedOut:
            state, error = "FAILED", "OPERATION_TIMEOUT"
            if collection_budget is not None:
                collection_stop_reason = error
        except OperationControlUnavailable:
            state, error = "BLOCKED", "OPERATION_CONTROL_UNAVAILABLE"
            if collection_budget is not None:
                collection_stop_reason = error
        except OperationCancelled:
            state, error = "CANCELLED", "CANCEL_REQUESTED"
            if collection_budget is not None:
                collection_stop_reason = error
        except DurableExtractionError as failure:
            state, error = "BLOCKED", failure.code
        except DurableComparisonError as failure:
            state, error = "BLOCKED", failure.code
        except (DurableEvaluationError, AIProviderError, AIProviderDisabled, StructuredOutputError) as failure:
            state, error = 'BLOCKED', ai_operation_error_category(getattr(failure, 'code', None))
            from services.ai.durable_evaluation import DurableEvaluationNotSentRetry
            if isinstance(failure, DurableEvaluationNotSentRetry):
                retry_failure = failure
        except ComparisonUnavailable:
            state, error = "BLOCKED", "COMPARISON_INPUT_UNAVAILABLE"
        except PublicFetchError as failure:
            state, error = "BLOCKED", failure.code
            retry_failure = failure
        except FixtureOperationDisabled:
            state, error = "BLOCKED", "FIXTURE_OPERATION_DISABLED"
        except BrowserDiagnosticError as failure:
            state, error = "BLOCKED", failure.code
        except FixtureSearchUnavailable as failure:
            state, error = "BLOCKED", failure.code
            malformed_campaign_history_suppressed = bool(
                getattr(failure, "malformed_campaign_snapshot", False)
            )
        except SourceCollectionContractError as failure:
            state, error = "BLOCKED", failure.code
            collection_stop_reason = failure.stop_reason
            result = failure.collection_result
            collection_validation = ({
                "code": result.code,
                "observed_count": result.observed_count,
                "tail_matches": result.tail_matches,
            } if result is not None else None)
        except DiscoveryPaused as failure:
            state, error = "FAILED", failure.code
        except QueuePaused as failure:
            state, error = "FAILED", failure.code
        except Exception as failure:
            retry_failure = failure
            state, error = "FAILED", failure.code if isinstance(
                failure, (SourceError, PreparationError, FormReviewError, ApplicationValidationError)
            ) else _classify_unexpected_failure(failure)
            if isinstance(failure, PreparationError):
                canonical_error_category = operation_error_category(failure.code) or "DOCUMENT_ERROR"
            elif isinstance(failure, UploadIntegrityError):
                canonical_error_category = "UPLOAD_FAILED"
            if collection_budget is not None:
                collection_stop_reason = error
            history_counts = {}
        # Duplicate count is a scalar from the completed collector result. Keep
        # that scalar even when a later step fails, without another DB query.
        # New-job profile lookup remains inside the guarded execution above.
        if records_search and history_results is not None:
            for profile_id in history_profiles:
                history_counts.setdefault(profile_id, None)
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            verify_terminal_candidate = False
            if operation['kind'] == 'COMPANY_SOURCE_REFRESH':
                from services.company_discovery.monitoring import (
                    is_verify_terminal_candidate, lock_verify_monitor_rows,
                    release_verify_monitor_pointer,
                )
                verify_terminal_candidate = is_verify_terminal_candidate(connection, operation)
                if verify_terminal_candidate:
                    lock_verify_monitor_rows(connection, operation['entity_id'])
            current = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id).with_for_update()).mappings().one()
            if verify_terminal_candidate and (current['kind'] != operation['kind']
                    or current['entity_id'] != operation['entity_id']):
                return {"operation_id": operation_id, "status": "OWNERSHIP_EXPIRED"}
            if current["state"] != "RUNNING" or current["attempt_count"] != operation["attempt_count"]:
                return {"operation_id": operation_id, "status": "OWNERSHIP_EXPIRED"}
            if not current["lease_expires_at"] or current["lease_expires_at"] <= now():
                return {"operation_id": operation_id, "status": "OWNERSHIP_EXPIRED"}
            if campaign_request is not None:
                if current["kind"] != operation["kind"] or current["entity_id"] != operation["entity_id"]:
                    return {"operation_id": operation_id, "status": "OWNERSHIP_EXPIRED"}
                # Compare the locked operation, not live search settings. Later
                # edits govern the next admission. JSON distinguishes true from 1.
                if (json.dumps(current["params"], sort_keys=True)
                        != json.dumps(campaign_request, sort_keys=True)):
                    state, error, retry_failure = "BLOCKED", "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID", None
                    pause_rescheduled = False
                    malformed_campaign_history_suppressed = True
            if current["cancel_requested"] and operation["kind"] != "APPLY_MOCK":
                state, error, retry_failure = "CANCELLED", "CANCEL_REQUESTED", None
                pause_rescheduled = False
                if collection_budget is not None:
                    collection_stop_reason = error
            # A receipt transaction already committed its complete result.
            # This follows the state/attempt fence above: a stale worker may
            # never acknowledge a newer owner, even when a receipt exists.
            result_saved = company_refresh_saved(connection, current) or dry_run_saved(connection, current)
            if operation["kind"] == "APPLICATION_FORM_REVIEW":
                from workers.application_form_review import form_review_saved

                result_saved = form_review_saved(connection, current)
            if result_saved:
                state, error, retry_failure = "COMPLETED", None, None
                pause_rescheduled = False
            resume_result = None
            if operation["kind"] == "APPLY_MOCK" and state == "COMPLETED":
                try:
                    resume_result = complete_resume_result(store, connection, current)
                except AttemptConflict as failure:
                    state, error = "BLOCKED", failure.code
            if operation['kind'] == AI_EVALUATION_KIND and state == 'COMPLETED':
                current_profile_version = connection.execute(select(m.profiles.c.version).where(
                    m.profiles.c.id == operation['entity_id']).with_for_update()).scalar_one()
                if durable_ai_result is None or current_profile_version != durable_ai_result[0]['profile_version']:
                    state, error = 'BLOCKED', ai_operation_error_category('AI_EVALUATION_PROFILE_CHANGED')
                else:
                    from services.ai.durable_evaluation import require_snapshot_jobs, require_snapshot_credentials
                    try:
                        require_snapshot_jobs(connection, durable_ai_result[0])
                        require_snapshot_credentials(connection, operation['entity_id'], durable_ai_result[0])
                    except DurableEvaluationError as failure:
                        state, error = 'BLOCKED', ai_operation_error_category(failure.code)
            finished_at = now()
            v2_bootstrap = (operation['kind'] == 'COMPANY_DISCOVER'
                and operation['params'].get('aggregator_bootstrap') == 'AGGREGATOR_BOOTSTRAP_PENDING_V2')
            # V2 is a single bounded attempt. A transport 503/Retry-After or
            # transient DNS result must not enter the generic discovery retry
            # policy, create next_attempt_at, or revive this pending grant.
            if v2_bootstrap and state == 'FAILED':
                state = 'BLOCKED'
            retry = None
            if not v2_bootstrap:
                retry = ai_not_sent_retry_plan(connection, operation, retry_failure, finished_at)
                if retry is None:
                    retry = discovery_retry_plan(connection, operation, retry_failure, finished_at)
            if retry is not None and deadline is not None and time.monotonic() >= deadline:
                # The fenced operation and any committed receipt now have
                # precedence. Recheck the monotonic deadline only for a failure
                # the discovery policy would actually retry, immediately before
                # applying that retry plan.
                state, error, retry_failure = "FAILED", "OPERATION_TIMEOUT", None
                retry = None
                history_counts = {}
                if collection_budget is not None:
                    collection_stop_reason = error
            if (operation["kind"] == "DISCOVER" and state in {"FAILED", "BLOCKED"}
                    and not pause_rescheduled):
                paused_now = None
                if error == "SOURCE_DISABLED":
                    candidate_pause = discovery_pause_reason(
                        store, connection, operation["kind"], operation["entity_id"], operation["params"])
                    if candidate_pause == "SOURCE_PAUSED":
                        paused_now = candidate_pause
                elif error in {"DISCOVER_SEARCH_PROFILE_DISABLED", "SAVED_SEARCH_PAUSED"}:
                    paused_now = saved_search_pause_reason(connection, operation["params"])
                if paused_now is not None:
                    # A source or saved search paused mid-run requeues. The original failure is audited
                    # first so the evidence survives the resume.
                    store._audit(connection, operation_id, "DISCOVER_PAUSED_AFTER_FAILURE", {
                        "original_error": error, "pause_reason": paused_now,
                        "attempt_count": int(operation["attempt_count"]),
                    })
                    state, error, pause_rescheduled, retry = "QUEUED", paused_now, True, None
            if (operation["kind"] in {"COMPANY_DISCOVER", "COMPANY_SOURCE_REFRESH"}
                    and state in {"FAILED", "BLOCKED"}
                    and not pause_rescheduled and error == COMPANY_PAUSED_CODE):
                audit_action = (
                    "COMPANY_SOURCE_REFRESH_PAUSED"
                    if operation["kind"] == "COMPANY_SOURCE_REFRESH"
                    else "COMPANY_DISCOVER_PAUSED"
                )
                store._audit(connection, operation_id, audit_action, {
                    "original_error": error, "pause_reason": COMPANY_PAUSED_CODE,
                    "attempt_count": int(operation["attempt_count"]),
                })
                state, error, pause_rescheduled, retry = "QUEUED", COMPANY_PAUSED_CODE, True, None
            if (operation["kind"] in QUEUE_PAUSE_KINDS
                    and state in {"FAILED", "BLOCKED"}
                    and not pause_rescheduled
                    and error in QUEUE_PAUSE_CODES):
                paused_now = queue_pause_reason(
                    store, connection, operation["kind"],
                    operation["entity_id"], operation["params"],
                    operation_id=operation_id,
                )
                if paused_now is not None:
                    store._audit(connection, operation_id, "OPERATION_PAUSED_BY_SWITCH", {
                        "original_error": error, "pause_reason": paused_now,
                        "attempt_count": int(operation["attempt_count"]),
                    })
                    state, error, pause_rescheduled, retry = "QUEUED", paused_now, True, None
            if retry is not None:
                state, error = "QUEUED", retry["error"]
            if state == "FAILED":
                state = "DEAD_LETTERED"
                error = error or "OPERATION_FAILED"
            canonical_error_category = (None if state in {"COMPLETED", "CANCELLED"} else
                canonical_error_category or operation_error_category(error))
            values = {"state": state, "error": error, "lease_expires_at": None,
                      "updated_at": finished_at,
                      "current_step": ("COMPLETED" if state == "COMPLETED" else
                                       "PAUSED" if pause_rescheduled else "FINALIZING"),
                      "completed_at": None if retry is not None or pause_rescheduled else finished_at,
                      "next_attempt_at": None,
                      "recovery_metadata": ({"action": "NONE"} if state == "COMPLETED" else
                                            {"action": "RESUME"} if pause_rescheduled else
                                            {"action": "MANUAL_REVIEW"} if state in {"DEAD_LETTERED", "BLOCKED"} else {})}
            current_params = current["params"] if isinstance(current.get("params"), dict) else {}
            params_update = None
            if state == "QUEUED" and collection_checkpoint is not None:
                params_update = {
                    **current_params,
                    _RESUME_COLLECTION_CHECKPOINT: collection_checkpoint,
                }
            if (state == "QUEUED" and pause_rescheduled
                    and operation["kind"] == "PREPARE"
                    and prepared_application_id is not None):
                base_params = params_update if params_update is not None else current_params
                params_update = {
                    **base_params,
                    _RESUME_PREPARE_CHECKPOINT: {
                        "application_id": prepared_application_id,
                    },
                }
            effective_params = params_update if params_update is not None else current_params
            internal_checkpoints = {
                _RESUME_COLLECTION_CHECKPOINT, _RESUME_PREPARE_CHECKPOINT,
            }
            if (state in {"COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "DEAD_LETTERED"}
                    and internal_checkpoints.intersection(effective_params)):
                params_update = {
                    key: value for key, value in effective_params.items()
                    if key not in internal_checkpoints
                }
                effective_params = params_update
            if resume_result is not None:
                params_update = {**effective_params, "resume_result": resume_result}
            if params_update is not None:
                values["params"] = params_update
            if retry is not None:
                values.update(retry, current_step="RETRY_WAIT", retry_count=operation["retry_count"] + 1)
            if result_saved:
                values['cancel_requested'] = False
            if state == "COMPLETED":
                values["progress"] = 100
            if state == "DEAD_LETTERED":
                values["dead_lettered_at"] = finished_at
            if canonical_error_category is not None:
                values["recovery_metadata"] = {**values["recovery_metadata"],
                                               "error_category": canonical_error_category}
            changed = connection.execute(update(m.operations).where(m.operations.c.id == operation_id,
                m.operations.c.state == "RUNNING", m.operations.c.attempt_count == operation["attempt_count"]).values(**values))
            if changed.rowcount != 1:
                return {"operation_id": operation_id, "status": "OWNERSHIP_EXPIRED"}
            if (verify_terminal_candidate and not result_saved
                    and state in {"CANCELLED", "FAILED", "BLOCKED", "DEAD_LETTERED"}):
                release_verify_monitor_pointer(connection, current, state, operation['attempt_count'])
            if operation["kind"] == "RESUME_EXTRACT_QUEUED" and state == "COMPLETED":
                if durable_resume_result is None:
                    raise RuntimeError("Completed resume extraction has no result")
                persist_result(connection, operation, durable_resume_result)
            if operation["kind"] == COMPARISON_KIND and state == "COMPLETED":
                if durable_comparison_result is None or not complete_result(connection, operation, durable_comparison_result):
                    raise RuntimeError("Completed uploaded comparison has no fenced result")
            if operation['kind'] == AI_EVALUATION_KIND and state == 'COMPLETED':
                if durable_ai_result is None:
                    raise RuntimeError('Completed AI evaluation has no result')
                complete_evaluation(store, connection, operation, durable_ai_result)
            terminal_payload = {"state": state, "error": error,
                                "attempt_count": int(operation["attempt_count"]),
                                "error_category": canonical_error_category}
            if operation["kind"] == "COMPANY_DISCOVER":
                terminal_payload["company_discovery_budget"] = {
                    "stop_reason": error or state,
                    "budget_consumed_ms": max(
                        0, int(round((time.monotonic() - started_at) * 1000))),
                }
            if collection_budget is not None and collection_started_at is not None:
                terminal_payload["collection_budget"] = {
                    "stop_reason": collection_stop_reason or state,
                    "budget_consumed_ms": max(
                        0, int(round((time.monotonic() - collection_started_at) * 1000))),
                    "max_pages": collection_budget.maximum,
                    "pages_consumed": collection_budget.consumed,
                    "collection_result": collection_validation,
                }
            store._audit(connection, operation_id,
                         "OPERATION_RETRY_SCHEDULED" if retry else
                         "OPERATION_DEAD_LETTERED" if state == "DEAD_LETTERED" else "OPERATION_ATTEMPT_FINISHED",
                         terminal_payload)
            if operation["kind"] == BROWSER_DIAGNOSTIC_KIND:
                record_diagnostic_result_audit(
                    connection,
                    store,
                    operation=current,
                    state=state,
                    error=error,
                    error_category=canonical_error_category,
                    diagnostic_outcome=diagnostic_outcome,
                    elapsed_ms=max(0, int(round((time.monotonic() - started_at) * 1000))),
                )
            # Search-history persistence validates campaign snapshots; malformed
            # input has no valid negative history row. The fixed operation
            # terminal receipt above remains the canonical refusal evidence.
            if records_search and not malformed_campaign_history_suppressed:
                for profile_id in history_profiles:
                    new_count = history_counts.get(profile_id)
                    duplicate_count = history_duplicate_count if history_results is not None else None
                    history_operation = {
                        **operation, "entity_id": profile_id, "state": state,
                        "error": error, "updated_at": finished_at,
                        "dead_lettered_at": finished_at if state == "DEAD_LETTERED" else None,
                    }
                    history_record = build_search_history_record(
                        history_operation,
                        {
                            "source": history_source,
                            "query": history_query,
                            "filters": history_filters,
                            "started_at": search_started_at,
                            "finished_at": finished_at,
                            "results": history_results,
                            "new_jobs": new_count,
                            "duplicates": duplicate_count,
                            "posting_activity": history_posting_activity,
                        },
                    )
                    if history_record is not None:
                        if state == "COMPLETED" and campaign_evaluation is not None:
                            _persist_campaign_evaluation(
                                store, connection, history_record, campaign_evaluation,
                            )
                        record_search_history(
                            store, history_record, connection=connection,
                        )
            if (state == "DEAD_LETTERED" and operation["kind"] == "PREPARE"
                    and isinstance(operation["params"].get("job_id"), str)):
                record_application_preparation_event(
                    connection, "APPLICATION_FAILED", operation["entity_id"],
                    operation["params"]["job_id"], operation_id)
        try:
            if (operation["kind"] == "DISCOVER"
                    and (state == "CANCELLED"
                         or (state == "DEAD_LETTERED" and error == "OPERATION_TIMEOUT"))):
                # The terminal interruption is already durable. Optional source
                # context enrichment must not extend its public time bound while
                # a loaded database services this second lookup.
                context = {}
            elif operation["kind"] == "COMPANY_SOURCE_REFRESH":
                context = _resolve_company_source_company_id(store, operation, full_context=True)
            else:
                context = _resolve_application_log_context(store, operation)
        except Exception:
            # Enrichment is read-only and best effort after durable persistence.
            # Never log database diagnostics or alter/replay a completed operation.
            context = {}
        logged_operation = {**operation, "log_context": context}
        log_operation_finished(logged_operation, state, error, time.monotonic() - started_at)
        # Preserve the legacy diagnostic field for existing queue consumers;
        # new callers use the explicit structured failure, as the public API does.
        return {"operation_id": operation_id,
                "status": "PAUSED" if pause_rescheduled else state, "error_category": error,
                "failure": ({"code": error, "category": canonical_error_category}
                            if error is not None else None)}
    finally:
        if local_cancellation is not None:
            unregister_operation_cancellation(operation_id, local_cancellation)
        store.engine.dispose()


def _resolve_application_log_context(store, operation):
    """Compatibility seam for post-persistence operation context resolution."""
    from workers.operation_log_context import resolve_operation_log_context

    return resolve_operation_log_context(store, operation)


def _resolve_company_source_company_id(store, operation, *, full_context=False):
    """Compatibility lookup using the same validated read-only projection."""
    if operation.get("kind") != "COMPANY_SOURCE_REFRESH":
        return None
    context = _resolve_application_log_context(store, operation)
    return context if full_context else context.get("company_id")
