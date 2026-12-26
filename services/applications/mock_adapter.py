"""Controlled real browser flow for the explicit local mock ATS provider."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
import hashlib
import math
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import httpx

from playwright.sync_api import Error as PlaywrightError, sync_playwright
from sqlalchemy import select, update

from packages.domain.safety import Fact, select_verified_facts
from packages.persistence import models as m
from services.discovery.pipeline import MockClient
from services.audit_history import record_mock_application_submitted
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
    questionnaire_fingerprint,
)
from services.applications.auto_submit_facts import record_captcha_observation
from services.applications.submission_admission import authorize_submission
from services.applications.form_analysis import analyze_questionnaire
from services.applications.form_matching_wiring import (
    FormMatchEvidenceError,
    extract_form_match_controls,
    form_matching_audit_payload,
    match_form_fields,
    matched_control_locator,
)
from services.applications.form_classification_receipts import (
    analyze_rendered_stages,
    analyze_visible_questionnaire,
    record_form_classification_receipt,
)
from services.applications.answer_review_gate import (
    active_application_answer_reviews,
    unreviewed_answer_slots,
)
from services.applications.mock_answer_bindings import (
    MOCK_ANSWER_SLOTS,
    bind_mock_answer_slots,
    preflight_profile_answers,
    same_mock_question,
)
from services.applications.application_adapter import (
    ConfiguredPrivateBrowserProfile,
    CurrentAutomationPolicy,
    OperationEphemeralBrowserProfile,
    normalize_application_context,
)
from services.applications.debug_capture import (
    capture_browser_failure,
    subscribe_debug_events,
)
from services.documents.errors import PreparationError
from services.applications.errors import ApplicationValidationError
from services.documents.validation import (
    VALIDATOR, validate_document_job_binding, validate_stored_cover_letter,
    validate_stored_resume,
)
from services.documents.avoid_list import validate_content as validate_avoid_list
from services.documents.answers import get_answer_confidence_policy, validate_answer_confidence_policy


_DYNAMIC_QUESTION_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
MAX_DYNAMIC_REQUIRED_FIELDS = 20
FIXTURE_MOCK_SESSION_MAX_AGE = timedelta(minutes=2)
_AUTH_BARRIER_SELECTOR = "[data-auth-required]"
_CAPTCHA_BARRIER_SELECTORS = (
    '[data-intervention="CAPTCHA"]',
    "[data-sitekey]",
    'iframe[src*="captcha" i]',
    'iframe[src*="turnstile" i]',
    'iframe[src*="challenges.cloudflare.com" i]',
    '[class*="captcha" i]',
    '[id*="captcha" i]',
    "[data-cf-chl]",
)
_INTERVENTION_BARRIER_SELECTORS = (
    "[data-intervention]",
    '[class*="challenge" i]',
    '[id*="challenge" i]',
)


def _page_barrier(page):
    """Classify a recognized access barrier on any mock form stage."""
    if page.locator(_AUTH_BARRIER_SELECTOR).count() > 0:
        return "AUTH"
    for selector in _CAPTCHA_BARRIER_SELECTORS:
        if page.locator(selector).count() > 0:
            return "CAPTCHA"
    for selector in _INTERVENTION_BARRIER_SELECTORS:
        if page.locator(selector).count() > 0:
            return "INTERVENTION"
    return None


def _is_rq_timeout_error(error):
    """Recognize RQ's one-shot death-penalty timeout without swallowing it."""
    try:
        from rq.timeouts import BaseTimeoutException
    except ImportError:
        BaseTimeoutException = ()
    return isinstance(error, BaseTimeoutException)


def _failure_page_barrier(page, error):
    """Inspect only a responsive Playwright failure, never a frozen browser."""
    if (page is None or not isinstance(error, PlaywrightError)
            or _is_rq_timeout_error(error)):
        return None
    try:
        barrier = page.locator("body").evaluate(
            """() => {
              if (document.querySelector('[data-auth-required]')) return 'AUTH';
              for (const selector of [
                '[data-intervention="CAPTCHA"]', '[data-sitekey]',
                'iframe[src*="captcha" i]', 'iframe[src*="turnstile" i]',
                'iframe[src*="challenges.cloudflare.com" i]',
                '[class*="captcha" i]', '[id*="captcha" i]', '[data-cf-chl]'
              ]) {
                if (document.querySelector(selector)) return 'CAPTCHA';
              }
              for (const selector of [
                '[data-intervention]', '[class*="challenge" i]',
                '[id*="challenge" i]'
              ]) {
                if (document.querySelector(selector)) return 'INTERVENTION';
              }
              return null;
            }""",
            timeout=1000,
        )
        return barrier if barrier in {"AUTH", "CAPTCHA", "INTERVENTION"} else None
    except PlaywrightError:
        # Preserve RQ death-penalty exceptions by catching only Playwright errors.
        return None


def _stop_for_detected_barrier(store, application_id, barrier, *, current_state="FILLING",
                               profile_use=None):
    if barrier == "AUTH":
        store.transition(application_id, [current_state], "AUTH_REQUIRED", "AUTH_REQUIRED")
        # Written with the use record, after the owned browser session ends.
        if profile_use is not None:
            profile_use.auth_required = True
    else:
        store.transition(application_id, [current_state], "USER_INTERVENTION_REQUIRED",
                         "CHALLENGE_DETECTED")
        if barrier == "CAPTCHA":
            store.transition(application_id, ["USER_INTERVENTION_REQUIRED"],
                             "USER_INTERVENTION_REQUIRED", "CAPTCHA_REQUIRED")
    completed = store.application(application_id)
    if barrier == "CAPTCHA":
        try:
            record_captcha_observation(
                store, completed["profile_id"], application_id, detected=True)
        except ValueError as error:
            if str(error) != "CAPTCHA_OBSERVATION_APPLICATION_STALE":
                raise
    return completed


_MAX_REVIEW_REQUEST_BYTES = 32 * 1024 * 1024


def _multipart_fields(request):
    """Parse bounded browser multipart form data into field-value lists."""
    content_type = request.headers.get("content-type", "")
    body = request.post_data_buffer
    if (not isinstance(content_type, str)
            or content_type.split(";", 1)[0].strip().lower() != "multipart/form-data"
            or not isinstance(body, (bytes, bytearray))
            or not body or len(body) > _MAX_REVIEW_REQUEST_BYTES):
        return None
    raw = (f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n").encode(
        "utf-8") + bytes(body)
    try:
        message = BytesParser(policy=email_policy).parsebytes(raw)
    except Exception:
        return None
    if not message.is_multipart():
        return None
    fields = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            return None
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            return None
        filename = part.get_filename()
        if filename is not None:
            value = {"filename": filename, "content": payload}
        else:
            try:
                value = payload.decode(part.get_content_charset() or "utf-8")
            except (LookupError, UnicodeDecodeError):
                return None
        if name in fields:
            existing = fields[name]
            fields[name] = [*existing, value] if isinstance(existing, list) else [existing, value]
        else:
            fields[name] = value
    return fields


def _review_payload_matches(request, profile, answer, upload_snapshots):
    """Verify the actual review-bound payload, including submit-time mutations."""
    fields = _multipart_fields(request)
    if fields is None:
        return False
    expected_text = {
        "name": profile.get("name"),
        "email": profile.get("email"),
        "remote": answer.get("remote"),
    }
    if answer.get("country") is not None:
        expected_text["country"] = answer.get("country")
    elif "country" in fields:
        return False
    if (any(not isinstance(value, str) or fields.get(key) != value
            for key, value in expected_text.items())
            or not isinstance(fields.get("reviewed"), str)
            or not fields["reviewed"]):
        return False
    for field_name, kind in (("resume", "resume"), ("cover", "cover-letter")):
        uploaded = fields.get(field_name)
        snapshot = upload_snapshots.get(kind)
        if (not isinstance(uploaded, dict) or snapshot is None
                or not isinstance(uploaded.get("content"), bytes)):
            return False
        content = uploaded["content"]
        if (len(content) != len(snapshot.content)
                or hashlib.sha256(content).hexdigest() != snapshot.sha256):
            return False
    return True


_MAX_SUBMIT_REQUEST_BYTES = 64 * 1024


def _submit_payload_matches(request, application_id, answer):
    """Verify the actual confirmation-submit payload before server delivery."""
    content_type = request.headers.get("content-type", "")
    body = request.post_data_buffer
    if (not isinstance(content_type, str)
            or content_type.split(";", 1)[0].strip().lower()
            != "application/x-www-form-urlencoded"
            or not isinstance(body, (bytes, bytearray))
            or not body or len(body) > _MAX_SUBMIT_REQUEST_BYTES):
        return False
    try:
        fields = parse_qs(
            body.decode("utf-8"), keep_blank_values=True,
            strict_parsing=True, max_num_fields=10)
    except (UnicodeDecodeError, ValueError):
        return False
    expected = {
        "application_id": application_id,
        "answer": answer.get("fixture_question"),
    }
    if (set(fields) != {"application_id", "answer", "confirmed"}
            or any(not isinstance(value, str) or fields.get(key) != [value]
                   for key, value in expected.items())
            or not isinstance(fields.get("confirmed"), list)
            or len(fields["confirmed"]) != 1
            or not fields["confirmed"][0]):
        return False
    return True


def _prepared_identity_matches(page, profile, matched_controls):
    """Read back rendered identity/contact values against the prepared snapshot."""
    try:
        name = _matched_locator(page, matched_controls, "name").input_value()
        email = _matched_locator(page, matched_controls, "email").input_value()
    except Exception:
        return False
    return (isinstance(profile.get("name"), str)
            and isinstance(profile.get("email"), str)
            and name == profile["name"] and email == profile["email"])


