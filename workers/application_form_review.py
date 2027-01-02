"""Durable, read-only Greenhouse application form review handler."""
from __future__ import annotations

from datetime import datetime, timezone
import re
from collections.abc import Mapping

from sqlalchemy import case, select, update

from packages.persistence import models as m
from packages.persistence.store import now
from services.applications.controlled_dry_run import ControlledDryRunError
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from services.applications.form_ocr import (
    FormOcrProcessCleanupUnproved,
    execute_form_ocr,
    local_form_ocr_capability,
    validate_form_ocr_result,
)
from services.applications.form_rendered_observer import (
    AVAILABLE_ABSENT,
    AVAILABLE_USABLE,
    validate_rendered_form_observation,
)
from services.applications.provider_registry import is_builtin_provider
from services.applications.form_source_precedence import (
    MANUAL_REVIEW_REQUIRED,
    OCR_FALLBACK_ELIGIBLE,
    SOURCE_DATA_AVAILABLE,
    derive_form_source_precedence,
)
from services.applications.rehearsal_store import require_application_unpaused
from services.applications.workday_dynamic_review import validate_workday_dynamic_review
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)


_KIND = "APPLICATION_FORM_REVIEW"
_AUDIT_ACTION = "APPLICATION_FORM_REVIEW"
# The committed receipt is valid work even before the worker records its
# terminal transition. Persist a monotonic checkpoint in that same
# transaction so an interrupted or reopened worker surfaces saved progress
# without duplicating the receipt or resuming the completed analysis.
_RECEIPT_CHECKPOINT_STEP = "FINALIZING"
_RECEIPT_CHECKPOINT_PROGRESS = 95
_MAX_HTML_BYTES = 2 * 1024 * 1024
# Static HTML review observes form metadata only. Module defaults stay None
# (unobserved / fail-closed); callers supply a trusted rendered observer via
# `observe_rendered_form` to record real DOM and accessibility-tree
# availability. Local OCR capability is attested only when the Linux image
# provides Tesseract, and OCR never runs unless every structured source is
# explicitly observed absent.
_DOM_SOURCE_AVAILABLE = None
_ACCESSIBILITY_TREE_AVAILABLE = None
_TRUSTED_SERVER_OCR_CAPABILITY = local_form_ocr_capability()
_SOURCE_PRECEDENCE_CODES = {
    MANUAL_REVIEW_REQUIRED, OCR_FALLBACK_ELIGIBLE, SOURCE_DATA_AVAILABLE,
}
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_SAFE_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\-\[\]]{0,99}\Z")
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}\Z")
_FIELD_TYPES = {
    "text", "email", "tel", "url", "number", "date", "datetime-local",
    "time", "month", "week", "search", "password", "checkbox", "radio",
    "file", "select", "textarea", "other",
}
_REVIEW_REASONS = {
    "CREDENTIAL_FIELD", "SENSITIVE_FIELD", "AMBIGUOUS_FIELD",
    "UNSAFE_IDENTIFIER", "UNIDENTIFIABLE_FIELD", "UNSUPPORTED_FIELD_TYPE",
    "UNKNOWN_QUESTION", "REQUIRED_FIELD_REVIEW", "UNLABELED_REQUIRED_FIELD",
}


class FormReviewError(ValueError):
    """A fixed, value-free worker error code."""

    def __init__(self, code: str):
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            code = "FORM_REVIEW_FAILED"
        self.code = code
        super().__init__(code)


def _params(operation):
    params = operation.get("params") if isinstance(operation, Mapping) else None
    if not isinstance(params, dict):
        raise FormReviewError("FORM_REVIEW_OPERATION_INVALID")
    for key in ("profile_id", "application_id", "route_id", "route_url",
                "provider", "request_id", "input_fingerprint"):
        value = params.get(key)
        if not isinstance(value, str) or not value:
            raise FormReviewError("FORM_REVIEW_OPERATION_INVALID")
    if (len(params["request_id"]) > 200
            or not _SHA256.fullmatch(params["input_fingerprint"])):
        raise FormReviewError("FORM_REVIEW_OPERATION_INVALID")
    return params


