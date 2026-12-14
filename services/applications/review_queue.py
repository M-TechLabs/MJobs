"""Read-only typed review-queue blockers persisted with one saved application.

Each blocker is projected from an already persisted record: the application
state/trace, the current question-preflight audit payload, or the stored
document revision. Nothing here mutates application state, answers a question,
starts automation, or submits anything.
"""
from __future__ import annotations

import re

from sqlalchemy import select

from packages.persistence import models as m

MAX_BLOCKERS = 32
MAX_QUESTION_DETAILS = 20
MAX_DOCUMENTS = 8

TERMINAL_STATES = {"CONFIRMED", "EXTERNALLY_APPLIED", "CANCELLED"}
CAPTCHA_MARKER = "CAPTCHA_REQUIRED"
SENSITIVE_REASON = "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION"
UNSUPPORTED_ATS_REASON = "UNSUPPORTED_ATS"

CATEGORY_LABELS = {
    "CAPTCHA": "CAPTCHA needs your attention",
    "LOGIN": "Login required",
    "UNKNOWN_QUESTION": "Unknown question",
    "SENSITIVE_QUESTION": "Sensitive question",
    "LOW_CONFIDENCE_FIELD": "Low-confidence field",
    "UNSUPPORTED_ATS": "Unsupported ATS",
    "AMBIGUOUS_SUBMISSION": "Submission result is unconfirmed",
    "DOCUMENT_VALIDATION": "Document validation",
}

_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def _text(value, limit=300):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _blocker(category, explanation, action, *, source, codes=None,
             questions=None, preflight=None):
    return {
        "category": category,
        "label": CATEGORY_LABELS[category],
        "explanation": explanation,
        "action": action,
        "source": source,
        "persisted_codes": [code for code in (codes or []) if _text(code)],
        "questions": questions or [],
        "preflight": preflight,
    }


def _question_details(preflight):
    details = []
    rows = preflight.get("missing")
    if not isinstance(rows, list):
        return details
    for row in rows[:MAX_QUESTION_DETAILS]:
        if not isinstance(row, dict):
            continue
        question_id = row.get("question_id")
        question = _text(row.get("question"))
        if not isinstance(question_id, str) or not _IDENTIFIER.fullmatch(question_id):
            continue
        if not question:
            continue
        missing = []
        for key, legacy_label in (
                ("fact_ids", "facts"), ("answer_ids", "answers"),
                ("profile_paths", "profile"), ("document_kinds", "documents"),
                ("application_context", "application")):
            values = row.get(key)
            if isinstance(values, list):
                clean = [_text(value, 80) for value in values
                         if isinstance(value, str) and _text(value, 80)]
                if clean:
                    missing.append(f"{legacy_label}: {', '.join(clean[:20])}")
        details.append({
            "question_id": question_id,
            "question": question,
            "missing": "; ".join(missing),
        })
    return details


def _mock_login_explanation(application, operation_mode):
    if application.get("target") != "MOCK":
        return ("The saved application is waiting for provider sign-in. Open the "
                "saved application review. Sign in yourself through the provider's "
                "normal login flow, then check its saved status.")
    if operation_mode == "FIXTURE":
        return ("The saved application is waiting for fixture sign-in. Open the saved "
                "application review, then choose Open MOCK sign-in to open the "
                "fixture browser. Rerun is a separate action.")
    if operation_mode == "PERSONAL":
        return ("MOCK sign-in is unavailable in personal mode. Open the saved "
                "application review to check its status.")
    return ("Open the saved application review to check which MOCK actions are "
            "available.")


