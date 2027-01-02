"""Explicit local ATS fixture preparation; never employer interaction or submission.

Only a trusted product template reaches the browser. Values and document bytes
exist transiently; durable receipts contain identities, sizes and hashes only.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets

from sqlalchemy import select

from packages.domain.operation_mode import WorkspaceModeError
from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.applications.form_review_providers import normalize_application_route
from services.applications.rehearsal import build_rehearsal, RehearsalError
from services.applications.rehearsal_store import (
    RehearsalStoreError, get_application_rehearsal,
    record_controlled_admission, require_controlled_execution,
)
from services.applications.source_policy_gate import evaluate_source_autofill
from services.applications.supporting_documents import read_selected_files, list_selection
from services.applications.upload_integrity import (
    attach_verified_files, snapshot_prepared, snapshot_supporting, MAX_TOTAL_BYTES,
)
from services.applications.debug_capture import capture_browser_failure, subscribe_debug_events
from services.applications.automation_mode_gate import (
    ASSISTED_SUBMIT_BLOCKED, MANUAL_BLOCKED, automation_mode_blocker,
)
from services.documents.errors import PreparationError
from services.documents.validation import validate_document_job_binding
from workers.dispatch import enqueue_operation
from workers.operations import OperationCancelled, OperationTimedOut

KIND = "APPLICATION_DRY_RUN"
CONTEXT = "CONTROLLED_FIXTURE"
ORIGIN = "http://127.0.0.1:1/mjobs-controlled-application"


class ControlledDryRunError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def template(provider):
    if provider not in {"greenhouse", "lever", "workday"}:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED")
    # No scripts, external resources, form action, or submit control. This is a
    # versioned product fixture, not a reconstruction of a public ATS form.
    markup = f'''<!doctype html><meta charset="utf-8"><title>{provider} local fixture v2</title>
    <form data-controlled-page="contact"><input name="full_name" required><input name="email" type="email" required>
    <textarea name="weekend_availability" required></textarea></form>
    <a data-controlled-next href="{ORIGIN}/documents">Continue to documents</a>'''
    document_markup = f'''<!doctype html><meta charset="utf-8"><title>{provider} local documents v2</title>
    <form data-controlled-page="documents">
    <input name="resume" type="file" accept="application/pdf" required>
    <input name="cover_letter" type="file" accept="application/pdf" required>
    <input name="supporting_documents" type="file" multiple></form>'''
    fields = [("full_name", "text", True), ("email", "email", True),
              ("weekend_availability", "textarea", True), ("resume", "file", True),
              ("cover_letter", "file", True), ("supporting_documents", "file", False)]
    fixture = {
        "html": markup, "document_html": document_markup, "template_id": f"{provider}-local-v2",
        "pages": [
            {"id": "contact", "title": "Contact and answer", "field_keys": [field[0] for field in fields[:3]]},
            {"id": "documents", "title": "Documents", "field_keys": [field[0] for field in fields[3:]]},
        ],
        "analysis": {"status": "ANALYZED", "reason": None, "fields": [
            {"id": None, "name": name, "type": kind, "required": required,
             "review_reason": None} for name, kind, required in fields]},
    }
    fixture["template_sha256"] = hashlib.sha256(json.dumps(
        fixture, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return fixture


def preview(store, profile_id, application_id):
    with store.engine.connect() as connection:
        route = connection.execute(select(m.routes.c.provider, m.routes.c.url)
            .select_from(m.applications.join(m.routes, m.applications.c.route_id == m.routes.c.id))
            .where(m.applications.c.id == application_id,
                   m.applications.c.profile_id == profile_id)).mappings().one_or_none()
    if route is None:
        raise ControlledDryRunError("APPLICATION_NOT_FOUND")
    if normalize_application_route(route["provider"], route["url"]) is None:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_ROUTE_UNSUPPORTED")
    if route["provider"] == "workday":
        # Workday support here is only the versioned local product fixture.
        try:
            store.assert_workspace_mode("FIXTURE")
        except (ValueError, WorkspaceModeError):
            raise ControlledDryRunError("CONTROLLED_DRY_RUN_FIXTURE_ONLY") from None
    fixture = template(route["provider"])
    result = build_rehearsal(store, profile_id, application_id, _controlled=fixture)
    selection = list_selection(store, profile_id, application_id, _controlled_fixture=True)
    try:
        profile = store.profile(profile_id)
    except Exception:
        profile = None
    source_decision = evaluate_source_autofill(profile, route["provider"])
    if not source_decision.allowed:
        result["ready"] = False
        result["blockers"].append(source_decision.reasons[0])
    if (selection["unavailable_revision_ids"]
            and "SUPPORTING_DOCUMENT_UNAVAILABLE" not in result["blockers"]):
        result["ready"] = False
        result["blockers"].append("SUPPORTING_DOCUMENT_UNAVAILABLE")
    return {**result, "context": CONTEXT, "provider": route["provider"],
            "template_id": fixture["template_id"], "template_sha256": fixture["template_sha256"],
            "pages": fixture["pages"]}


def reviewed_preview(store, profile_id, application_id):
    return get_application_rehearsal(store, profile_id, application_id, preview_builder=preview)


def require_scope(store, profile_id, application_id):
    with store.engine.connect() as connection:
        if connection.execute(select(m.applications.c.id).where(
                m.applications.c.id == application_id,
                m.applications.c.profile_id == profile_id)).first() is None:
            raise ControlledDryRunError("APPLICATION_NOT_FOUND")


def lock_scope(connection, profile_id, application_id):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    app = connection.execute(select(m.applications.c.route_id).where(
        m.applications.c.id == application_id, m.applications.c.profile_id == profile_id,
    ).with_for_update()).first()
    if app is None:
        raise ControlledDryRunError("APPLICATION_NOT_FOUND")
    connection.execute(select(m.profiles.c.id).where(m.profiles.c.id == profile_id)
                       .with_for_update()).first()
    connection.execute(select(m.routes.c.id).where(m.routes.c.id == app.route_id)
                       .with_for_update()).first()


def _current(store, profile_id, application_id, fingerprint):
    result = reviewed_preview(store, profile_id, application_id)
    if result["fingerprint"] != fingerprint:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_STALE")
    if not result["ready"] or result["latest_review"] is None:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
    return result


def _run_filters(profile_id, application_id):
    return (m.operations.c.kind == KIND, m.operations.c.entity_id == application_id,
            m.operations.c.params['profile_id'].as_string() == profile_id)


def _controlled_store_error(error):
    codes = {
        "CONTROLLED_REHEARSAL_PAUSED": "CONTROLLED_DRY_RUN_PAUSED",
        "CONTROLLED_DAILY_LIMIT_REACHED": "CONTROLLED_DRY_RUN_DAILY_LIMIT_REACHED",
        "CONTROLLED_ADMISSION_REQUIRED": "CONTROLLED_DRY_RUN_ADMISSION_REQUIRED",
    }
    return ControlledDryRunError(codes.get(error.code, error.code))


def _require_mode_allows_fill(connection, application_id):
    blocker = automation_mode_blocker(connection, application_id, submit=False)
    if blocker:
        raise ControlledDryRunError(blocker)


def _execution_check(store, profile_id, application_id, operation_id, check):
    """Fence each execution checkpoint against durable pause/admission controls."""
    check()
    try:
        with store.engine.begin() as connection:
            _require_mode_allows_fill(connection, application_id)
            require_controlled_execution(
                connection, profile_id, application_id, operation_id,
            )
    except RehearsalStoreError as error:
        raise _controlled_store_error(error) from None


def queue(store, profile_id, application_id, request_id, fingerprint, *, retry_of=None):
    with store.engine.begin() as connection:
        lock_scope(connection, profile_id, application_id)
        current = _current(store, profile_id, application_id, fingerprint)
        params = {key: current[key] for key in (
            "profile_id", "application_id", "profile_version", "route_id", "fingerprint",
            "context", "provider", "template_id", "template_sha256",
            "documents", "supporting_documents", "pages",
        )}
        params["request_id"] = request_id
        if retry_of is not None:
            params['retry_of'] = retry_of
        rows = list(connection.execute(select(m.operations).where(
            m.operations.c.kind == KIND, m.operations.c.entity_id == application_id,
            m.operations.c.params["profile_id"].as_string() == profile_id,
            m.operations.c.params["request_id"].as_string() == request_id,
        )).mappings())
        if rows:
            if len(rows) != 1 or rows[0]["params"] != params:
                raise ControlledDryRunError("CONTROLLED_DRY_RUN_REQUEST_ID_REUSED")
            operation_id, state = rows[0]["id"], rows[0]["state"]
        else:
            prior_runs = list(connection.execute(select(m.operations).where(
                *_run_filters(profile_id, application_id))).mappings())
            if any(row['state'] in {'QUEUED', 'RUNNING'} for row in prior_runs):
                raise ControlledDryRunError('CONTROLLED_DRY_RUN_ACTIVE')
            if retry_of is not None:
                previous = [row for row in prior_runs if row['params'].get('request_id') == retry_of]
                if len(previous) != 1 or request_id == retry_of:
                    raise ControlledDryRunError('CONTROLLED_DRY_RUN_RETRY_INVALID')
                if previous[0]['state'] not in {'COMPLETED', 'CANCELLED', 'FAILED', 'BLOCKED', 'DEAD_LETTERED'}:
                    raise ControlledDryRunError('CONTROLLED_DRY_RUN_RETRY_INVALID')
            elif any(row['params'].get('fingerprint') == fingerprint for row in prior_runs):
                raise ControlledDryRunError('CONTROLLED_DRY_RUN_RETRY_REVIEW_REQUIRED')
            _require_mode_allows_fill(connection, application_id)
            operation_id = enqueue_operation(store, KIND, application_id, params, connection=connection)
            try:
                record_controlled_admission(
                    connection, profile_id, application_id, operation_id,
                )
            except RehearsalStoreError as error:
                raise _controlled_store_error(error) from None
            state = "QUEUED"
    return {"operation_id": operation_id, "request_id": request_id, "state": state}


def cancel(store, profile_id, application_id, request_id):
    """Resolve an immutable owner-scoped intent before invoking the shared fence."""
    require_scope(store, profile_id, application_id)
    current = read_run(store, profile_id, application_id, request_id)
    if current['request_id'] is None:
        raise ControlledDryRunError('CONTROLLED_DRY_RUN_NOT_FOUND')
    from workers.operations import request_cancel
    request_cancel(store, current['operation_id'])
    return read_run(store, profile_id, application_id, request_id)


def read_run(store, profile_id, application_id, request_id=None):
    filters = [m.operations.c.kind == KIND, m.operations.c.entity_id == application_id,
               m.operations.c.params["profile_id"].as_string() == profile_id]
    if request_id is not None:
        filters.append(m.operations.c.params["request_id"].as_string() == request_id)
    with store.engine.connect() as connection:
        rows = list(connection.execute(select(m.operations).where(*filters)
            .order_by(m.operations.c.updated_at.desc(), m.operations.c.id.desc())
            .limit(2 if request_id is not None else 1)).mappings())
        if request_id is not None and len(rows) > 1:
            raise ControlledDryRunError("CONTROLLED_DRY_RUN_REQUEST_ID_REUSED")
        if not rows:
            return {"operation_id": None, "request_id": None, "state": "IDLE", "receipt": None,
                    "cancel_requested": False, "retry_of": None, "error_code": None}
        row = rows[0]
        receipt = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.id == identity(KIND, row["id"]), m.audit.c.action == KIND,
        )).scalar_one_or_none()
    return {"operation_id": row['id'], "request_id": row["params"]["request_id"], "state": row["state"],
            "fingerprint": row['params']['fingerprint'],
            "cancel_requested": row['cancel_requested'], "retry_of": row['params'].get('retry_of'),
            "receipt": receipt, "error_code": row["error"] if row["error"] in {
                "CONTROLLED_DRY_RUN_STALE", "CONTROLLED_DRY_RUN_REVIEW_REQUIRED",
                "CONTROLLED_DRY_RUN_DOCUMENT_CHANGED", "CONTROLLED_DRY_RUN_BROWSER_FAILED",
                "CONTROLLED_DRY_RUN_PAUSED", "CONTROLLED_DRY_RUN_DAILY_LIMIT_REACHED",
                "CONTROLLED_DRY_RUN_ADMISSION_REQUIRED", "SOURCE_AUTOFILL_DISABLED",
                "SOURCE_SUBMISSION_POLICY_INVALID", "CANCEL_REQUESTED", "OPERATION_TIMEOUT",
                MANUAL_BLOCKED, ASSISTED_SUBMIT_BLOCKED,
            } else None}


def _snapshots(store, output_dir, current):
    profile_id, application_id = current["profile_id"], current["application_id"]
    application = store.application(application_id)
    if application["profile_id"] != profile_id:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_STALE")
    job = store.job(application["job_id"], profile_id)
    from services.documents.cover_letter_preview import approved_company_context_job
    try:
        validation_job, _ = approved_company_context_job(store, job, profile_id)
    except PreparationError:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED") from None
    root = Path(output_dir).resolve()
    application_root = (root / application_id).resolve()
    if not application_root.is_relative_to(root):
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED")
    result = []
    with store.engine.connect() as connection:
        for kind in ("resume", "cover-letter"):
            expected = next((row for row in current["documents"] if row["kind"] == kind), None)
            if expected is None:
                raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED")
            row = connection.execute(select(m.documents).where(
                m.documents.c.id == expected["id"],
                m.documents.c.application_id == application_id,
                m.documents.c.profile_version == current["profile_version"],
                m.documents.c.kind == kind,
            )).mappings().one_or_none()
            if row is None or not isinstance(row["files"], dict) or not isinstance(row["files"].get("pdf"), str):
                raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED")
            try:
                validate_document_job_binding(dict(row), validation_job, profile_id=profile_id)
            except PreparationError:
                raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED") from None
            path = (application_root / row["files"]["pdf"]).resolve()
            if not path.is_relative_to(application_root):
                raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED")
            result.append(snapshot_prepared(row, path))
    supporting = [snapshot_supporting(row) for row in read_selected_files(
        store, output_dir, profile_id, application_id, _controlled_fixture=True)]
    if (len(supporting) > 5 or
            sum(len(item.content) for item in result+supporting) > MAX_TOTAL_BYTES):
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED")
    return result, supporting


def _budget_ms(check, maximum=5000):
    check()
    remaining = getattr(check, "remaining_seconds", lambda: maximum / 1000)()
    if remaining <= 0:
        raise OperationTimedOut("Controlled fixture operation deadline expired")
    return max(1, min(maximum, int(remaining * 1000)))


def run_browser(current, prepared, supporting, *, check, capture_root=None):
    from playwright.sync_api import sync_playwright
    fixture = template(current["provider"])
    if fixture["template_sha256"] != current["template_sha256"]:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_STALE")
    blocked = []
    page = None
    browser_events = []
    step = "NAVIGATE"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, timeout=_budget_ms(check, 15000))
        try:
            context = browser.new_context(service_workers="block")
            page = context.new_page()
            if capture_root is not None:
                subscribe_debug_events(page, browser_events)
            expected_url = ORIGIN
            visited = []
            def local_only(route):
                request = route.request
                if (request.url == expected_url and request.method == "GET"
                        and request.is_navigation_request() and request.frame == page.main_frame
                        and request.redirected_from is None and request.url not in visited):
                    visited.append(request.url)
                    body = fixture["html"] if request.url == ORIGIN else fixture["document_html"]
                    route.fulfill(status=200, content_type="text/html", body=body,
                        headers={"Content-Security-Policy": "default-src 'none'; form-action 'none'; connect-src 'none'; base-uri 'none'; frame-src 'none'"})
                else:
                    blocked.append(True)
                    route.abort()
            context.route("**/*", local_only)
            page.set_default_timeout(_budget_ms(check))
            page.set_default_navigation_timeout(_budget_ms(check))
            page.goto(ORIGIN, wait_until="domcontentloaded", timeout=_budget_ms(check))
            manifest, proofs = [], []
            for index, plan in enumerate(fixture["pages"]):
                step = "DETECT_FORM"
                check()
                page.set_default_timeout(_budget_ms(check))
                fields = [field for field in current["fields"] if field["key"] in plan["field_keys"]]
                if (blocked or context.pages != [page] or len(page.frames) != 1
                        or page.url != expected_url or visited != [ORIGIN, ORIGIN + "/documents"][:index + 1]
                        or page.locator("form").count() != 1
                        or page.locator("form").get_attribute("data-controlled-page") != plan["id"]
                        or page.locator("form").get_attribute("action") is not None
                        or page.locator("input, textarea, select").count() != len(fields)
                        or len(fields) != len(plan["field_keys"])
                        or page.locator("button, iframe, frame, object, embed, script, base").count()):
                    raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
                for field in fields:
                    step = "DETECT_FORM"
                    page.set_default_timeout(_budget_ms(check))
                    if field["source"] not in {"CONTACT", "VERIFIED_ANSWER", "DOCUMENT"}:
                        raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
                    control = page.locator('form [name="'+field["key"]+'"]')
                    if control.count() != 1:
                        raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
                    metadata = control.evaluate("node => ({name:node.name, type:node.type, required:node.required})")
                    if metadata != {"name": field["key"], "type": field["type"], "required": field["required"]}:
                        raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
                    if field["source"] != "DOCUMENT":
                        step = "FILL_CONTACT" if field["source"] == "CONTACT" else "ANSWER_CUSTOM"
                        control.fill(field["value"])
                        if control.input_value() != field["value"]:
                            raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
                if plan["id"] == "documents":
                    step = "UPLOAD_RESUME"
                    for snapshot, field in zip(prepared, ("resume", "cover_letter")):
                        page.set_default_timeout(_budget_ms(check))
                        manifest.extend(attach_verified_files(page.locator('[name="'+field+'"]'), [snapshot], check=check))
                    if supporting:
                        step = "UPLOAD_SUPPORTING_DOCUMENTS"
                        page.set_default_timeout(_budget_ms(check))
                        manifest.extend(attach_verified_files(page.locator('[name="supporting_documents"]'), supporting, check=check))
                step = "VALIDATE"
                page.set_default_timeout(_budget_ms(check))
                if blocked or not page.locator("form").evaluate("form => form.checkValidity()"):
                    raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
                proofs.append({"id": plan["id"], "control_count": len(fields), "validation": "PASS"})
                if index == 0:
                    next_link = page.locator("a[data-controlled-next]")
                    if (page.locator("a").count() != 1 or next_link.count() != 1
                            or next_link.get_attribute("href") != ORIGIN + "/documents"
                            or next_link.get_attribute("target") is not None
                            or next_link.get_attribute("download") is not None):
                        raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
                    expected_url = ORIGIN + "/documents"
                    step = "NAVIGATE"
                    with page.expect_navigation(wait_until="domcontentloaded", timeout=_budget_ms(check)):
                        next_link.click(timeout=_budget_ms(check))
                elif page.locator("a").count():
                    raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
            check()
            if (blocked or len(proofs) != 2 or [proof["id"] for proof in proofs] != ["contact", "documents"]
                    or context.pages != [page] or len(page.frames) != 1):
                raise ControlledDryRunError("CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
            return {"documents": manifest, "pages": proofs}
        except Exception as error:
            if capture_root is not None:
                try:
                    capture_browser_failure(page, capture_root, attempt_id=secrets.token_hex(16),
                        step=step, configured_url=ORIGIN, error=error,
                        events=browser_events, check=check)
                except Exception:
                    pass
            raise
        finally:
            browser.close()


def execute(store, output_dir, operation, *, check):
    params = operation["params"]
    if (operation["kind"] != KIND or params.get("context") != CONTEXT
            or operation["entity_id"] != params.get("application_id")):
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_STALE")
    receipt_id = identity(KIND, operation["id"])
    with store.engine.connect() as connection:
        receipt = connection.execute(select(m.audit.c.payload).where(m.audit.c.id == receipt_id)).scalar_one_or_none()
    if receipt is not None:
        return receipt
    try:
        execution_check = lambda: _execution_check(
            store, params["profile_id"], params["application_id"],
            operation["id"], check,
        )
        if hasattr(check, "remaining_seconds"):
            execution_check.remaining_seconds = check.remaining_seconds
        execution_check()
        current = _current(store, params["profile_id"], params["application_id"], params["fingerprint"])
        if any(params.get(key) != current.get(key) for key in (
                "profile_version", "route_id", "provider", "template_id", "template_sha256",
                "documents", "supporting_documents", "pages")):
            raise ControlledDryRunError("CONTROLLED_DRY_RUN_STALE")
        try:
            profile = store.profile(params["profile_id"])
        except Exception:
            raise ControlledDryRunError("SOURCE_SUBMISSION_POLICY_INVALID") from None
        source_decision = evaluate_source_autofill(profile, current["provider"])
        if not source_decision.allowed:
            raise ControlledDryRunError(source_decision.reasons[0])
        prepared, supporting = _snapshots(store, output_dir, current)
        reviewed_supporting = [
            (item.get("revision_id"), item.get("sha256"))
            for item in current.get("supporting_documents", [])
        ]
        selected_supporting = [
            (item.document_id, item.sha256) for item in supporting
        ]
        if selected_supporting != reviewed_supporting:
            raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED")
        execution_check()
        preflight_manifest = None
        if current["provider"] == "workday":
            from services.applications.adapters.workday_uploads import preflight_workday_uploads
            preflight_manifest = preflight_workday_uploads([
                {"kind": ("supporting-document"
                          if field["key"] == "supporting_documents"
                          else field["key"].replace("_", "-")),
                 "required": field["required"], "ambiguous": False}
                for field in current["fields"]
                if field["type"] == "file"
            ], [*prepared, *supporting])
        execution_check()
        capture_root = None
        if os.environ.get("MJOBS_BROWSER_DEBUG_CAPTURE", "0") == "1":
            capture_root = Path(output_dir) / params["application_id"] / "debug-captures"
        capture_options = {"capture_root": capture_root} if capture_root is not None else {}
        browser_result = run_browser(current, prepared, supporting, check=execution_check,
                                     **capture_options)
        if (preflight_manifest is not None
                and browser_result["documents"] != preflight_manifest):
            raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED")
    except (ControlledDryRunError, OperationCancelled, OperationTimedOut):
        raise
    except RehearsalError:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_STALE") from None
    except ValueError:
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_DOCUMENT_CHANGED") from None
    except Exception:
        check()
        raise ControlledDryRunError("CONTROLLED_DRY_RUN_BROWSER_FAILED") from None
    execution_check()
    payload = {"operation_id": operation["id"], "profile_id": params["profile_id"],
               "application_id": params["application_id"], "fingerprint": params["fingerprint"],
               "context": CONTEXT, "template_id": current["template_id"],
               "template_sha256": current["template_sha256"],
               "verification": "BROWSER_SELECTED_BYTES", "documents": browser_result["documents"],
               "pages": browser_result["pages"],
               "provider_acceptance_claimed": False, "submission_enabled": False}
    with store.engine.begin() as connection:
        lock_scope(connection, params["profile_id"], params["application_id"])
        _current(store, params["profile_id"], params["application_id"], params["fingerprint"])
        try:
            require_controlled_execution(
                connection, params["profile_id"], params["application_id"],
                operation["id"],
            )
        except RehearsalStoreError as error:
            raise _controlled_store_error(error) from None
        _require_mode_allows_fill(connection, params["application_id"])
        row = connection.execute(select(m.operations).where(m.operations.c.id == operation["id"])
                                 .with_for_update()).mappings().one()
        if (row["state"] != "RUNNING" or row["kind"] != KIND or row["params"] != params
                or row["entity_id"] != operation["entity_id"]
                or row["attempt_count"] != operation["attempt_count"]
                or row["cancel_requested"] or not row["lease_expires_at"]
                or row["lease_expires_at"] <= now()):
            raise OperationCancelled("Controlled dry-run operation ownership expired")
        prior = connection.execute(select(m.audit.c.payload).where(m.audit.c.id == receipt_id)).scalar_one_or_none()
        if prior is not None:
            return prior
        connection.execute(m.audit.insert().values(id=receipt_id, entity_id=params["application_id"],
                           action=KIND, timestamp=now(), payload=payload))
    return payload