def _read_operation(connection, operation, *, lock=True):
    operation_id = operation.get("id") if isinstance(operation, Mapping) else None
    if not isinstance(operation_id, str) or not operation_id:
        raise FormReviewError("FORM_REVIEW_OPERATION_INVALID")
    query = select(m.operations).where(
        m.operations.c.id == operation_id,
    )
    row = connection.execute(query.with_for_update() if lock else query).mappings().one_or_none()
    if (row is None or row["kind"] != _KIND
            or row["entity_id"] != operation.get("entity_id")
            or row["params"] != operation.get("params")
            or row["attempt_count"] != operation.get("attempt_count")):
        raise OperationCancelled("Form review operation ownership changed")
    return dict(row)


def _existing_result(connection, application_id, operation_id, request_id,
                     input_fingerprint):
    rows = list(connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application_id,
        m.audit.c.action == _AUDIT_ACTION,
        m.audit.c.payload["operation_id"].as_string() == operation_id,
    ).limit(2)).mappings())
    if len(rows) > 1:
        raise FormReviewError("FORM_REVIEW_IDEMPOTENCY_CONFLICT")
    for row in rows:
        payload = row["payload"]
        if not isinstance(payload, dict) or payload.get("operation_id") != operation_id:
            continue
        if (payload.get("request_id") != request_id
                or payload.get("input_fingerprint") != input_fingerprint
                or not isinstance(payload.get("analysis"), dict)):
            raise FormReviewError("FORM_REVIEW_IDEMPOTENCY_CONFLICT")
        frozen = connection.execute(select(m.operations.c.params).where(
            m.operations.c.id == operation_id,
            m.operations.c.kind == _KIND,
            m.operations.c.entity_id == application_id,
        )).scalar_one_or_none()
        if (not isinstance(frozen, dict)
                or any(payload.get(key) != frozen.get(key)
                       for key in ("profile_id", "route_id", "provider"))):
            raise FormReviewError("FORM_REVIEW_IDEMPOTENCY_CONFLICT")
        analysis = _safe_report(payload["analysis"], provider=frozen.get("provider"))
        source_precedence = payload.get("source_precedence", MANUAL_REVIEW_REQUIRED)
        if (type(source_precedence) is not str
                or source_precedence not in _SOURCE_PRECEDENCE_CODES):
            raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
        ocr = payload.get("ocr")
        if ocr is not None:
            try:
                ocr = validate_form_ocr_result(ocr)
            except ValueError:
                raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID") from None
        return {
            "operation_id": operation_id,
            "status": analysis["status"],
            "analysis": analysis,
            "source_precedence": source_precedence,
            "ocr": ocr,
        }
    return None


def _safe_report(report, *, provider=None):
    if (not isinstance(report, dict)
            or set(report) not in ({"status", "reason", "fields"},
                                   {"status", "reason", "fields", "dynamic_review"})
            or not isinstance(report.get("status"), str)
            or report["status"] not in {"ANALYZED", "REVIEW_REQUIRED", "UNKNOWN"}
            or not isinstance(report.get("fields"), list)
            or len(report["fields"]) > 100):
        raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
    reason = report.get("reason")
    if reason is not None and (not isinstance(reason, str) or not _CODE.fullmatch(reason)):
        raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
    safe_fields = []
    for field in report["fields"]:
        if not isinstance(field, dict) or set(field) != {
            "id", "name", "type", "required", "review_reason",
        }:
            raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
        for key in ("id", "name"):
            value = field[key]
            if (value is not None and
                    (not isinstance(value, str) or not _SAFE_IDENTIFIER.fullmatch(value))):
                raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
        if (not isinstance(field["type"], str) or field["type"] not in _FIELD_TYPES
                or type(field["required"]) is not bool):
            raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
        review_reason = field["review_reason"]
        if review_reason is not None and (not isinstance(review_reason, str)
                                           or review_reason not in _REVIEW_REASONS):
            raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
        safe_fields.append({
            "id": field["id"], "name": field["name"],
            "type": field["type"], "required": field["required"],
            "review_reason": review_reason,
        })
    safe = {"status": report["status"], "reason": reason, "fields": safe_fields}
    if "dynamic_review" in report:
        if provider != "workday" or report["status"] != "REVIEW_REQUIRED":
            raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
        dynamic = validate_workday_dynamic_review(report["dynamic_review"])
        if dynamic is None:
            raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
        identity_keys = ("id", "name", "type", "required")
        outer = [{key: field[key] for key in identity_keys} for field in safe_fields]
        inner = [{key: field[key] for key in identity_keys} for field in dynamic["fields"]]
        if inner != outer:
            raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID")
        safe["dynamic_review"] = dynamic
    return safe