def _state_blockers(application, operation_mode):
    state = application.get("state")
    target = application.get("target")
    blockers = []
    if state == "AUTH_REQUIRED":
        blockers.append(_blocker(
            "LOGIN",
            "Persisted application state AUTH_REQUIRED: " +
            _mock_login_explanation(application, operation_mode),
            ("Open the saved application review and check the recorded sign-in "
             "status before choosing a next action."),
            source="application_state", codes=[state],
        ))
    if state == "USER_INTERVENTION_REQUIRED":
        trace = application.get("trace")
        last = trace[-1] if isinstance(trace, list) and trace else None
        if last == CAPTCHA_MARKER:
            if target == "MOCK":
                blockers.append(_blocker(
                    "CAPTCHA",
                    ("Persisted application state USER_INTERVENTION_REQUIRED with "
                     "the CAPTCHA_REQUIRED marker: Simulated CAPTCHA stopped the "
                     "run."),
                    ("Open the saved application review to inspect the recorded "
                     "stop. Rerun is a separate action."),
                    source="application_state",
                    codes=[state, CAPTCHA_MARKER],
                ))
            else:
                blockers.append(_blocker(
                    "CAPTCHA",
                    ("Persisted application state USER_INTERVENTION_REQUIRED with "
                     "the CAPTCHA_REQUIRED marker: a provider CAPTCHA stopped the "
                     "run."),
                    ("Complete the CAPTCHA yourself on the provider's page. Then "
                     "reopen the saved application review and check its saved "
                     "status."),
                    source="application_state",
                    codes=[state, CAPTCHA_MARKER],
                ))
    if state == "SUBMISSION_UNCONFIRMED":
        blockers.append(_blocker(
            "AMBIGUOUS_SUBMISSION",
            ("Persisted application state SUBMISSION_UNCONFIRMED: the last "
             "attempt's result is uncertain and must not be retried."),
            ("Check the provider's receipt or application history before another "
             "attempt. Open the application review to inspect confirmation evidence; "
             "do not retry while the result is uncertain."),
            source="application_state", codes=[state],
        ))
    return blockers


def _preflight_blockers(preflight):
    if not isinstance(preflight, dict) or preflight.get("is_current") is not True:
        return []
    result = preflight.get("result")
    reason = _text(preflight.get("reason"), 200) or "NO_PERSISTED_REASON"
    questions = _question_details(preflight)
    legacy_preflight = {"result": result, "reason": preflight.get("reason")}
    blockers = _low_confidence_blockers(preflight)
    if result not in ("UNKNOWN", "FAIL"):
        return blockers
    if reason == SENSITIVE_REASON:
        blockers.append(_blocker(
            "SENSITIVE_QUESTION",
            (f"{reason}: a required question "
             "is sensitive or legal and cannot be answered automatically."),
            ("Review the flagged required question manually against your profile "
             "and the application policy. Do not save an answer or proceed with "
             "automation until you have resolved the review."),
            source="question_preflight", codes=[result, reason],
            questions=questions,
            preflight=legacy_preflight,
        ))
        return blockers
    if reason == UNSUPPORTED_ATS_REASON:
        blockers.append(_blocker(
            "UNSUPPORTED_ATS",
            (f"{reason}: this employer ATS has "
             "no supported question preflight for this route."),
            ("Open the saved application review to inspect its route and available "
             "manual options. Do not proceed with automated answers or submission."),
            source="question_preflight", codes=[result, reason],
            preflight=legacy_preflight,
        ))
        return blockers
    blockers.append(_blocker(
        "UNKNOWN_QUESTION",
        (f"{reason}: persisted question preflight result {result}; the required "
         "questions are not resolved by current persisted "
         "evidence."),
        ("Open the saved application review, inspect the unresolved questions and "
         "their persisted evidence, and explicitly review any answer before "
         "saving it."),
        source="question_preflight", codes=[result, reason],
        questions=questions,
        preflight=legacy_preflight,
    ))
    return blockers