_RECEIPT_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:Z|z|(?P<sign>[+-])(?P<offset_hour>\d{2}):(?P<offset_minute>\d{2}))$"
)
_MOCK_CONFIRMATION_REFERENCE = re.compile(r"^MOCK-[A-Za-z0-9_-]{1,80}$")
_MOCK_CONFIRMATION_PREFIXES = (
    "thank you for applying. application received. application reference: ",
    "thank you for applying. ",
    "thank you for applying: ",
    "application received: ",
    "we've received your application: ",
    "confirmation id: ",
    "application reference: ",
)
_APOSTROPHE_TRANSLATION = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u02bc": "'",
    "\uff07": "'", "\u2032": "'",
})
MOCK_FORM_MATCH_SELECTORS = {
    "name": 'input[name="name"]',
    "email": 'input[name="email"]',
    "resume": 'input[name="resume"]',
    "cover-letter": 'input[name="cover"]',
    "supporting_documents": 'input[name="supporting"]',
    "country": 'select[name="country"]',
    "remote": 'input[name="remote"]',
    "reviewed": 'input[name="reviewed"]',
    "application-id": 'input[name="application_id"]',
    "fixture_question": 'textarea[name="answer"]',
    "confirmed": 'input[name="confirmed"]',
}
MOCK_FORM_MATCH_FIELDS = {
    "main": (
        {"field_id": "name", "question_id": "name"},
        {"field_id": "email", "question_id": "email"},
        {"field_id": "resume", "question_id": "resume"},
        {"field_id": "cover-letter", "question_id": "cover-letter"},
        {"field_id": "supporting_documents", "label": "Supporting documents"},
        {"field_id": "country", "question_id": "country"},
        {"field_id": "remote", "question_id": "remote"},
        {"field_id": "reviewed", "label": "Documents reviewed"},
    ),
    "review": (
        {"field_id": "application-id", "question_id": "application-id"},
        {"field_id": "fixture_question", "question_id": "fixture_question"},
        {"field_id": "confirmed", "label": "Confirm fictional test submission"},
    ),
}


@dataclass(frozen=True, slots=True)
class FixtureMockBrowserSession:
    """One-run permission to use an empty ephemeral context for a local fixture."""

    operation_id: str
    application_id: str
    profile_id: str
    origin: str
    expires_at: datetime


def _validate_fixture_mock_browser_session(session, store, application, route, client,
                                           request_id):
    if session is None:
        return False
    if type(session) is not FixtureMockBrowserSession:
        raise ValueError("FIXTURE_MOCK_SESSION_INVALID")
    store.assert_workspace_mode("FIXTURE")
    now = datetime.now(timezone.utc)
    expiry = session.expires_at
    if (not isinstance(expiry, datetime) or expiry.tzinfo is None
            or expiry.utcoffset() != timedelta(0)
            or expiry <= now or expiry > now + FIXTURE_MOCK_SESSION_MAX_AGE):
        raise ValueError("FIXTURE_MOCK_SESSION_EXPIRED_OR_UNBOUNDED")
    origin = client.origin
    parsed_origin = httpx.URL(origin)
    if (parsed_origin.scheme != "http" or parsed_origin.host != "127.0.0.1"
            or parsed_origin.port is None or parsed_origin.path not in ("", "/")
            or parsed_origin.username or parsed_origin.password or session.origin != origin
            or session.operation_id != request_id
            or session.application_id != application["id"]
            or session.profile_id != application["profile_id"]
            or application["target"] != "MOCK" or route["provider"] != "mock-ats"
            or not client.allowed(route["url"])):
        raise ValueError("FIXTURE_MOCK_SESSION_SCOPE_MISMATCH")
    return True


def _playwright_action_timeout_ms(check, maximum_ms=10000):
    remaining_seconds = getattr(check, "remaining_seconds", None)
    if not callable(remaining_seconds):
        check()
        return maximum_ms
    remaining = remaining_seconds()
    if type(remaining) not in (int, float) or not math.isfinite(remaining) or remaining <= 0:
        check()
        raise ValueError("OPERATION_BUDGET_INVALID")
    timeout_ms = int(remaining * 1000)
    if timeout_ms < 1:
        check()
        raise ValueError("OPERATION_TIMEOUT")
    return min(maximum_ms, timeout_ms)


def _visible_form_controls(page):
    """Read bounded visible control metadata only; never inspect values or labels."""
    try:
        forms = page.locator("form")
        if forms.count() != 1:
            return None
        controls = forms.first.evaluate("""form => Array.from(form.querySelectorAll(
          'input,select,textarea'))
          .filter(control => control.getClientRects().length > 0 &&
            getComputedStyle(control).visibility !== 'hidden' &&
            getComputedStyle(control).display !== 'none' &&
            !control.disabled)
          .slice(0, 101).map(control => {
            const repeatable = control.closest('[data-mjobs-repeatable]');
            const row = control.closest('[data-mjobs-repeatable-row]');
            const rows = repeatable ? Array.from(repeatable.querySelectorAll('[data-mjobs-repeatable-row]')) : [];
            const rowOrder = row ? rows.indexOf(row) : -1;
            return {
            question_id: control.getAttribute('data-mjobs-question-id'),
            id: control.id || null,
            name: control.name || null,
            tag: control.tagName.toLowerCase(),
            input_type: control.type || null,
            required: control.required === true ||
              control.getAttribute('aria-required') === 'true',
            multiple: control.multiple === true,
            repeatable: Boolean(repeatable),
            repeatable_group: repeatable ? (repeatable.getAttribute('data-mjobs-repeatable') || 'group') : null,
            repeatable_row_id: row ? row.getAttribute('data-mjobs-repeatable-row') : null,
            repeatable_row_order: row && rowOrder >= 0 && rowOrder <= 1 ? rowOrder : null,
            optional: Boolean(control.closest('[data-mjobs-optional-section]')),
            optional_section_id: control.closest('[data-mjobs-optional-section]') ?
              control.closest('[data-mjobs-optional-section]').getAttribute('data-mjobs-optional-section') : null,
            visible: true,
            conditional: Boolean(control.closest('[data-mjobs-conditional]') ||
              control.hasAttribute('data-mjobs-dynamic-field'))
          }})""")
    except Exception:
        return None
    if not isinstance(controls, list) or len(controls) > 100:
        return None
    for control in controls:
        if (not isinstance(control, dict)
                or control.get("tag") not in {"input", "select", "textarea"}
                or type(control.get("required")) is not bool
                or type(control.get("multiple")) is not bool
                or type(control.get("repeatable")) is not bool
                or type(control.get("optional")) is not bool
                or type(control.get("conditional")) is not bool
                or any(value is not None and (not isinstance(value, str) or len(value) > 100)
                       for value in (control.get("question_id"), control.get("id"),
                                     control.get("name"), control.get("input_type"),
                                     control.get("repeatable_group"),
                                     control.get("optional_section_id"),
                                     control.get("repeatable_row_id")))
                or type(control.get("visible")) is not bool
                or (control.get("repeatable_row_id") is not None and
                    (not isinstance(control.get("repeatable_row_id"), str)
                     or not _DYNAMIC_QUESTION_ID.fullmatch(control["repeatable_row_id"])))
                or (control.get("repeatable_row_order") is not None and
                    (type(control.get("repeatable_row_order")) is not int
                     or control["repeatable_row_order"] not in (0, 1)))
                or (control.get("repeatable") is False and
                    (control.get("repeatable_row_id") is not None
                     or control.get("repeatable_row_order") is not None))
                or (control.get("optional") is True and
                    (not isinstance(control.get("optional_section_id"), str)
                     or not _DYNAMIC_QUESTION_ID.fullmatch(control["optional_section_id"])))
                or (control.get("optional") is False and
                    control.get("optional_section_id") is not None)):
            return None
    return controls


def _dynamic_control_identity(control):
    return (control.get("question_id"), control.get("id"), control.get("name"), control.get("tag"),
            control.get("repeatable_group"), control.get("repeatable_row_id"),
            control.get("repeatable_row_order"), control.get("optional_section_id"),
            control.get("visible"))


def _inspect_dynamic_controls(page, initial_controls, preflight):
    """Surface all post-dependency changes for review without reading control values."""
    current = _visible_form_controls(page)
    if current is None:
        return None
    previous = {}
    for control in initial_controls:
        previous.setdefault(_dynamic_control_identity(control), []).append(control)
    deltas = []
    for control in current:
        identity = _dynamic_control_identity(control)
        prior = previous.get(identity, [])
        if prior:
            old = prior.pop(0)
            if control["required"] and not old["required"]:
                changed = dict(control)
                changed["newly_required"] = True
                deltas.append(changed)
            continue
        changed = dict(control)
        changed["newly_required"] = control["required"]
        deltas.append(changed)
    if len(deltas) > MAX_DYNAMIC_REQUIRED_FIELDS:
        return {"reason": "DYNAMIC_FIELD_LIMIT_EXCEEDED",
                "question_id": "dynamic-form", "fields": deltas,
                "current_controls": current}
    # Any newly required question blocks progression, even if it has a known
    # mapping or an approved cached answer. The newly exposed control still
    # requires an explicit user review.
    required = [field for field in deltas if field["required"] or field["newly_required"]]
    if required:
        first = required[0]
        question_id = first.get("question_id")
        valid_id = (isinstance(question_id, str)
                    and _DYNAMIC_QUESTION_ID.fullmatch(question_id))
        known_ids = {row.get("question_id") for row in preflight.get("mappings", [])
                     if isinstance(row, dict)}
        return {
            "reason": "UNKNOWN_DYNAMIC_REQUIRED_FIELD" if not valid_id or question_id not in known_ids else
                      "DYNAMIC_REQUIRED_FIELDS_REVIEW_REQUIRED",
            "question_id": question_id if valid_id else "unknown-dynamic-field",
            "fields": deltas,
            "current_controls": current,
        }
    return {"fields": deltas, "current_controls": current}