def form_review_saved(connection, operation):
    """Probe a durable safe receipt for queue recovery without another fetch.

    Callers own recovery locks and state transitions. Invalid receipts never
    authorize completion, including on the final permitted worker attempt.
    """
    if not isinstance(operation, Mapping) or operation.get("kind") != _KIND:
        return False
    try:
        params = _params(operation)
        if operation.get("entity_id") != params["application_id"]:
            return False
        return _existing_result(
            connection, params["application_id"], operation.get("id"),
            params["request_id"], params["input_fingerprint"],
        ) is not None
    except FormReviewError:
        return False


def _validate_claimed(connection, operation, *, lock=True):
    row = _read_operation(connection, operation, lock=lock)
    if row["state"] != "RUNNING" or row["cancel_requested"]:
        raise OperationCancelled("Form review operation is no longer active")
    lease = row.get("lease_expires_at")
    try:
        lease_at = datetime.fromisoformat(lease) if isinstance(lease, str) else None
    except ValueError:
        lease_at = None
    if lease_at is None:
        raise FormReviewError("FORM_REVIEW_OPERATION_INVALID")
    if lease_at.tzinfo is None:
        lease_at = lease_at.replace(tzinfo=timezone.utc)
    if lease_at <= datetime.now(timezone.utc):
        raise OperationTimedOut("Form review operation lease expired")
    return row


def _lock_review_identity(connection, application_id):
    """Match admission/declaration's profile -> application -> route order.

    The operation lock follows these locks, so a declaration cannot hold the
    profile while waiting for an operation held by this worker.
    """
    profile_id = connection.execute(select(m.applications.c.profile_id).where(
        m.applications.c.id == application_id,
    )).scalar_one_or_none()
    if profile_id is None:
        return
    connection.execute(select(m.profiles.c.id).where(
        m.profiles.c.id == profile_id,
    ).with_for_update()).first()
    application = connection.execute(select(
        m.applications.c.profile_id, m.applications.c.route_id,
    ).where(m.applications.c.id == application_id).with_for_update()).first()
    if application is None:
        return
    if application.profile_id != profile_id:
        raise FormReviewError("FORM_REVIEW_INPUT_STALE")
    connection.execute(select(m.routes.c.id).where(
        m.routes.c.id == application.route_id,
    ).with_for_update()).first()


def _validate_application(connection, operation, params, *, registry=None):
    if (operation.get("kind") != _KIND
            or operation.get("entity_id") != params["application_id"]):
        raise FormReviewError("FORM_REVIEW_INPUT_STALE")
    row = connection.execute(select(
        m.applications.c.id.label("application_id"),
        m.applications.c.profile_id,
        m.applications.c.route_id,
        m.routes.c.provider,
        m.routes.c.tenant,
        m.routes.c.requisition,
        m.routes.c.url,
    ).select_from(m.applications.join(
        m.routes, m.applications.c.route_id == m.routes.c.id,
    )).where(
        m.applications.c.id == params["application_id"],
    )).mappings().one_or_none()
    if row is None:
        raise FormReviewError("FORM_REVIEW_APPLICATION_NOT_FOUND")
    if (row["profile_id"] != params["profile_id"]
            or row["route_id"] != params["route_id"]
            or row["provider"] != params["provider"]):
        raise FormReviewError("FORM_REVIEW_INPUT_STALE")
    # Older metadata-only operations did not freeze a profile version. Preserve
    # their replay contract; every current API admission includes this version.
    if "profile_version" in params:
        version = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == params["profile_id"],
        )).scalar_one_or_none()
        if version is None or str(version) != params["profile_version"]:
            raise FormReviewError("FORM_REVIEW_INPUT_STALE")
    normalized = normalize_application_route(
        row["provider"], row["url"], route_metadata=row, registry=registry,
    )
    if normalized is None:
        raise FormReviewError("FORM_REVIEW_ROUTE_UNSUPPORTED")
    if (row["provider"] == "workday"
            and (not isinstance(row["tenant"], str)
                 or row["tenant"].casefold() != normalized["tenant"]
                 or not isinstance(row["requisition"], str)
                 or row["requisition"].upper() != normalized["requisition"])):
        raise FormReviewError("FORM_REVIEW_ROUTE_UNSUPPORTED")
    if normalized["url"] != params["route_url"]:
        raise FormReviewError("FORM_REVIEW_INPUT_STALE")
    return normalized