def _low_confidence_blockers(preflight):
    fields = preflight.get("dynamic_fields")
    if not isinstance(fields, list):
        return []
    rows = []
    for field in fields:
        if not isinstance(field, dict) or field.get("manual_review_required") is not True:
            continue
        field_id = field.get("field_id")
        if not isinstance(field_id, str) or not _IDENTIFIER.fullmatch(field_id):
            continue
        label = _text(field.get("label"), 200) or "Unlabelled field"
        rows.append({"field_id": field_id, "label": label})
        if len(rows) >= MAX_QUESTION_DETAILS:
            break
    if not rows:
        return []
    names = "; ".join(f"{row['label']} ({row['field_id']})" for row in rows)
    return [_blocker(
        "LOW_CONFIDENCE_FIELD",
        ("Persisted dynamic form metadata marks these fields for manual review "
         f"because their identity, options, or sensitivity is not confidently "
         f"resolved: {names}."),
        ("Open the saved application review and confirm each flagged field "
         "yourself. Do not automate these fields or submit until they are "
         "reviewed."),
        source="question_preflight",
        codes=["MANUAL_REVIEW_REQUIRED"],
        questions=rows,
        preflight={
            "result": preflight.get("result"),
            "reason": preflight.get("reason"),
        },
    )]


def _valid_claim_validation(value):
    if not isinstance(value, dict):
        return False
    if not _text(value.get("strategy")):
        return False
    claims = value.get("claims")
    return isinstance(claims, list) and bool(claims) and all(
        isinstance(row, dict) for row in claims)


def _current_documents(store, application):
    version = application.get("document_version")
    if type(version) is not int or version < 1:
        return []
    try:
        with store.engine.connect() as connection:
            rows = connection.execute(select(m.documents).where(
                m.documents.c.application_id == application["id"],
                m.documents.c.version == version,
            )).mappings()
            return [dict(row) for row in rows][:MAX_DOCUMENTS]
    except Exception:
        return []


def _stored_fact_ids(store, application, versions):
    try:
        with store.engine.connect() as connection:
            rows = connection.execute(select(m.facts.c.version, m.facts.c.fact_id).where(
                m.facts.c.profile_id == application["profile_id"],
                m.facts.c.version.in_(versions),
            )).mappings()
            return {(row["version"], row["fact_id"]) for row in rows}
    except Exception:
        return None


def _document_blockers(store, application):
    documents = _current_documents(store, application)
    if not documents:
        return []
    problems = []
    versions = sorted({row.get("profile_version") for row in documents
                       if isinstance(row.get("profile_version"), str)})
    stored_facts = _stored_fact_ids(store, application, versions) if versions else set()
    for document in documents:
        kind = _text(document.get("kind"), 64) or "document"
        version = document.get("version")
        context = document.get("generation_context")
        claim = context.get("claim_validation") if isinstance(context, dict) else None
        if not _valid_claim_validation(claim):
            problems.append(
                f"stored {kind} revision {version} has no validated claim record")
            continue
        fact_ids = document.get("fact_ids")
        if stored_facts is not None and isinstance(fact_ids, list):
            missing = [fact_id for fact_id in fact_ids
                       if isinstance(fact_id, str)
                       and (document.get("profile_version"), fact_id) not in stored_facts]
            if missing:
                problems.append(
                    f"stored {kind} revision {version} references {len(missing)} "
                    "career fact(s) absent from its profile revision")
    if not problems:
        return []
    return [_blocker(
        "DOCUMENT_VALIDATION",
        ("Persisted document validation is incomplete for the current saved "
         "revision: " + "; ".join(problems[:MAX_DOCUMENTS]) + "."),
        ("Open the saved application review, regenerate the affected documents "
         "from approved facts, and review the new revision. Do not use or send an "
         "unvalidated document."),
        source="application_document",
        codes=["DOCUMENT_NOT_VALIDATED"],
    )]


def derive_review_blockers(store, application, operation_mode=None):
    """Return the bounded typed blockers persisted for this application.

    Profile isolation is the caller's contract: ``application`` must already be
    resolved for the request's profile. Terminal applications never reopen a
    review blocker from retained historical evidence.
    """
    if not isinstance(application, dict):
        return []
    if application.get("state") in TERMINAL_STATES:
        return []
    blockers = []
    blockers.extend(_state_blockers(application, operation_mode))
    blockers.extend(_preflight_blockers(application.get("question_preflight")))
    blockers.extend(_document_blockers(store, application))
    return blockers[:MAX_BLOCKERS]
