"""Continuous-pipeline form fill, validation, confirmation, and tracking.

Strictly scoped to ``FIXTURE`` workspace mode and ``MOCK`` applications backed
by local ``mock-ats`` routes. External submission remains OFF everywhere
(``external_submission_enabled: False``). Every existing review, fingerprint,
rule-gate, pause, automation-mode, and explicit-confirmation safeguard stays
enforced without modification.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.ai.durable_evaluation import DurableEvaluationError
from services.applications.attempt_history import (
    AttemptConflict,
    attempt_id_for_request,
    input_fingerprint,
    read_attempt_history,
)
from services.applications.rule_gate import evaluate_application_rules
from services.applications.run_requests import current_input_snapshot, queue_mock_run
from services.discovery.pipeline_review import _parent
from services.tracking.applications import (
    PIPELINE_STATUSES,
    read_application_tracking,
    set_application_pipeline_status,
)

ACTION_MOCK_RUN_LINKED = "PIPELINE_MOCK_RUN_LINKED"
ACTION_TRACKING_LINKED = "PIPELINE_TRACKING_LINKED"

FORM_FILL_PHASES = (
    "NAVIGATE",
    "DETECT_FORM",
    "UPLOAD_RESUME",
    "FILL_CONTACT",
    "FILL_LOCATION",
    "ANSWER_STANDARD",
    "ANSWER_CUSTOM",
)
VALIDATION_PHASES = ("VALIDATE",)
CONFIRMATION_PHASES = ("SUBMIT", "VERIFY_CONFIRMATION")
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})


def _is_local_mock_source(source: str | None) -> bool:
    if not isinstance(source, str) or not source:
        return False
    if source == "mock-board":
        return True
    try:
        parsed = urlsplit(source)
    except ValueError:
        return False
    return parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS


def _job_linked_to_discovery(connection, job_id: str, params: dict) -> bool:
    source_id = params.get("source_id")
    if source_id:
        rows = connection.execute(
            select(m.posting_value_candidates.c.normalized)
            .select_from(
                m.posting_value_candidates.join(
                    m.postings,
                    m.postings.c.id == m.posting_value_candidates.c.posting_id,
                )
            )
            .where(m.postings.c.job_id == job_id)
        ).scalars()
        for normalized in rows:
            attrs = (normalized or {}).get("attributes") if isinstance(normalized, dict) else None
            if isinstance(attrs, dict) and attrs.get("source_id") == source_id:
                return True
        return False
    sources = connection.execute(
        select(m.postings.c.source).where(m.postings.c.job_id == job_id)
    ).scalars()
    return any(_is_local_mock_source(source) for source in sources)


def _require_mock_application_in_discovery(connection, profile_id: str,
                                           application_id: str, params: dict) -> dict:
    application = connection.execute(
        select(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id,
        )
    ).mappings().one_or_none()
    if application is None:
        raise NoResultFound("APPLICATION_NOT_FOUND")
    if application["target"] != "MOCK":
        raise DurableEvaluationError("PIPELINE_TARGET_UNSUPPORTED")
    route = connection.execute(
        select(m.routes).where(m.routes.c.id == application["route_id"])
    ).mappings().one_or_none()
    if route is None or route["provider"] != "mock-ats":
        raise DurableEvaluationError("PIPELINE_ROUTE_UNSUPPORTED")
    if not _job_linked_to_discovery(connection, application["job_id"], params):
        raise DurableEvaluationError("PIPELINE_JOB_NOT_FROM_DISCOVERY")
    return dict(application)


def _completed_phases(steps: list[str] | None) -> set[str]:
    if not isinstance(steps, list):
        return set()
    return {
        item.split(":", 1)[0]
        for item in steps
        if isinstance(item, str) and item.endswith(":COMPLETED")
    }


def _extract_confirmation(application: dict) -> tuple[str | None, int | None]:
    confirmation = application.get("confirmation")
    if not isinstance(confirmation, dict):
        return None, None
    reference = confirmation.get("reference_number")
    count = confirmation.get("submission_count")
    if not isinstance(reference, str) or not reference:
        reference = None
    if type(count) is not int:
        count = None
    return reference, count


def queue_pipeline_mock_run(
    store,
    profile_id: str,
    discovery_operation_id: str,
    application_id: str,
    *,
    request_id: str,
    submit: bool = False,
    confirm_mock_submission: bool = False,
    expected_input_fingerprint: str | None = None,
    environ=None,
) -> dict:
    """Queue form fill/validation (or one confirmed mock submit) in a continuous pipeline."""
    params = _parent(store, profile_id, discovery_operation_id)
    store.assert_workspace_mode("FIXTURE")
    if type(submit) is not bool:
        raise AttemptConflict("APPLICATION_RUN_MODE_INVALID")
    if type(confirm_mock_submission) is not bool:
        raise DurableEvaluationError("PIPELINE_MOCK_CONFIRMATION_REQUIRED")
    if submit is True and confirm_mock_submission is not True:
        raise DurableEvaluationError("PIPELINE_MOCK_CONFIRMATION_REQUIRED")

    mode = "MOCK_SUBMISSION" if submit else "DRY_RUN"
    audit_id = identity("pipeline-mock-run", discovery_operation_id, application_id, request_id)
    with store.engine.begin() as connection:
        application = _require_mock_application_in_discovery(
            connection, profile_id, application_id, params
        )
        existing_link = connection.execute(
            select(m.audit).where(m.audit.c.id == audit_id)
        ).mappings().one_or_none()
        if existing_link is not None:
            payload = existing_link["payload"] if isinstance(existing_link["payload"], dict) else {}
            if (
                existing_link["entity_id"] != discovery_operation_id
                or existing_link["action"] != ACTION_MOCK_RUN_LINKED
                or payload.get("profile_id") != profile_id
                or payload.get("application_id") != application_id
                or payload.get("job_id") != application["job_id"]
                or payload.get("mode") != mode
                or payload.get("request_id") != request_id
            ):
                raise DurableEvaluationError("PIPELINE_MOCK_RUN_REQUEST_REUSED")
        if expected_input_fingerprint is not None:
            snapshot = current_input_snapshot(connection, application, submit=submit)
            if input_fingerprint(snapshot) != expected_input_fingerprint:
                raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
        job = connection.execute(
            select(m.jobs).where(m.jobs.c.id == application["job_id"])
        ).mappings().one()
        match = connection.execute(
            select(m.matches).where(
                m.matches.c.profile_id == profile_id,
                m.matches.c.job_id == application["job_id"],
                m.matches.c.profile_version == application["profile_version"],
            ).order_by(m.matches.c.id.desc()).limit(1)
        ).mappings().one_or_none()
        decision = evaluate_application_rules(
            connection, application, dict(job), dict(match) if match is not None else {}, environ
        )
    # Commit any APPLICATION_RULES_EVALUATED audit receipt before refusing.
    if decision is not None and not decision.allowed:
        raise DurableEvaluationError(
            decision.reasons[0] if decision.reasons else "APPLICATION_RULES_DENIED"
        )

    run_result = queue_mock_run(
        store,
        profile_id,
        application_id,
        submit=submit,
        request_id=request_id,
    )
    payload = {
        "profile_id": profile_id,
        "application_id": application_id,
        "job_id": application["job_id"],
        "operation_id": run_result["operation_id"],
        "request_id": request_id,
        "mode": mode,
        "external_submission_enabled": False,
    }
    with store.engine.begin() as connection:
        existing_link = connection.execute(
            select(m.audit).where(m.audit.c.id == audit_id)
        ).mappings().one_or_none()
        if existing_link is None:
            upsert(connection, m.audit, {
                "id": audit_id,
                "entity_id": discovery_operation_id,
                "action": ACTION_MOCK_RUN_LINKED,
                "timestamp": now(),
                "payload": payload,
            })
        elif existing_link["payload"] != payload:
            raise DurableEvaluationError("PIPELINE_MOCK_RUN_REQUEST_REUSED")
    return {
        "discovery_operation_id": discovery_operation_id,
        "application_id": application_id,
        "job_id": application["job_id"],
        "mode": mode,
        **run_result,
        "external_submission_enabled": False,
    }


def record_pipeline_tracking(
    store,
    profile_id: str,
    discovery_operation_id: str,
    application_id: str,
    *,
    request_id: str,
    status: str | None = None,
    user_reported: bool = False,
) -> dict:
    """Record durable tracking for a confirmed local mock application.

    Never fabricates ``USER_REPORTED`` attribution: a manual pipeline status is
    persisted through ``set_application_pipeline_status`` only when
    ``user_reported=True`` is supplied explicitly by the caller.
    """
    params = _parent(store, profile_id, discovery_operation_id)
    store.assert_workspace_mode("FIXTURE")
    if type(user_reported) is not bool:
        raise DurableEvaluationError("PIPELINE_TRACKING_USER_CONFIRMATION_REQUIRED")
    if status is not None:
        if not isinstance(status, str) or status not in PIPELINE_STATUSES:
            raise ValueError("Unsupported application pipeline status")
        if user_reported is not True:
            raise DurableEvaluationError("PIPELINE_TRACKING_USER_CONFIRMATION_REQUIRED")
    elif user_reported is True:
        raise ValueError("Manual pipeline status is required when user_reported is true")

    with store.engine.connect() as connection:
        application = _require_mock_application_in_discovery(
            connection, profile_id, application_id, params
        )
    if application["state"] != "CONFIRMED":
        raise DurableEvaluationError("PIPELINE_CONFIRMATION_REQUIRED")
    reference, submission_count = _extract_confirmation(application)
    if not reference or submission_count != 1:
        raise DurableEvaluationError("PIPELINE_CONFIRMATION_REQUIRED")

    tracking_status = status if status is not None else "CONFIRMED"
    tracking_attribution = "USER_REPORTED" if user_reported else "MOCK_CONFIRMATION"
    payload = {
        "profile_id": profile_id,
        "application_id": application_id,
        "job_id": application["job_id"],
        "request_id": request_id,
        "application_state": "CONFIRMED",
        "confirmation_reference": reference,
        "pipeline_tracking_status": tracking_status,
        "pipeline_tracking_attribution": tracking_attribution,
        "external_submission_enabled": False,
    }
    audit_id = identity("pipeline-tracking", discovery_operation_id, application_id, request_id)
    replayed = False
    with store.engine.connect() as connection:
        existing = connection.execute(
            select(m.audit).where(m.audit.c.id == audit_id)
        ).mappings().one_or_none()
        if existing is not None:
            if (
                existing["entity_id"] != discovery_operation_id
                or existing["action"] != ACTION_TRACKING_LINKED
                or existing["payload"] != payload
            ):
                raise DurableEvaluationError("PIPELINE_TRACKING_REQUEST_REUSED")
            replayed = True

    if not replayed and status is not None and user_reported is True:
        set_application_pipeline_status(
            store, profile_id, application_id, status, request_id
        )

    if not replayed:
        with store.engine.begin() as connection:
            existing = connection.execute(
                select(m.audit).where(m.audit.c.id == audit_id)
            ).mappings().one_or_none()
            if existing is None:
                upsert(connection, m.audit, {
                    "id": audit_id,
                    "entity_id": discovery_operation_id,
                    "action": ACTION_TRACKING_LINKED,
                    "timestamp": now(),
                    "payload": payload,
                })
            elif existing["payload"] != payload:
                raise DurableEvaluationError("PIPELINE_TRACKING_REQUEST_REUSED")
            else:
                replayed = True

    return {
        "discovery_operation_id": discovery_operation_id,
        "application_id": application_id,
        "job_id": application["job_id"],
        "replayed": replayed,
        "application_state": "CONFIRMED",
        "confirmation_reference": reference,
        "pipeline_tracking_status": tracking_status,
        "pipeline_tracking_attribution": tracking_attribution,
        "tracking": read_application_tracking(store, profile_id, application_id),
        "external_submission_enabled": False,
    }


def _has_reviewed_preparation(connection, profile_id, params, evaluation_ids):
    """A reviewed application can be prepared without ever starting a mock run."""
    if not evaluation_ids:
        return False
    run_id = m.audit.c.payload["preparation_config"]["ai_evaluation_run_id"].as_string()
    jobs = connection.execute(
        select(m.applications.c.job_id)
        .join(m.audit, m.audit.c.entity_id == m.applications.c.id)
        .where(
            m.applications.c.profile_id == profile_id,
            m.audit.c.action == "DOCUMENTS_PREPARED",
            run_id.in_(evaluation_ids),
        ).distinct()
    ).scalars()
    return any(_job_linked_to_discovery(connection, job_id, params) for job_id in jobs)


def read_pipeline_flow(store, profile_id: str, discovery_operation_id: str) -> dict:
    """Return durable stage status from discovery through tracking for one pipeline run."""
    params = _parent(store, profile_id, discovery_operation_id)
    with store.engine.connect() as connection:
        audit_rows = list(connection.execute(
            select(m.audit.c.action, m.audit.c.payload)
            .where(
                m.audit.c.entity_id == discovery_operation_id,
                m.audit.c.action.in_((
                    "PIPELINE_EVALUATION_REQUESTED",
                    ACTION_MOCK_RUN_LINKED,
                    ACTION_TRACKING_LINKED,
                )),
            )
            .order_by(m.audit.c.timestamp.asc(), m.audit.c.id.asc())
        ).mappings())
        eval_events = [
            row["payload"] for row in audit_rows
            if row["action"] == "PIPELINE_EVALUATION_REQUESTED"
            and isinstance(row["payload"], dict)
            and row["payload"].get("profile_id") == profile_id
        ]
        run_events = [
            row["payload"] for row in audit_rows
            if row["action"] == ACTION_MOCK_RUN_LINKED
            and isinstance(row["payload"], dict)
            and row["payload"].get("profile_id") == profile_id
        ]
        tracking_events = [
            row["payload"] for row in audit_rows
            if row["action"] == ACTION_TRACKING_LINKED
            and isinstance(row["payload"], dict)
            and row["payload"].get("profile_id") == profile_id
        ]
        op_ids = {
            event["operation_id"]
            for event in (*eval_events, *run_events)
            if isinstance(event.get("operation_id"), str)
        }
        op_states = {}
        if op_ids:
            op_states = {
                row["id"]: row["state"]
                for row in connection.execute(
                    select(m.operations.c.id, m.operations.c.state)
                    .where(m.operations.c.id.in_(op_ids))
                ).mappings()
            }
        completed_evaluations = {
            event["operation_id"] for event in eval_events
            if isinstance(event.get("operation_id"), str)
            and op_states.get(event["operation_id"]) == "COMPLETED"
        }
        app_ids = sorted({
            event["application_id"]
            for event in (*run_events, *tracking_events)
            if isinstance(event.get("application_id"), str)
        })
        applications = {}
        if app_ids:
            applications = {
                row["id"]: dict(row)
                for row in connection.execute(
                    select(m.applications).where(
                        m.applications.c.profile_id == profile_id,
                        m.applications.c.id.in_(app_ids),
                    )
                ).mappings()
            }

        prepared = bool(applications) or _has_reviewed_preparation(
            connection, profile_id, params, completed_evaluations)

    evaluations = [
        {
            "operation_id": event.get("operation_id"),
            "request_id": event.get("request_id"),
            "state": op_states.get(event.get("operation_id")),
        }
        for event in eval_events
    ]

    attempts_by_app = {}
    for app_id in applications:
        attempts_by_app[app_id] = read_attempt_history(store, profile_id, app_id)["attempts"]

    mock_runs = []
    form_fill_done = False
    validation_done = False
    confirmation_verified = False
    for event in run_events:
        app_id = event.get("application_id")
        op_id = event.get("operation_id")
        attempts = attempts_by_app.get(app_id, [])
        expected_attempt_id = (
            attempt_id_for_request(app_id, op_id)
            if isinstance(app_id, str) and isinstance(op_id, str)
            else None
        )
        matched = next(
            (item for item in attempts if item.get("attempt_id") == expected_attempt_id),
            None,
        )
        completed = _completed_phases(matched.get("steps") if matched else None)
        run_form_fill = all(phase in completed for phase in FORM_FILL_PHASES)
        run_validation = all(phase in completed for phase in VALIDATION_PHASES)
        run_confirmation = all(phase in completed for phase in CONFIRMATION_PHASES)
        form_fill_done = form_fill_done or run_form_fill
        validation_done = validation_done or run_validation
        confirmation_verified = confirmation_verified or run_confirmation
        mock_runs.append({
            "application_id": app_id,
            "job_id": event.get("job_id"),
            "operation_id": op_id,
            "request_id": event.get("request_id"),
            "mode": event.get("mode"),
            "operation_state": op_states.get(op_id),
            "attempt_state": matched.get("state") if matched else None,
            "form_fill_completed": run_form_fill,
            "validation_completed": run_validation,
            "confirmation_verified": run_confirmation,
            "external_submission_enabled": False,
        })

    confirmations = []
    for app_id, application in applications.items():
        if application["state"] == "CONFIRMED":
            reference, count = _extract_confirmation(application)
            confirmations.append({
                "application_id": app_id,
                "job_id": application["job_id"],
                "state": application["state"],
                "confirmation_reference": reference,
                "submission_count": count,
            })

    tracking = []
    for event in tracking_events:
        app_id = event.get("application_id")
        current_tracking = (
            read_application_tracking(store, profile_id, app_id)
            if app_id in applications
            else None
        )
        tracking.append({
            "application_id": app_id,
            "job_id": event.get("job_id"),
            "request_id": event.get("request_id"),
            "confirmation_reference": event.get("confirmation_reference"),
            "pipeline_tracking_status": event.get("pipeline_tracking_status"),
            "pipeline_tracking_attribution": event.get("pipeline_tracking_attribution"),
            "manual_tracking": current_tracking,
        })

    return {
        "discovery_operation_id": discovery_operation_id,
        "profile_id": profile_id,
        "source_id": params.get("source_id"),
        "search_profile_id": params.get("search_profile_id"),
        "evaluations": evaluations,
        "mock_runs": mock_runs,
        "confirmations": confirmations,
        "tracking": tracking,
        "stage_status": {
            "discovery": True,
            "evaluation": bool(completed_evaluations),
            "preparation": prepared,
            "form_fill": form_fill_done,
            "validation": validation_done,
            "confirmation": bool(confirmations) and confirmation_verified,
            "tracking": bool(tracking_events),
        },
        "external_submission_enabled": False,
    }


__all__ = [
    "ACTION_MOCK_RUN_LINKED",
    "ACTION_TRACKING_LINKED",
    "CONFIRMATION_PHASES",
    "FORM_FILL_PHASES",
    "VALIDATION_PHASES",
    "queue_pipeline_mock_run",
    "read_pipeline_flow",
    "record_pipeline_tracking",
]