def _receipt(client, application, requisition, *, observed_url=None,
             observed_text=None, observed_reference=None):
    try:
        receipt = client.get(client.origin + "/ats/receipts/" + application["id"]).json()
    except (httpx.HTTPError, ValueError):
        return None
    except Exception:
        try:
            client.check()
        except Exception:
            return None
        raise
    if not (isinstance(receipt, dict) and receipt.get("application_id") == application["id"]
            and receipt.get("requisition") == requisition
            and isinstance(receipt.get("receipt"), str)
            and receipt["receipt"].startswith("MOCK-")):
        return None
    reference = receipt.get("reference_number")
    confirmation_text = receipt.get("confirmation_text")
    confirmation_url = receipt.get("confirmation_url")
    captured_at = receipt.get("timestamp")
    if (not isinstance(reference, str) or not reference or reference != receipt["receipt"]
            or not isinstance(confirmation_text, str) or not confirmation_text.strip()
            or len(confirmation_text) > 10000
            or not isinstance(confirmation_url, str) or not client.allowed(confirmation_url)
            or not isinstance(captured_at, str)):
        return None
    try:
        timestamp_match = _RECEIPT_TIMESTAMP.fullmatch(captured_at)
        if timestamp_match is None:
            return None
        offset_hour = timestamp_match.group("offset_hour")
        offset_minute = timestamp_match.group("offset_minute")
        if offset_hour is not None and (int(offset_hour) > 23 or int(offset_minute) > 59):
            return None
        if captured_at.endswith(("Z", "z")):
            captured_at = captured_at[:-1] + "+00:00"
        timestamp = datetime.fromisoformat(captured_at)
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        return None
    normalized_text = " ".join(
        confirmation_text.translate(_APOSTROPHE_TRANSLATION).split()
    ).casefold()
    if not _MOCK_CONFIRMATION_REFERENCE.fullmatch(reference):
        return None
    if not any(
        normalized_text == prefix + reference.casefold()
        for prefix in _MOCK_CONFIRMATION_PREFIXES
    ):
        return None
    if reference.casefold() not in normalized_text:
        return None
    if observed_url is not None and confirmation_url != observed_url:
        return None
    if observed_text is not None and " ".join(observed_text.split()) != " ".join(confirmation_text.split()):
        return None
    if observed_reference is not None and observed_reference != reference:
        return None
    return receipt


def _authorize(store, application_id, confidence, policy=None, check=None,
               active_attempt_id=None):
    return authorize_submission(
        store, application_id, confidence, policy, check=check,
        active_attempt_id=active_attempt_id)


def _read_questionnaire(client, route):
    """Read only structured metadata from the allowlisted local mock service."""
    if route.get("provider") != "mock-ats" or route.get("tenant") != "example":
        return None
    requisition = route.get("requisition")
    if not isinstance(requisition, str) or not requisition.isalnum() or len(requisition) > 80:
        return None
    from services.applications.owned_ats_fixture import OwnedATSFixtureError
    try:
        from services.applications.owned_ats_execution import (
            native_route,
            read_native_questionnaire,
        )
        if native_route(route, client.origin) is not None:
            return read_native_questionnaire(client, route)
        response = client.get(f"{client.origin}/ats/questions/{requisition}")
        if response.status_code != 200:
            return None
        return response.json()
    except OwnedATSFixtureError as error:
        if str(error) in {
            "OWNED_ATS_AUTH_REQUIRED",
            "OWNED_ATS_INTERVENTION_REQUIRED",
        }:
            raise
        return None
    except (httpx.HTTPError, ValueError):
        return None


def _answer_policy_problem(store, profile_id, expected, expected_answers):
    try:
        current = validate_answer_confidence_policy(get_answer_confidence_policy(store, profile_id))
        current_answers = store.profile(profile_id).get("answers", [])
    except Exception:
        # Database failures and malformed persisted policies must never admit a
        # browser, nor place raw exception text in the application's audit trail.
        return "ANSWER_POLICY_UNAVAILABLE"
    if current != expected:
        return "STALE_ANSWER_POLICY"
    return None if current_answers == expected_answers else "CHANGED_ANSWER"


def _stop_for_answer_policy(store, application, preflight, reason):
    blocked = {**preflight, "result": "UNKNOWN", "reason": reason}
    persist_preflight(store, application["id"], blocked)
    store.transition(application["id"], [application["state"]], "REVIEW_REQUIRED", reason)
    return blocked


def _preflight(store, application, route, profile, document_kinds, client,
               answer_bindings=None, reviewed_fingerprint=None, request_id=None,
               owner_approval=None, expected_profile_answers=None):
    questionnaire = _read_questionnaire(client, route)
    form_analysis = analyze_questionnaire(questionnaire)
    # Persist only the analyzer's allowlisted, value-free metadata projection.
    # Keep it separate from the legal preflight payload and implementation.
    with store.engine.begin() as connection:
        store._audit(connection, application["id"], "APPLICATION_FORM_ANALYSIS", form_analysis)
        observed = questionnaire.get("owned_native") if isinstance(questionnaire, dict) else None
        if isinstance(observed, dict):
            store._audit(connection, application["id"], "OWNED_ATS_FORM_OBSERVED", {
                "request_id": request_id, "route_id": application["route_id"], "profile_version": profile["version"],
                "document_version": application["document_version"], **observed,
            })
    bindings = (answer_bindings if isinstance(answer_bindings, dict)
                else bind_mock_answer_slots(profile.get("answers", [])))
    preflight_questionnaire = _questionnaire_with_mock_answer_bindings(questionnaire, bindings)
    preflight_profile = preflight_profile_answers(profile, bindings)
    try:
        policy = validate_answer_confidence_policy(
            get_answer_confidence_policy(store, application["profile_id"]))
    except Exception:
        policy = None
    metadata_fingerprint = None
    if isinstance(questionnaire, dict):
        try:
            metadata_fingerprint = questionnaire_fingerprint(questionnaire)
        except (TypeError, ValueError):
            metadata_fingerprint = None
    owner_approved_answers = {}
    if owner_approval is not None:
        from services.applications.owner_answer_approval import OneUseOwnerAnswerApproval
        scope = getattr(owner_approval, "scope", None)
        if (not isinstance(owner_approval, OneUseOwnerAnswerApproval)
                or scope is None
                or scope.profile_id != application.get("profile_id")
                or scope.application_id != application.get("id")
                or scope.route_id != route.get("id")
                or scope.profile_version != profile.get("version")
                or scope.form_fingerprint != metadata_fingerprint
                or (MOCK_ANSWER_SLOTS.get(scope.question_id) != scope.question
                    and (scope.question_id, scope.question) != ("country", "Country of residence"))
                or not isinstance(questionnaire, dict)
                or [q.get("label") for q in questionnaire.get("questions", [])
                    if isinstance(q, dict) and q.get("id") == scope.question_id] != [scope.question]
                or not owner_approval.matches(
                    profile_id=scope.profile_id,
                    application_id=scope.application_id,
                    route_id=scope.route_id,
                    profile_version=scope.profile_version,
                    form_fingerprint=metadata_fingerprint,
                    question_id=scope.question_id,
                    question=scope.question,
                )):
            result = build_preflight_result(
                preflight_profile, route, None, document_kinds,
                application_id=application["id"],
            )
            result.update({"result": "UNKNOWN", "reason": "OWNER_APPROVAL_VOID"})
            result["document_version"] = application["document_version"]
            persist_preflight(store, application["id"], result)
            store.transition(application["id"], [application["state"]], "REVIEW_REQUIRED",
                             "OWNER_APPROVAL_VOID")
            return result
        # This exact, transient answer is independent of all reusable slot bindings.
        # Preserve the real question label and the original form fingerprint.
        for row in preflight_questionnaire["questions"]:
            if row["id"] == scope.question_id:
                row["requirements"]["answer_ids"] = [scope.question_id]
        owner_approved_answers[scope.question_id] = {
            "question": scope.question,
            "answer_id": scope.question_id,
        }
    reviewed_answers = active_application_answer_reviews(
        store,
        application["profile_id"],
        application["id"],
        profile=profile,
        application=application,
        route=route,
        form_fingerprint=metadata_fingerprint,
    )
    if policy is None:
        result = build_preflight_result(preflight_profile, route, None, document_kinds,
                                        application_id=application["id"])
        result["reason"] = "ANSWER_POLICY_UNAVAILABLE"
    else:
        result = build_preflight_result(
            preflight_profile, route, preflight_questionnaire, document_kinds,
            application_id=application["id"], answer_confidence_policy=policy,
            review_profile_answers=profile.get("answers", []),
            reviewed_answers=reviewed_answers,
            review_form_fingerprint=metadata_fingerprint,
            owner_approved_answers=owner_approved_answers,
        )
    if metadata_fingerprint is not None:
        result["metadata_fingerprint"] = metadata_fingerprint
    _include_question_shape(result, questionnaire, form_analysis)
    if result["result"] == "PASS" and (
            form_analysis["status"] != "PASS"
            or any(field["ambiguous"] or (
                field["semantic_classification"] == "sensitive"
                and field["semantic_field_id"] not in {"resume_upload", "cover_letter_upload"})
                   for field in form_analysis["fields"])):
        # Sensitivity is retained per field in the review projection. Sensitive
        # controls remain unsupported/manual-review and are never promoted to
        # offline fills; they must not invalidate unrelated safe mappings.
        result.update({"result": "UNKNOWN", "reason": "FORM_ANALYSIS_REQUIRES_REVIEW"})
    result["document_version"] = application["document_version"]
    if reviewed_fingerprint is not None and result.get("metadata_fingerprint") != reviewed_fingerprint:
        result.update({"result": "UNKNOWN", "reason": "OWNED_ATS_REVIEW_STALE"})
    persist_preflight(store, application["id"], result)
    if result["result"] != "PASS":
        store.transition(application["id"], [application["state"]], "REVIEW_REQUIRED",
                         "QUESTION_PREFLIGHT_" + result["result"])
        return result

    # The browser must not start if the public metadata changed after evaluation.
    latest = _read_questionnaire(client, route)
    if (latest is None or questionnaire_fingerprint(latest) != result["metadata_fingerprint"]):
        stale = build_preflight_result(profile, route, latest, document_kinds,
                                       application_id=application["id"],
                                       answer_confidence_policy=policy,
                                       review_profile_answers=profile.get("answers", []))
        _include_question_shape(stale, latest, analyze_questionnaire(latest))
        stale.update({"reason": "STALE_PREFLIGHT", "result": "UNKNOWN",
                      "document_version": application["document_version"]})
        persist_preflight(store, application["id"], stale)
        store.transition(application["id"], [application["state"]], "REVIEW_REQUIRED",
                         "QUESTION_PREFLIGHT_STALE")
        return stale
    policy_problem = _answer_policy_problem(
        store, application["profile_id"], policy,
        profile.get("answers", []) if expected_profile_answers is None
        else expected_profile_answers,
    )
    if policy_problem is not None:
        return _stop_for_answer_policy(store, application, result, policy_problem)
    # Internal admission snapshot only: persist_preflight allowlists audit fields
    # and does not store this transient value or any answer values.
    result["_answer_confidence_policy"] = policy
    dynamic_modes = parse_qs(urlsplit(route.get("url", "")).query).get("dynamic", [])
    if not dynamic_modes:
        fixture_mode = ("ordinary-only"
                        if questionnaire.get("fixture_mode") == "ordinary-only" else None)
    elif len(dynamic_modes) == 1 and dynamic_modes[0] in {"known", "unknown"}:
        fixture_mode = dynamic_modes[0]
    else:
        fixture_mode = "unknown"
    result["_form_analysis"] = analyze_visible_questionnaire(
        questionnaire, fixture_mode=fixture_mode)
    # The reduced fixture must match the full ordinary-only schema. A missing
    # Country control in any other questionnaire is still a failure.
    if fixture_mode == "ordinary-only" and result["_form_analysis"].get("status") == "PASS":
        result["_ordinary_only"] = True
    return result