def handle_form_review(store, operation, *, fetch_html, check, registry=None,
                       ocr_image=None, observe_rendered_form=None):
    """Analyze one frozen supported application route and persist a safe report.

    `fetch_html` must be the caller's bounded, read-only public request function.
    `check` is the operation cancellation/deadline checkpoint; its exceptions
    intentionally propagate to the existing worker executor.
    `ocr_image` is an optional trusted server-rendered form image. Local OCR
    runs only when source precedence is OCR_FALLBACK_ELIGIBLE; otherwise the
    image is ignored without decoding or invoking any OCR tool.
    `observe_rendered_form` is an optional trusted offline renderer returning a
    validated RenderedFormObservation. It is consulted only when static metadata
    yields no fields and no block reason, so structured sources never launch a
    browser or OCR.
    """
    params = _params(operation)
    operation_id = operation.get("id") if isinstance(operation, Mapping) else None
    application_id = params["application_id"]
    if (operation.get("kind") != _KIND
            or operation.get("entity_id") != application_id):
        raise FormReviewError("FORM_REVIEW_INPUT_STALE")

    # A completed audit receipt survives a worker crash after commit and avoids
    # repeating the public read on operation replay.
    with store.engine.connect() as connection:
        _read_operation(connection, operation, lock=False)
        replay = _existing_result(
            connection, application_id, operation_id,
            params["request_id"], params["input_fingerprint"],
        )
        if replay is not None:
            return replay
        _validate_claimed(connection, operation, lock=False)
        normalized = _validate_application(
            connection, operation, params, registry=registry,
        )

    check()
    try:
        html = fetch_html(normalized["url"])
    except (OperationCancelled, OperationTimedOut):
        raise
    except Exception:
        raise FormReviewError("FORM_REVIEW_FETCH_FAILED") from None
    check()
    if not isinstance(html, (str, bytes)):
        raise FormReviewError("FORM_REVIEW_FETCH_FAILED")
    try:
        if len(html.encode("utf-8") if isinstance(html, str) else html) > _MAX_HTML_BYTES:
            raise FormReviewError("FORM_REVIEW_HTML_TOO_LARGE")
    except UnicodeEncodeError:
        raise FormReviewError("FORM_REVIEW_FETCH_FAILED") from None

    analysis_options = {"route_url": normalized["url"]}
    if registry is not None:
        analysis_options["registry"] = registry
    try:
        analysis = _safe_report(analyze_application_form(
            params["provider"], html, **analysis_options,
        ), provider=params["provider"])
    except FormReviewError:
        raise
    except Exception:
        raise FormReviewError("FORM_REVIEW_ANALYSIS_FAILED") from None
    check()

    dom_available = _DOM_SOURCE_AVAILABLE
    accessibility_available = _ACCESSIBILITY_TREE_AVAILABLE
    candidate_ocr_image = ocr_image
    # The built-in static parsers report a valid form without native controls
    # as NO_FORM_CONTROLS. Only the offline observer can distinguish a custom
    # visual from an empty form. Never substitute a caller image for that proof.
    no_controls = (
        params["provider"] in {"greenhouse", "lever", "recruitee"}
        and is_builtin_provider(params["provider"], registry=registry)
        and analysis == {"status": "REVIEW_REQUIRED", "reason": "NO_FORM_CONTROLS", "fields": []}
        and candidate_ocr_image is None
    )
    if (observe_rendered_form is not None
            and not analysis["fields"]
            and (no_controls or (analysis["status"] == "ANALYZED" and analysis["reason"] is None))
            and dom_available is None
            and accessibility_available is None):
        observation = None
        try:
            observation = observe_rendered_form(
                html,
                capture_screenshot=(
                    candidate_ocr_image is None
                    and _TRUSTED_SERVER_OCR_CAPABILITY is True
                ),
                check=check,
            )
        except (OperationCancelled, OperationControlUnavailable,
                OperationTimedOut, ControlledDryRunError):
            raise
        except Exception:
            observation = None
        check()
        validated_observation = validate_rendered_form_observation(observation)
        if validated_observation is not None:
            dom_available = validated_observation.dom_available
            accessibility_available = validated_observation.accessibility_available
            if (candidate_ocr_image is None
                    and dom_available == AVAILABLE_ABSENT
                    and accessibility_available == AVAILABLE_ABSENT
                    and validated_observation.screenshot_png is not None):
                candidate_ocr_image = validated_observation.screenshot_png
            if no_controls and (
                    candidate_ocr_image is not None
                    or AVAILABLE_USABLE in (dom_available, accessibility_available)):
                # This establishes metadata absence for precedence only. The
                # empty-field result below always remains review-only.
                analysis = {"status": "ANALYZED", "reason": None, "fields": []}

    source_precedence = derive_form_source_precedence(
        analysis,
        provider_id=params["provider"],
        form_id=application_id,
        observation_id=operation_id or params["input_fingerprint"],
        dom_available=dom_available,
        accessibility_available=accessibility_available,
        trusted_server_ocr_capability=_TRUSTED_SERVER_OCR_CAPABILITY,
    )
    if source_precedence not in _SOURCE_PRECEDENCE_CODES:
        source_precedence = MANUAL_REVIEW_REQUIRED
    ocr = None
    if source_precedence == OCR_FALLBACK_ELIGIBLE and candidate_ocr_image is not None:
        try:
            ocr = execute_form_ocr(
                candidate_ocr_image,
                analysis=analysis,
                provider_id=params["provider"],
                form_id=application_id,
                observation_id=operation_id or params["input_fingerprint"],
                dom_available=dom_available,
                accessibility_available=accessibility_available,
                trusted_server_ocr_capability=_TRUSTED_SERVER_OCR_CAPABILITY,
                check=check,
            )
        except FormOcrProcessCleanupUnproved:
            raise FormReviewError("FORM_REVIEW_PROCESS_CLEANUP_UNPROVED") from None
        except (OperationCancelled, OperationControlUnavailable,
                OperationTimedOut, ControlledDryRunError):
            raise
        except Exception:
            raise FormReviewError("FORM_REVIEW_OCR_FAILED") from None
        check()
        try:
            ocr = validate_form_ocr_result(ocr)
        except ValueError:
            raise FormReviewError("FORM_REVIEW_ANALYSIS_INVALID") from None
    if not analysis["fields"]:
        if analysis["status"] == "ANALYZED":
            # An empty structured observation is not an analyzed form; keep
            # review-only until structured fields or a trusted OCR fallback
            # are actually available.
            analysis = {
                **analysis,
                "status": "REVIEW_REQUIRED",
                "reason": (
                    "OCR_FALLBACK_REVIEW_REQUIRED"
                    if ocr is not None
                    else ("OCR_FALLBACK_NOT_INVOKED"
                          if source_precedence == OCR_FALLBACK_ELIGIBLE
                          else "NO_STRUCTURED_FORM_FIELDS")
                ),
            }
        elif analysis["status"] == "REVIEW_REQUIRED" and analysis["reason"] is None:
            analysis = {**analysis, "reason": "NO_STRUCTURED_FORM_FIELDS"}

    payload = {
        "operation_id": operation_id,
        "request_id": params["request_id"],
        "input_fingerprint": params["input_fingerprint"],
        "profile_id": params["profile_id"],
        "route_id": params["route_id"],
        "provider": params["provider"],
        "analysis": analysis,
        "source_precedence": source_precedence,
        "ocr": ocr,
    }
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _lock_review_identity(connection, application_id)
        claimed = _validate_claimed(connection, operation)
        replay = _existing_result(
            connection, application_id, operation_id,
            params["request_id"], params["input_fingerprint"],
        )
        if replay is not None:
            return replay
        require_application_unpaused(
            connection, params["profile_id"], application_id, lock=True,
        )
        _validate_application(connection, operation, params, registry=registry)
        store._audit(connection, application_id, _AUDIT_ACTION, payload)
        # Checkpoint the saved receipt before execute_operation's terminal
        # transition. The operation row is already validated and locked; keep
        # the write monotonic and fenced to the same running attempt.
        connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.kind == _KIND,
            m.operations.c.entity_id == application_id,
            m.operations.c.state == "RUNNING",
            m.operations.c.cancel_requested.is_(False),
            m.operations.c.attempt_count == claimed["attempt_count"],
        ).values(
            current_step=_RECEIPT_CHECKPOINT_STEP,
            # Preserve higher progress replayed from a previous attempt while
            # still advancing the step to the committed-receipt checkpoint.
            progress=case(
                (m.operations.c.progress <= _RECEIPT_CHECKPOINT_PROGRESS,
                 _RECEIPT_CHECKPOINT_PROGRESS),
                else_=m.operations.c.progress,
            ),
            updated_at=now(),
        ))
    return {"operation_id": operation_id, "status": analysis["status"],
            "analysis": analysis, "source_precedence": source_precedence,
            "ocr": ocr}