def _questionnaire_with_mock_answer_bindings(questionnaire, bindings):
    """Apply exact known slot IDs to preflight without changing the source fingerprint."""
    if not isinstance(questionnaire, dict) or not isinstance(questionnaire.get("questions"), list):
        return questionnaire
    questions = []
    for question in questionnaire["questions"]:
        if not isinstance(question, dict):
            questions.append(question)
            continue
        adapted = dict(question)
        slot_id = question.get("id")
        expected_label = MOCK_ANSWER_SLOTS.get(slot_id)
        if expected_label is not None:
            requirements = (dict(question["requirements"])
                            if isinstance(question.get("requirements"), dict) else {})
            label = question.get("label")
            if (isinstance(label, str)
                    and same_mock_question(label, expected_label)):
                fact = bindings.get(slot_id)
                requirements["answer_ids"] = [fact.id] if fact is not None else [slot_id]
            else:
                # A familiar identifier with a different question is unsupported.
                requirements["answer_ids"] = []
            adapted["requirements"] = requirements
        questions.append(adapted)
    return {**questionnaire, "questions": questions}


def _include_question_shape(result, questionnaire, form_analysis=None):
    """Retain bounded field rules and per-control review classification without answers."""
    if not isinstance(questionnaire, dict) or not isinstance(questionnaire.get("questions"), list):
        return
    mappings = {row.get("question_id"): row for row in result.get("mappings", [])
                if isinstance(row, dict) and isinstance(row.get("question_id"), str)}
    analyzed = form_analysis.get("fields") if isinstance(form_analysis, dict) else None
    analysis_by_id = {}
    if isinstance(analyzed, list) and len(analyzed) == len(questionnaire["questions"]):
        for question, analysis in zip(questionnaire["questions"], analyzed):
            if isinstance(question, dict) and isinstance(analysis, dict):
                analysis_by_id[question.get("id")] = analysis
    for question in questionnaire["questions"]:
        if not isinstance(question, dict):
            continue
        question_id = question.get("id")
        if not isinstance(question_id, str) or not _DYNAMIC_QUESTION_ID.fullmatch(question_id):
            continue
        row = mappings.get(question_id)
        if row is None:
            row = {"question_id": question_id, "question": question.get("label", ""),
                   "fact_ids": [], "answer_ids": [], "profile_paths": [],
                   "document_kinds": [], "application_context": []}
            result.setdefault("mappings", []).append(row)
            mappings[question_id] = row
        row["required"] = question.get("required") is True
        row["visible"] = question.get("visible", True) is True
        row["optional"] = question.get("required") is False
        row["conditional"] = any(key in question for key in (
            "condition", "required_when", "options_by"))
        row["repeatable"] = question.get("repeatable") is True
        raw_type = question.get("type", question.get("input_type", question.get("tag")))
        aliases = {"textarea": "text", "select-one": "select", "select-multiple": "select",
                   "radio": "choice", "input": "text", "checkbox": "boolean"}
        field_type = aliases.get(raw_type.casefold(), raw_type.casefold()) \
            if isinstance(raw_type, str) else None
        row["field_id"] = question_id
        row["metadata_provider"] = questionnaire.get("provider")
        row["metadata_tenant"] = questionnaire.get("tenant")
        row["metadata_requisition"] = questionnaire.get("requisition")
        row["metadata_revision"] = questionnaire.get("revision")
        row["type"] = field_type if field_type in {
            "text", "email", "number", "date", "file", "select", "boolean", "choice",
        } else "text"
        row["type_explicit"] = field_type in {
            "text", "email", "number", "date", "file", "select", "boolean", "choice",
        }
        options = question.get("options", [])
        if isinstance(options, list):
            row["options"] = [item.get("label") if isinstance(item, dict) else item
                               for item in options]
        else:
            row["options"] = []
        condition = question.get("condition")
        if isinstance(condition, dict):
            parent = condition.get("question_id")
            if isinstance(parent, str) and _DYNAMIC_QUESTION_ID.fullmatch(parent):
                row["depends_on"] = parent
                if set(condition) == {"question_id", "equals"}:
                    row["condition"] = dict(condition)
        options_by = question.get("options_by")
        if isinstance(options_by, dict):
            parent = options_by.get("question_id")
            choices = options_by.get("choices")
            if (isinstance(parent, str) and _DYNAMIC_QUESTION_ID.fullmatch(parent)
                    and isinstance(choices, dict)):
                row["depends_on"] = parent
                row["options_by"] = {"question_id": parent, "choices": choices}
        sections = question.get("optional_sections", [])
        if isinstance(question.get("optional_section_id"), str):
            sections = [question["optional_section_id"]]
        row["optional_sections"] = sections if isinstance(sections, list) else []
        group = question.get("repeatable_group")
        if row["repeatable"] and isinstance(group, str) and _DYNAMIC_QUESTION_ID.fullmatch(group):
            row["repeatable_group"] = group
            for source_key, target_key in (
                ("repeatable_min_rows", "repeatable_min_rows"),
                ("repeatable_max_rows", "repeatable_max_rows"),
                ("repeatable_group_required", "repeatable_group_required"),
                ("repeatable_group_visible", "repeatable_group_visible"),
            ):
                if source_key in question:
                    row[target_key] = question[source_key]
        analysis = analysis_by_id.get(question_id, {})
        sensitivity = analysis.get("sensitivity")
        ambiguous = analysis.get("ambiguous") is True
        sensitive = sensitivity != "STANDARD"
        supported = (row["type_explicit"] and not sensitive and not ambiguous
                     and row["type"] in {"text", "select", "boolean"})
        row["sensitivity"] = sensitivity if sensitivity in {
            "STANDARD", "SENSITIVE", "CREDENTIAL",
        } else "UNKNOWN"
        row["ambiguous"] = ambiguous
        row["supported"] = bool(supported)
        row["manual_review_required"] = not supported


def _record_dynamic_review(store, application_id, preflight, problem):
    # Persist a separate, value-free shape observation from actual bounded DOM
    # descriptors. It is not a rehearsal acknowledgement and cannot authorize
    # refill or submission.
    descriptors = problem.get("fields") if isinstance(problem, dict) else None
    from services.applications import mock_dynamic_review
    # Unavailable inspection supplies no descriptors, so it never writes an observation: a
    # fake empty observation would be a real-looking row that clears the durable shape requirement.
    record_shape = (problem.get("shape_observation") is True
        or (isinstance(descriptors, list) and any(isinstance(field, dict) and
            (field.get("optional") is True or field.get("repeatable") is True)
            for field in descriptors)))
    if record_shape:
        if not isinstance(descriptors, list):
            descriptors = []
        if len(descriptors) <= MAX_DYNAMIC_REQUIRED_FIELDS:
            current = latest_preflight(store, application_id)
            if (current is not None and current.get("is_current") is True
                    and current.get("metadata_fingerprint") == preflight.get("metadata_fingerprint")):
                from services.applications.rehearsal_store import RehearsalStoreError
                try:
                    mock_dynamic_review.observe(store, application_id, preflight, descriptors)
                except RehearsalStoreError:
                    # A malformed or stale observation remains review-required.
                    pass
    report = dict(preflight)
    mappings = list(report.get("mappings", []))
    known = {row.get("question_id") for row in mappings if isinstance(row, dict)}
    for field in problem.get("fields", []):
        question_id = field.get("question_id")
        valid_id = (isinstance(question_id, str)
                    and _DYNAMIC_QUESTION_ID.fullmatch(question_id))
        question_id = question_id if valid_id else "unknown-dynamic-field"
        if question_id in known:
            for row in mappings:
                if isinstance(row, dict) and row.get("question_id") == question_id:
                    row["visible"] = True
                    row["required"] = field.get("required") is True
                    row["optional"] = field.get("required") is False
                    row["conditional"] = field.get("conditional") is True or field.get("newly_required") is True
                    row["repeatable"] = field.get("repeatable") is True
            continue
        mappings.append({
            "question_id": question_id,
            "question": "A newly revealed field needs review.",
            "fact_ids": [], "answer_ids": [], "profile_paths": [],
            "document_kinds": [], "application_context": [],
            "required": field.get("required") is True,
            "optional": field.get("required") is False,
            "conditional": field.get("conditional") is True or field.get("newly_required") is True,
            "repeatable": field.get("repeatable") is True,
            "supported": False,
            "visible": True,
        })
        known.add(question_id)
    known_question = next((row.get("question") for row in mappings
                           if isinstance(row, dict)
                           and row.get("question_id") == problem["question_id"]
                           and isinstance(row.get("question"), str)
                           and row["question"].strip()), None)
    report.update({
        "result": "UNKNOWN",
        "reason": problem["reason"],
        "mappings": mappings,
        "missing": [{
            "question_id": problem["question_id"],
            "question": known_question or "A newly revealed required field needs review.",
            "required": True,
            "optional": False,
        }],
    })
    persist_preflight(store, application_id, report)
    store.transition(application_id, ["FILLING"], "REVIEW_REQUIRED", problem["reason"])
    return store.application(application_id)


def _form_match_field_specs(preflight, page_name):
    plan = MOCK_FORM_MATCH_FIELDS.get(page_name)
    if not isinstance(plan, tuple):
        raise FormMatchEvidenceError("FORM_MATCH_PLAN_UNAVAILABLE")
    labels = {}
    mappings = preflight.get("mappings") if isinstance(preflight, dict) else None
    if isinstance(mappings, list):
        for row in mappings:
            if (isinstance(row, dict) and isinstance(row.get("question_id"), str)
                    and row.get("question_id") not in labels):
                labels[row["question_id"]] = row.get("question")
    specs = []
    for entry in plan:
        if "question_id" in entry:
            if entry["question_id"] == "country" and preflight.get("_ordinary_only"):
                continue
            label = labels.get(entry["question_id"])
        else:
            label = entry.get("label")
        specs.append({"field_id": entry.get("field_id"), "label": label})
    return specs


def _match_form_page(store, application_id, preflight, page, page_name, check):
    try:
        specs = _form_match_field_specs(preflight, page_name)
        controls = extract_form_match_controls(
            page, selector_contract=MOCK_FORM_MATCH_SELECTORS, check=check,
        )
        result = match_form_fields(specs, controls)
    except FormMatchEvidenceError:
        result = {
            "status": "REVIEW_REQUIRED",
            "reason": "INVALID_MATCH_EVIDENCE",
            "fields": [],
            "controls": {},
        }
    payload = form_matching_audit_payload(page_name, result)
    with store.engine.begin() as connection:
        store._audit(connection, application_id, "APPLICATION_FORM_MATCHING", payload)
    return result


def _matched_controls(result):
    controls = result.get("controls") if isinstance(result, dict) else None
    if not isinstance(controls, dict):
        return {}
    matched = {}
    for row in result.get("fields", []):
        if (isinstance(row, dict) and row.get("status") == "MATCHED"
                and isinstance(row.get("control_id"), str)
                and isinstance(controls.get(row["control_id"]), dict)
                and isinstance(row.get("field_id"), str)):
            matched.setdefault(row["field_id"], controls[row["control_id"]])
    return matched


def _matched_locator(page, matched_controls, field_id):
    control = matched_controls.get(field_id)
    if not isinstance(control, dict):
        raise FormMatchEvidenceError("MATCHED_CONTROL_UNAVAILABLE")
    return matched_control_locator(page, control)


def _record_form_matching_review(store, application_id, preflight, result):
    reason = result.get("reason") if isinstance(result, dict) else None
    if not isinstance(reason, str) or not reason:
        reason = "MANUAL_REVIEW_REQUIRED"
    code = reason if reason.startswith("FORM_MATCHING_") else "FORM_MATCHING_" + reason
    report = dict(preflight)
    report.update({"result": "UNKNOWN", "reason": code})
    persist_preflight(store, application_id, report)
    current = store.application(application_id)["state"]
    store.transition(application_id, [current], "REVIEW_REQUIRED", code)
    return store.application(application_id)


def open_mock_authentication(store, application_id, attempt_id, mock_origin,
                             output_dir, check=None, on_process=None,
                             challenge_intervention=False):
    """Open the exact saved MOCK attempt for a deliberate manual sign-in.

    The user initiated this synchronous action from an AUTH_REQUIRED
    application. The helper owns eligibility checks and the headed browser
    lifetime; this adapter boundary deliberately does not resume, retry, or
    submit the application after the user closes the window.
    """
    from services.applications.manual_auth import open_manual_auth_window as open_window

    return open_window(store, application_id, attempt_id, mock_origin,
                       output_dir, check=check, on_process=on_process,
                       challenge_intervention=challenge_intervention)


def apply_mock(store, application_id, mock_origin, output_dir, submit=False, check=None,
               debug_capture=False, request_id=None, expected_fingerprint=None, *,
               fixture_browser_session=None, owner_approval=None):
    check = check or (lambda: None)
    if type(submit) is not bool:
        raise ValueError("Mock submission selection must be explicit boolean")
    if type(debug_capture) is not bool:
        raise ValueError("Browser debug capture selection must be explicit boolean")
    client = MockClient(mock_origin, check=check)
    try:
        application = store.application(application_id)
        with store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(m.routes.c.id == application["route_id"])).mappings().one())
            documents = list(connection.execute(select(m.documents).where(m.documents.c.application_id == application_id,
                m.documents.c.version == application["document_version"])).mappings())
        if application["target"] != "MOCK" or route["provider"] != "mock-ats" or not client.allowed(route["url"]):
            raise ValueError("This adapter supports only the configured local mock origin")
        ephemeral_fixture_context = _validate_fixture_mock_browser_session(
            fixture_browser_session, store, application, route, client, request_id)
        from services.applications.attempt_history import AttemptConflict
        from services.applications.owned_ats_execution import (
            execute_native,
            native_route,
            resume_fingerprint,
            validate_native_receipt,
        )
        native = native_route(route, client.origin)
        if ephemeral_fixture_context and native is not None:
            raise ValueError("FIXTURE_MOCK_SESSION_NATIVE_ROUTE_UNSUPPORTED")
        if native is not None:
            store.assert_workspace_mode("FIXTURE")
            if native["provider"] == "ashby" and submit is True:
                raise AttemptConflict("OWNED_ATS_ASHBY_SUBMISSION_UNSUPPORTED")
        def read_receipt():
            receipt = _receipt(client, application, route["requisition"])
            return (validate_native_receipt(store, application, route, client.origin, receipt)
                    if native is not None else receipt)

        if application["state"] == "CONFIRMED":
            return application
        if application["state"] in ("SUBMITTING", "SUBMISSION_UNCONFIRMED"):
            receipt = read_receipt()
            if receipt:
                record_mock_application_submitted(store, application_id)
                store.transition(application_id, [application["state"]], "CONFIRMED", "VERIFY_CONFIRMATION", receipt)
            elif application["state"] == "SUBMITTING":
                store.transition(application_id, ["SUBMITTING"], "SUBMISSION_UNCONFIRMED")
            return store.application(application_id)
        if application["state"] not in (
                "PREPARED", "DRY_RUN_COMPLETE", "REVIEW_REQUIRED", "AUTH_REQUIRED",
                "USER_INTERVENTION_REQUIRED"):
            return application
        from services.discovery.lifecycle import CLOSED_STATES
        with store.engine.connect() as connection:
            attributes = connection.execute(select(m.jobs.c.attributes).where(
                m.jobs.c.id == application["job_id"])).scalar_one()
        if attributes.get("status") in CLOSED_STATES:
            store.transition(application_id, [application["state"]], "REVIEW_REQUIRED", "JOB_CLOSED")
            return store.application(application_id)
        check()
        profile = store.profile(application["profile_id"], application["profile_version"])
        if owner_approval is not None:
            from services.applications.owner_answer_approval import OneUseOwnerAnswerApproval
            scope = getattr(owner_approval, "scope", None)
            if (not isinstance(owner_approval, OneUseOwnerAnswerApproval)
                    or scope is None
                    or scope.application_id != application_id
                    or scope.profile_id != application["profile_id"]
                    or scope.profile_version != profile.get("version")
                    or not owner_approval.answer.strip()):
                raise ValueError("OWNER_APPROVAL_VOID")
            # Override only this local profile snapshot. The answer is never
            # written to profile storage or copied into a queued operation.
            ephemeral = {
                "id": scope.question_id,
                "text": owner_approval.answer,
                "source": "Owner-confirmed for this application only",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }
            profile = {**profile, "answers": [
                row for row in profile.get("answers", [])
                if not isinstance(row, dict) or row.get("id") != scope.question_id
            ] + [ephemeral]}
        current_profile = store.profile(application["profile_id"])
        job = store.job(application["job_id"], application["profile_id"])
        if not _source_autofill_allowed(store, application, route, current_profile, native): return store.application(application_id)
        from services.applications.supporting_documents import (
            SupportingDocumentError, read_selected_files,
        )
        try:
            supporting_documents = read_selected_files(
                store, output_dir, application["profile_id"], application_id,
            )
        except SupportingDocumentError as error:
            store.transition(application_id, [application["state"]], "REVIEW_REQUIRED", error.code)
            raise ValueError(error.code) from None
        if native is not None and supporting_documents:
            raise ValueError("OWNED_ATS_SUPPORTING_DOCUMENTS_UNSUPPORTED")
        root = Path(output_dir).resolve() / application_id
        files = {}
        for document in documents:
            for extension, filename in document["files"].items():
                path = (root / filename).resolve()
                if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest() != document["sha256"][extension]:
                    raise ValueError("Prepared document integrity failed")
                files[(document["kind"], extension)] = path
        document_kinds = {document["kind"] for document in documents}
        if document_kinds == {"resume"}:
            from services.documents.generate import COVER_LETTER_COMPANY_UNVERIFIED_CODE
            from services.documents.history import application_omitted_documents
            omitted = application_omitted_documents(store, application_id)
            code = next((item["code"] for item in omitted
                         if item.get("kind") == "cover-letter"
                         and item.get("code") == COVER_LETTER_COMPANY_UNVERIFIED_CODE), None)
            store.transition(application_id, [application["state"]], "REVIEW_REQUIRED",
                             code or "PREPARED_DOCUMENT_SET_INCOMPLETE")
            return store.application(application_id)
        if document_kinds != {"resume", "cover-letter"}:
            raise ValueError("Prepared document set incomplete")
        try:
            for document in documents:
                text_path = files.get((document['kind'], 'txt'))
                if text_path is not None:
                    validate_avoid_list(text_path.read_text(encoding='utf-8'),
                        current_profile.get('preferences'),
                        'resume' if document['kind'] == 'resume' else 'cover letter')
        except PreparationError as error:
            store.transition(application_id, [application['state']], 'REVIEW_REQUIRED', error.code)
            raise
        resume = next(document for document in documents if document['kind']=='resume')
        letter = next(document for document in documents if document['kind']=='cover-letter')
        try:
            validate_document_job_binding(resume, job)
            from services.documents.cover_letter_preview import approved_company_context_job
            validation_job, _ = approved_company_context_job(
                store, job, application['profile_id'])
            validate_document_job_binding(
                letter, validation_job, profile_id=profile.get('id'))
            resume_context = resume.get('generation_context') or {}
            resume_stories = []
            if resume_context.get('story_refs'):
                from services.career_profile.story_selection import StorySelectionError, resolve_story_revisions
                try:
                    resume_stories = resolve_story_revisions(
                        store, application['profile_id'], resume_context['story_refs'],
                        resume['profile_version'], 'RESUME',
                    )
                except StorySelectionError as error:
                    raise PreparationError(error.code, str(error)) from error
            validate_stored_resume(
                {ext:path for (kind,ext),path in files.items() if kind=='resume'},
                profile, resume['fact_ids'], resume['template'], resume['generation_model'],
                generation_context=resume_context, selected_stories=resume_stories,
            )
            letter_context = letter.get('generation_context') or {}
            letter_stories = []
            if letter_context.get('story_refs'):
                from services.career_profile.story_selection import StorySelectionError, resolve_story_revisions
                try:
                    letter_stories = resolve_story_revisions(
                        store, application['profile_id'], letter_context['story_refs'],
                        letter['profile_version'], 'COVER_LETTER',
                    )
                except StorySelectionError as error:
                    raise PreparationError(error.code, str(error)) from error
            validate_stored_cover_letter(
                {ext:path for (kind,ext),path in files.items() if kind=='cover-letter'},
                profile, letter['fact_ids'], letter['template'], letter['generation_model'],
                generation_context=letter_context, selected_stories=letter_stories,
                job_title=validation_job['title'], job=validation_job,
            )
        except PreparationError as error:
            store.transition(application_id, [application['state']], 'REVIEW_REQUIRED', error.code)
            raise
        with store.engine.begin() as connection:
            store._audit(connection, application_id, 'RESUME_VALIDATED_BEFORE_USE',
                         {'validator': VALIDATOR, 'document_id': resume['id'], 'sha256': resume['sha256']})
            store._audit(connection, application_id, 'COVER_LETTER_VALIDATED_BEFORE_USE',
                         {'validator': VALIDATOR, 'document_id': letter['id'], 'sha256': letter['sha256']})
        answer_bindings = bind_mock_answer_slots(profile.get("answers", []))
        if owner_approval is not None:
            # A one-use response has no saved question and cannot enter the matcher.
            answer_bindings[scope.question_id] = Fact(**ephemeral)
        from services.applications.owned_ats_fixture import OwnedATSFixtureError
        try:
            preflight = _preflight(
                store, application, route, profile,
                {document["kind"] for document in documents}, client,
                answer_bindings,
                reviewed_fingerprint=resume_fingerprint(store, request_id) if native else None,
                request_id=request_id,
                owner_approval=owner_approval,
                expected_profile_answers=(
                    current_profile.get("answers", [])
                    if owner_approval is not None else None
                ),
            )
        except OwnedATSFixtureError as error:
            if native is None or str(error) not in {
                "OWNED_ATS_AUTH_REQUIRED",
                "OWNED_ATS_INTERVENTION_REQUIRED",
            }:
                raise
            from services.applications.attempt_history import finish_attempt, start_attempt
            reservation = start_attempt(
                store, application, route, documents,
                submit=submit, request_id=request_id,
                supporting_documents=supporting_documents,
                expected_fingerprint=expected_fingerprint,
            )
            if reservation["replayed"]:
                return store.application(application_id)
            attempt_id = reservation["id"]
            with store.engine.begin() as connection:
                connection.execute(update(m.attempts).where(
                    m.attempts.c.id == attempt_id
                ).values(steps=["NAVIGATE:COMPLETED", "DETECT_FORM:FAILED"]))
            barrier = "AUTH" if str(error) == "OWNED_ATS_AUTH_REQUIRED" else "INTERVENTION"
            current_state = store.application(application_id)["state"]
            completed = _stop_for_detected_barrier(
                store, application_id, barrier, current_state=current_state,
            )
            finish_attempt(store, attempt_id, completed, error=None)
            return completed
        if preflight["result"] != "PASS":
            return store.application(application_id)
        # Question-aware reusable-answer metadata is outside the legacy mock
        # form's Fact contract; only its original safety fields reach policy.
        if preflight.get("_ordinary_only"):
            answer_bindings = {k: v for k, v in answer_bindings.items() if k != "country"}
        mock_slots = [slot for slot in MOCK_ANSWER_SLOTS
                      if slot != "country" or not preflight.get("_ordinary_only")]
        if any(slot_id not in answer_bindings for slot_id in mock_slots):
            store.transition(application_id, [store.application(application_id)["state"]],
                             "REVIEW_REQUIRED", "QUESTION_PREFLIGHT_FAIL")
            return store.application(application_id)
        answers = [answer_bindings[slot_id] for slot_id in mock_slots]
        answer = {slot_id: answer_bindings[slot_id].text for slot_id in mock_slots}
        facts = select_verified_facts([Fact(id=row["fact_id"], **{key: row[key] for key in ("text", "source", "verified", "user_approved", "confidence")})
                                      for row in profile["facts"]], application["fact_ids"])
        from services.applications.upload_integrity import (
            snapshot_prepared, snapshot_supporting, attach_verified_files,
            verify_file_selection, record_verified_uploads,
        )
        # Freeze the exact validated bytes before browser admission. Passing a
        # filesystem path later would permit a validation/use race.
        upload_snapshots = {document["kind"]: snapshot_prepared(
            document, files[(document["kind"], "pdf")]) for document in documents}
        supporting_snapshots = [snapshot_supporting(document)
                                for document in supporting_documents]
        from services.applications.attempt_history import (
            start_attempt, finish_attempt, record_execution_context_opened,
        )
        reservation = start_attempt(store, application, route, documents,
                                    submit=submit, request_id=request_id,
                                    supporting_documents=supporting_documents,
                                    expected_fingerprint=expected_fingerprint)
        if reservation["replayed"]:
            return store.application(application_id)
        attempt_id = reservation["id"]
        attempt_error = None
        page = None
        browser = None
        browser_profile = None
        profile_use = None
        review_payload_error = None
        submit_payload_error = None
        unexpected_post_error = None
        browser_events = []
        browser_failure_handled = False
        active_step = None

        def append_attempt_step(step, status):
            # Persist only the fixed phase label and status. Never retain form
            # values, answer text, browser content, or exception messages here.
            with store.engine.begin() as connection:
                saved = connection.execute(select(m.attempts.c.steps).where(
                    m.attempts.c.id == attempt_id).with_for_update()).scalar_one()
                steps = list(saved or [])
                steps.append(f"{step}:{status}")
                connection.execute(update(m.attempts).where(
                    m.attempts.c.id == attempt_id).values(steps=steps))

        def start_step(step):
            nonlocal active_step
            if active_step is not None:
                raise RuntimeError("APPLICATION_TRACE_STEP_ALREADY_ACTIVE")
            append_attempt_step(step, "STARTED")
            active_step = step

        def finish_step(status):
            nonlocal active_step
            if active_step is None:
                return
            step = active_step
            with store.engine.begin() as connection:
                saved = connection.execute(select(m.attempts.c.steps).where(
                    m.attempts.c.id == attempt_id).with_for_update()).scalar_one()
                steps = list(saved or [])
                started = f"{step}:STARTED"
                if steps and steps[-1] == started:
                    steps[-1] = f"{step}:{status}"
                else:
                    steps.append(f"{step}:{status}")
                connection.execute(update(m.attempts).where(
                    m.attempts.c.id == attempt_id).values(steps=steps))
            active_step = None

        def handle_browser_failure(error):
            nonlocal browser_failure_handled
            barrier_stopped = False
            current = store.application(application_id)["state"]
            trace = store.application(application_id).get("trace") or []
            # The in-flight phase identifies where this attempt actually
            # stopped; fall back to the last transition for failures between
            # recorded phases.
            failed_step = active_step or (trace[-1] if trace else "UNKNOWN")
            if active_step is not None:
                finish_step("FAILED")
            if current == "SUBMITTING":
                receipt = read_receipt()
                if receipt:
                    record_mock_application_submitted(store, application_id)
                store.transition(application_id, ["SUBMITTING"], "CONFIRMED" if receipt else "SUBMISSION_UNCONFIRMED",
                                 "RECONCILE_CONFIRMATION", receipt)
            elif current == "FILLING":
                barrier = _failure_page_barrier(page, error)
                if barrier is not None:
                    _stop_for_detected_barrier(
                        store, application_id, barrier, current_state=current,
                        profile_use=profile_use)
                    barrier_stopped = True
                else:
                    store.transition(application_id, [current], "REVIEW_REQUIRED",
                                     "FORM_OR_DOCUMENT_ERROR")
            elif current == "READY_TO_SUBMIT":
                store.transition(application_id, [current], "REVIEW_REQUIRED",
                                 "FORM_OR_DOCUMENT_ERROR")
            if debug_capture and not _is_rq_timeout_error(error):
                try:
                    capture_browser_failure(
                        page, root / "debug-captures", attempt_id=attempt_id,
                        step=failed_step, configured_url=route.get("url"),
                        error=error, events=browser_events, check=check,
                    )
                except Exception as capture_error:
                    if _is_rq_timeout_error(capture_error):
                        raise
                    # Diagnostics must never alter application state or shadow
                    # the original browser failure.
                    pass
            browser_failure_handled = True
            return barrier_stopped

        try:
            policy_problem = _answer_policy_problem(
                store, application["profile_id"], preflight["_answer_confidence_policy"],
                (current_profile.get("answers", []) if owner_approval is not None
                 else profile.get("answers", [])),
            )
            if policy_problem is not None:
                _stop_for_answer_policy(store, application, preflight, policy_problem)
                return store.application(application_id)
            if unreviewed_answer_slots(
                    store, application, route, profile, preflight, answer_bindings,
                    owner_approved_slots=(
                        {owner_approval.scope.question_id}
                        if owner_approval is not None and preflight.get("result") == "PASS"
                        else set()
                    )):
                _stop_for_answer_policy(
                    store, application, preflight, "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED",
                )
                return store.application(application_id)
            native_operation_id = request_id or attempt_id
            browser_profile_binding = (
                OperationEphemeralBrowserProfile(
                    operation_id=native_operation_id,
                    application_id=application["id"],
                )
                if native is not None or ephemeral_fixture_context
                else ConfiguredPrivateBrowserProfile(
                    operation_id=native_operation_id,
                    application_id=application["id"],
                )
            )
            application_context = normalize_application_context(
                application=application,
                operation_id=native_operation_id,
                profile=profile,
                job=job,
                route=route,
                documents=documents,
                answer_bank=answer_bindings,
                browser_profile=browser_profile_binding,
                automation_policy=CurrentAutomationPolicy(
                    submission_requested=submit,
                ),
            )
            # Both owned mock execution paths consume this same normalized view;
            # the existing provider and private-profile gates remain below.
            profile = application_context.profile
            route = application_context.route
            documents = [application_context.resume, application_context.cover_letter]
            answer_bindings = application_context.answer_bank
            answers = [answer_bindings[slot_id] for slot_id in mock_slots]
            answer = {slot_id: answer_bindings[slot_id].text for slot_id in mock_slots}
            if native is not None:
                return execute_native(
                    context=application_context, store=store, application=application, route=route,
                    client=client, root=root,
                    profile=profile, documents=documents, upload_snapshots=upload_snapshots,
                    preflight=preflight, attempt_id=attempt_id, request_id=request_id, submit=submit,
                    confidence=min(fact.confidence for fact in (*facts, *answers)), check=check,
                    start_step=start_step, finish_step=finish_step,
                )
            with sync_playwright() as playwright:
                owned_session = None
                profile_use = None
                if application_context.browser_profile.scope == "OPERATION_EPHEMERAL_FIXTURE":
                    browser = playwright.chromium.launch(
                        headless=True, args=["--disable-gpu"],
                        timeout=_playwright_action_timeout_ms(check, 15000))
                    try:
                        context = browser.new_context(service_workers="block")
                    except BaseException:
                        try:
                            browser.close()
                        except Exception:
                            pass
                        raise
                else:
                    from services.applications.browser_profiles import browser_profile_path
                    from services.applications.browser_profiles import begin_owned_browser_session
                    browser_profile = browser_profile_path(root, initialize=True)
                    owned_session = begin_owned_browser_session(browser_profile)
                    try:
                        context = playwright.chromium.launch_persistent_context(str(browser_profile), headless=True,
                            args=["--disable-gpu"], timeout=_playwright_action_timeout_ms(check, 15000))
                    except BaseException:
                        # Launch failure does not prove the browser exited. Keep the gate closed.
                        owned_session.abandon()
                        raise
                try:
                    if browser_profile is not None:
                        from services.applications.browser_profile_metadata import (
                            DeferredProfileUse,
                        )
                        profile_use = DeferredProfileUse(
                            root, browser_profile, provider=route["provider"], site=client.origin)
                    record_execution_context_opened(store, attempt_id, application_id)

                    def guarded_route(browser_route):
                        nonlocal review_payload_error, submit_payload_error, unexpected_post_error
                        request = browser_route.request
                        if not client.allowed(request.url):
                            browser_route.abort()
                            return
                        if request.method == "POST":
                            request_path = urlsplit(request.url).path
                            if request_path == f"/ats/review/{route['requisition']}":
                                if not _review_payload_matches(
                                        request, profile, answer, upload_snapshots):
                                    review_payload_error = (
                                        "Mock submitted payload validation failed")
                                    browser_route.fulfill(
                                        status=400, content_type="text/html",
                                        body='<p role="alert">Validation failed</p>')
                                    return
                            elif request_path == f"/ats/submit/{route['requisition']}":
                                if not _submit_payload_matches(
                                        request, application_id, answer):
                                    submit_payload_error = (
                                        "Mock submitted payload validation failed")
                                    browser_route.fulfill(
                                        status=400, content_type="text/html",
                                        body='<p role="alert">Validation failed</p>')
                                    return
                            else:
                                unexpected_post_error = "Mock unrecognized POST blocked"
                                browser_route.fulfill(
                                    status=400, content_type="text/html",
                                    body='<p role="alert">Validation failed</p>')
                                return
                        browser_route.continue_()

                    context.route("**/*", guarded_route)
                    page = context.new_page()
                    if debug_capture:
                        subscribe_debug_events(page, browser_events)
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    start_step("NAVIGATE")
                    store.transition(application_id, [application["state"]], "FILLING", "NAVIGATE")
                    page.goto(route["url"], wait_until="domcontentloaded",
                              timeout=_playwright_action_timeout_ms(check, 15000))
                    check()
                    finish_step("COMPLETED")
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    start_step("DETECT_FORM")
                    barrier = _page_barrier(page)
                    finish_step("COMPLETED")
                    if barrier is not None:
                        return _stop_for_detected_barrier(
                            store, application_id, barrier,
                            profile_use=profile_use)
                    store.transition(application_id, ["FILLING"], "FILLING", "DETECT_FORM")
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    main_match_result = _match_form_page(
                        store, application_id, preflight, page, "main", check)
                    if main_match_result["status"] != "PASS":
                        return _record_form_matching_review(
                            store, application_id, preflight, main_match_result)
                    main_controls = _matched_controls(main_match_result)
                    start_step("UPLOAD_RESUME")
                    attach_verified_files(_matched_locator(page, main_controls, "resume"),
                                          [upload_snapshots["resume"]], check=check)
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    attach_verified_files(_matched_locator(page, main_controls, "cover-letter"),
                                          [upload_snapshots["cover-letter"]], check=check)
                    finish_step("COMPLETED")
                    store.transition(application_id, ["FILLING"], "FILLING", "UPLOAD_RESUME")
                    if supporting_documents:
                        start_step("UPLOAD_SUPPORTING_DOCUMENTS")
                        page.set_default_timeout(_playwright_action_timeout_ms(check))
                        attach_verified_files(_matched_locator(
                            page, main_controls, "supporting_documents"),
                                              supporting_snapshots, check=check)
                        finish_step("COMPLETED")
                        store.transition(application_id, ["FILLING"], "FILLING",
                                         "UPLOAD_SUPPORTING_DOCUMENTS")
                    check()
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    start_step("FILL_CONTACT")
                    _matched_locator(page, main_controls, "name").fill(profile["name"])
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    _matched_locator(page, main_controls, "email").fill(profile["email"])
                    finish_step("COMPLETED")
                    store.transition(application_id, ["FILLING"], "FILLING", "FILL_CONTACT")
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    start_step("FILL_LOCATION")
                    initial_controls = _visible_form_controls(page)
                    if initial_controls is None:
                        return _record_dynamic_review(store, application_id, preflight, {
                            "reason": "DYNAMIC_FORM_STATE_UNAVAILABLE",
                            "question_id": "dynamic-form",
                        })
                    if answer.get("country") is not None:
                        _matched_locator(page, main_controls, "country").select_option(
                            label=answer["country"])
                    dynamic_result = _inspect_dynamic_controls(page, initial_controls, preflight)
                    if dynamic_result is None:
                        return _record_dynamic_review(store, application_id, preflight, {
                            "reason": "DYNAMIC_FORM_STATE_UNAVAILABLE",
                            "question_id": "dynamic-form",
                        })
                    dynamic_problem = (dynamic_result if "reason" in dynamic_result else None)
                    current_controls = dynamic_result.get("current_controls", [])
                    delta_keys = {_dynamic_control_identity(field)
                                  for field in dynamic_result.get("fields", [])
                                  if isinstance(field, dict)}
                    shape_review_controls = [field for field in current_controls
                        if (field.get("optional") is True or field.get("repeatable") is True
                            or _dynamic_control_identity(field) in delta_keys)]
                    from services.applications import mock_dynamic_review
                    has_shape = any(field.get("optional") is True or field.get("repeatable") is True
                                    for field in shape_review_controls)
                    prior_shape = mock_dynamic_review.has_shape_observation(store, application_id)
                    if has_shape or prior_shape:
                        if (submit or not mock_dynamic_review.shape_choice_matches_current(
                                store, application_id, preflight, shape_review_controls)):
                            shape_question = next((field.get("question_id") for field in shape_review_controls
                                if field.get("optional") is True or field.get("repeatable") is True),
                                "dynamic-form")
                            return _record_dynamic_review(store, application_id, preflight, {
                                "reason": "MOCK_DYNAMIC_SHAPE_REVIEW_REQUIRED",
                                "question_id": shape_question,
                                "fields": shape_review_controls,
                                "shape_observation": True,
                            })
                    if dynamic_problem is not None:
                        from services.applications.mock_dynamic_review import fill_reviewed
                        controls_before_review = _visible_form_controls(page)
                        if (submit or dynamic_problem["reason"] != "DYNAMIC_REQUIRED_FIELDS_REVIEW_REQUIRED"
                                or not fill_reviewed(store, application_id, preflight,
                                                     shape_review_controls if (has_shape or prior_shape)
                                                     else dynamic_result["fields"], page, check,
                                                     timeout_ms=lambda: _playwright_action_timeout_ms(check))
                                or _visible_form_controls(page) != controls_before_review):
                            return _record_dynamic_review(store, application_id, preflight,
                                                          dynamic_problem)
                        store.transition(application_id, ["FILLING"], "FILLING",
                                         "REVIEWED_CONDITIONAL_DRY_RUN")
                        # These fields are required and reviewed, not optional.
                        dynamic_result = {"fields": []}
                    if dynamic_result.get("fields"):
                        updated = dict(preflight)
                        updated["mappings"] = list(preflight.get("mappings", []))
                        for field in dynamic_result["fields"]:
                            question_id = field.get("question_id")
                            if not isinstance(question_id, str) or not _DYNAMIC_QUESTION_ID.fullmatch(question_id):
                                question_id = "unknown-dynamic-field"
                            row = next((item for item in updated["mappings"]
                                        if isinstance(item, dict)
                                        and item.get("question_id") == question_id), None)
                            if row is None:
                                row = {
                                    "question_id": question_id,
                                    "question": "A newly revealed optional field needs review.",
                                    "fact_ids": [], "answer_ids": [], "profile_paths": [],
                                    "document_kinds": [], "application_context": [],
                                    "supported": False,
                                }
                                updated["mappings"].append(row)
                            row.update({
                                "required": False, "optional": True,
                                "conditional": field.get("conditional") is True,
                                "repeatable": field.get("repeatable") is True,
                                "visible": True,
                            })
                        persist_preflight(store, application_id, updated)
                    finish_step("COMPLETED")
                    start_step("ANSWER_STANDARD")
                    if answer["remote"] != "2025550123":
                        raise ValueError("Unresolved mandatory phone answer")
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    _matched_locator(page, main_controls, "remote").check()
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    _matched_locator(page, main_controls, "reviewed").check()
                    finish_step("COMPLETED")
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    pre_review_form_valid = page.locator("form").evaluate(
                        "form => form.checkValidity()") is True
                    if not pre_review_form_valid:
                        raise ApplicationValidationError("Mock form validation failed")
                    if not _prepared_identity_matches(page, profile, main_controls):
                        raise ApplicationValidationError(
                            "Mock identity or contact validation failed")
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    # Recheck after every autofill event, immediately before the
                    # review POST. Page scripts may have replaced selected Files.
                    upload_manifest = []
                    for field_id, snapshots in [("resume", [upload_snapshots["resume"]]),
                                             ("cover-letter", [upload_snapshots["cover-letter"]]),
                                             *([("supporting_documents", supporting_snapshots)]
                                               if supporting_snapshots else [])]:
                        page.set_default_timeout(_playwright_action_timeout_ms(check))
                        upload_manifest.extend(verify_file_selection(
                            _matched_locator(page, main_controls, field_id), snapshots, check=check))
                    record_verified_uploads(store, application_id, attempt_id, upload_manifest)
                    check()
                    # Capture only the bounded, visible, enabled structural
                    # controls before the review navigation replaces the form.
                    pre_review_controls = _visible_form_controls(page)
                    pre_review_questionnaire_sha256 = preflight.get("metadata_fingerprint")
                    page.get_by_role("button", name="Review application", exact=True).click()
                    check()
                    if review_payload_error is not None:
                        raise ApplicationValidationError(review_payload_error)
                    if unexpected_post_error is not None:
                        raise ApplicationValidationError(unexpected_post_error)
                    barrier = _page_barrier(page)
                    if barrier is not None:
                        return _stop_for_detected_barrier(
                            store, application_id, barrier,
                            profile_use=profile_use)
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    # A login can expire after the form work but before review.
                    # Detect that explicit boundary instead of misreporting it as
                    # a validation/document failure; keep all completed phases.
                    page.locator('[data-validated="true"], [data-auth-required]').first.wait_for()
                    check()
                    if page.locator("[data-auth-required]").count() > 0:
                        store.transition(application_id, ["FILLING"], "AUTH_REQUIRED",
                                         "AUTH_REQUIRED")
                        # Written with the use record, after the browser is gone.
                        if profile_use is not None:
                            profile_use.auth_required = True
                        return store.application(application_id)
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    barrier = _page_barrier(page)
                    if barrier is not None:
                        return _stop_for_detected_barrier(
                            store, application_id, barrier,
                            profile_use=profile_use)
                    review_match_result = _match_form_page(
                        store, application_id, preflight, page, "review", check)
                    if review_match_result["status"] != "PASS":
                        return _record_form_matching_review(
                            store, application_id, preflight, review_match_result)
                    review_controls = _matched_controls(review_match_result)
                    start_step("ANSWER_CUSTOM")
                    _matched_locator(page, review_controls, "application-id").fill(application_id)
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    _matched_locator(page, review_controls, "fixture_question").fill(answer["fixture_question"])
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    barrier = _page_barrier(page)
                    if barrier is not None:
                        finish_step("FAILED")
                        return _stop_for_detected_barrier(
                            store, application_id, barrier,
                            profile_use=profile_use)
                    _matched_locator(page, review_controls, "confirmed").check()
                    finish_step("COMPLETED")
                    start_step("VALIDATE")
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    confirmation_form_valid = page.locator("form").evaluate(
                        "form => form.checkValidity()") is True
                    if not confirmation_form_valid:
                        raise ApplicationValidationError("Mock review validation failed")
                    confirmation_controls = _visible_form_controls(page)
                    barrier = _page_barrier(page)
                    if barrier is not None:
                        finish_step("FAILED")
                        return _stop_for_detected_barrier(
                            store, application_id, barrier,
                            profile_use=profile_use)
                    finish_step("COMPLETED")
                    store.transition(application_id, ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
                    if not submit:
                        store.transition(application_id, ["READY_TO_SUBMIT"], "DRY_RUN_COMPLETE", "STOP_BEFORE_SUBMIT")
                        return store.application(application_id)
                    record_form_classification_receipt(
                        store, application_id=application_id, attempt_id=attempt_id,
                        route_id=application["route_id"],
                        profile_version=application["profile_version"],
                        document_version=application["document_version"],
                        questionnaire_sha256=pre_review_questionnaire_sha256,
                        form_valid=pre_review_form_valid,
                        confirmation_form_valid=confirmation_form_valid,
                        expected_analysis=preflight.get("_form_analysis"),
                        observed_analysis=analyze_rendered_stages(
                            pre_review_controls, confirmation_controls),
                    )
                    decision = _authorize(
                        store, application_id,
                        min(fact.confidence for fact in (*facts, *answers)),
                        policy=application_context.automation_policy.resolve_for_submission(),
                        check=check, active_attempt_id=attempt_id)
                    if not decision.allowed:
                        store.transition(application_id, ["READY_TO_SUBMIT"], "REVIEW_REQUIRED", "POLICY_GATE")
                        if "JOB_CLOSED" in decision.reasons:
                            store.transition(application_id, ["REVIEW_REQUIRED"], "REVIEW_REQUIRED", "JOB_CLOSED")
                        return store.application(application_id)
                    # The operation deadline may expire after the durable
                    # reservation commits but before the irreversible submit
                    # click. Reconcile conservatively without clicking.
                    start_step("SUBMIT")
                    check()
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    page.get_by_role("button", name="Submit mock application", exact=True).click()
                    check()
                    if submit_payload_error is not None:
                        raise ApplicationValidationError(submit_payload_error)
                    if unexpected_post_error is not None:
                        raise ApplicationValidationError(unexpected_post_error)
                    record_mock_application_submitted(store, application_id)
                    finish_step("COMPLETED")
                    start_step("VERIFY_CONFIRMATION")
                    page.set_default_timeout(_playwright_action_timeout_ms(check))
                    confirmation = page.locator("[data-confirmation]")
                    confirmation.wait_for(
                        timeout=_playwright_action_timeout_ms(check))
                    receipt = _receipt(
                        client, application, route["requisition"],
                        observed_url=page.url,
                        observed_text=" ".join(page.locator("body").inner_text().split()),
                        observed_reference=confirmation.get_attribute("data-confirmation"))
                    if receipt is None:
                        raise ValueError("Mock receipt missing or invalid after submission")
                    store.transition(application_id, ["SUBMITTING"], "CONFIRMED", "VERIFY_CONFIRMATION", receipt)
                    finish_step("COMPLETED")
                    return store.application(application_id)
                except Exception as error:
                    if handle_browser_failure(error):
                        return store.application(application_id)
                    raise
                finally:
                    try:
                        if owned_session is not None:
                            try:
                                context.close()
                            except BaseException:
                                owned_session.abandon()
                                raise
                            # The persistent context has exited. End the session:
                            # remove only ACEs absent from the pre-launch baseline.
                            session_ended = owned_session.end()
                            if profile_use is not None:
                                profile_use.write_after(session_ended)
                        else:
                            context.close()
                    finally:
                        if browser is not None:
                            browser.close()
        except Exception as error:
            attempt_error = error
            if not browser_failure_handled:
                handle_browser_failure(error)
            raise
        finally:
            completed = store.application(application_id)
            finish_attempt(store, attempt_id, completed, error=attempt_error)
    finally:
        client.close()


def _source_autofill_allowed(store, application, route, profile, native=None):
    from services.applications.source_policy_gate import evaluate_source_autofill
    provider = native.get("provider") if isinstance(native, dict) else route.get("provider")
    decision = evaluate_source_autofill(profile, provider)
    if decision.allowed:
        return True
    store.transition(application["id"], [application["state"]], "REVIEW_REQUIRED",
                     decision.reasons[0])
    return False
