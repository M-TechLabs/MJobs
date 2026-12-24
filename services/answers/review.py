"""Value-free reuse decisions shared by answer suggestions and preflight.

A match is advisory evidence only. It does not approve an answer for export,
autofill, or submission. Existing application-specific review remains required.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re

from services.documents.answers import (
    DEFAULT_ANSWER_CONFIDENCE_POLICY,
    _SENSITIVE_TERMS,
    match_answer_question,
    validate_answer_confidence_policy,
)
from services.documents.answer_confidence import (
    confidence_allowed,
    saved_match_confidence,
)
from services.documents.sensitive_answer_policy import classify_sensitive_category
from services.documents.answer_automatic_policy import is_restricted_personal_content


_MEDICAL = re.compile(
    r"\b(?:medical(?!\s+software\b)\w*|health(?:care)?\s+(?:condition|status|history)|"
    r"(?:your|my)\s+(?:own\s+)?blood\s+pressure|"
    r"diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*|"
    r"cancer\w*\b(?!\s*(?:registry|registries|research|data|database|datasets?|"
    r"analytics|screening|statistics|report|reports|policy|program|programs|center|"
    r"centre|institute|trial|trials))|tumou?r\w*|chemotherapy|"
    r"being\s+treated|treated\s+(?:for|with)|epilepsy|"
    r"(?:depression|anxiety|adhd)\b(?!\s*(?:screening|research|registry|data|"
    r"software|tools?|platforms?|apps?))|"
    r"(?<!patient )(?<!patients )(?<!patient with )(?<!patients with )diabetes"
    r"\b(?!\s*(?:registry|registries|research|data|database|datasets?|software|"
    r"platforms?|tools?|systems?|management))|"
    r"hospitaliz\w*|pregnan\w*|"
    r"mental\s+(?:health|illness|condition|disorder)(?!\s*(?:software|platform|app|"
    r"platforms?|tools?|systems?|records?|data|services?|clinic|ehr|emr|electronic\s+"
    r"health\s+records?|health\s+records?|practice\s+management|interoperability|"
    r"billing|documentation|vendors?|products?|solutions?|registry|registries|"
    r"research)))\b", re.IGNORECASE,
)
_MEDICAL_SOFTWARE = re.compile(r"\bmedical\s+software\b", re.IGNORECASE)
_MEDICAL_SOFTWARE_USE = re.compile(
    r"(?:(?:which|what) medical software (have you used|did you use|do you use)|"
    r"(have you used|did you use|do you use) medical software)(?: (.+))?",
)
_GENERIC_MEDICAL_SOFTWARE_QUESTION = re.compile(
    r"(?:medical\s+software|"
    r"medical\s+software\s+(?:experience|background|tools?|platforms?|systems?|"
    r"applications?|products?|vendors?)|"
    r"(?:do|did)\s+you\s+(?:have|get)\s+(?:any\s+)?(?:experience|background)\s+"
    r"(?:with|using|in)\s+medical\s+software|"
    r"(?:what|how)\s+(?:is|was)\s+your\s+(?:experience|background)\s+"
    r"(?:with|using|in)\s+medical\s+software|"
    r"how\s+have\s+you\s+(?:used|worked\s+with)\s+medical\s+software)",
)
_SOFTWARE_WORK_CONTEXTS = {"at work", "in clinical practice", "in a clinical setting", "in your role"}
_SOFTWARE_PROFESSIONAL_NOUNS = {"patients", "clients", "registry", "registries"}
_SOFTWARE_CLINICAL_TARGETS = {"care plans", "documentation", "outcomes", "records", "workflows"}
_SOFTWARE_NON_DESCRIPTORS = {
    "about", "alongside", "and", "as", "for", "from", "including", "of", "or", "that", "then",
    "to", "when", "which", "while", "who", "with", "without",
    "i", "me", "my", "mine", "myself", "our", "own", "personal", "personally", "self", "us",
    "you", "your", "yours", "yourself",
}
# Recognize an applicant's stated condition without treating a condition used
# to describe patients, software, or professional work as personal disclosure.
_KNOWN_HEALTH_TERM = r"(?:asthma|epilepsy|diabetes|migraines?|seizures?|symptoms?)"
_PERSONAL_HEALTH_CONTEXT = re.compile(
    r"\b(?:(?:your|my)\s+(?:own\s+)?|"
    r"i\s+(?:currently\s+)?(?:have|had|live with|suffer from|was diagnosed with)\s+|"
    r"i['’]m\s+(?:living with|diagnosed with)\s+|"
    r"(?:do you (?:currently\s+)?(?:have|live with)|"
    r"have you (?:ever\s+)?(?:had|experienced|been treated for))\s+)"
    rf"{_KNOWN_HEALTH_TERM}\b"
    r"(?!\s+(?:patients?|clients?|registr(?:y|ies)|research|(?:management\s+)?software)\b)",
    re.IGNORECASE,
)
_LEGAL_OR_PRIVATE = re.compile(
    r"\b(?:social security(?: number)?|ssn|national id|arrest\w*|"
    r"restrictive covenants?|legal certifications?|"
    r"permi(?:tted|ssion) to work|allow\w* to work)\b", re.IGNORECASE,
)
_BINDING_FIELDS = ("id", "question", "text", "source", "confidence", "verified",
                   "user_approved", "requires_review", "allowed_for_auto_use")


def _is_professional_medical_software_question(question):
    # Exempt complete questions about tool experience or professional use.
    # A work-related fragment cannot exempt a separate request about the applicant.
    normalized = " ".join(question.casefold().strip().removesuffix("?").split())
    if _GENERIC_MEDICAL_SOFTWARE_QUESTION.fullmatch(normalized):
        return True
    match = _MEDICAL_SOFTWARE_USE.fullmatch(normalized)
    if match is None:
        return False
    open_use, yes_no_use, context = match.groups()
    if context is None:
        return (open_use or yes_no_use) != "do you use"
    if context in _SOFTWARE_WORK_CONTEXTS:
        return True
    words = context.removesuffix(" while traveling").split()
    if len(words) < 3 or words[0] != "to" or words[1] not in {"manage", "monitor", "track", "record", "document"}:
        return False
    target = words[2:]
    # Accept a short professional noun phrase, with no additional clause.
    if len(target) > 3 or not all(word.isalpha() for word in target):
        return False
    first, *rest = target
    if any(word in _SOFTWARE_NON_DESCRIPTORS for word in rest):
        return False
    if first == "your":
        # Possession is safe here only when it describes a professional role or registry.
        return bool(rest) and rest[-1] in _SOFTWARE_PROFESSIONAL_NOUNS
    if first in _SOFTWARE_NON_DESCRIPTORS:
        return False
    if target[-1] in _SOFTWARE_PROFESSIONAL_NOUNS:
        return True
    subject = " ".join(rest)
    if first in {"patient", "patients"}:
        return (
            subject in _SOFTWARE_CLINICAL_TARGETS
            or subject == "blood pressure"
            or re.fullmatch(_KNOWN_HEALTH_TERM, subject) is not None
        )
    return first in {"clinical", "clinic"} and subject in _SOFTWARE_CLINICAL_TARGETS


def is_review_sensitive_question(question):
    """Recognize known private, demographic and legal wording without inference."""
    return isinstance(question, str) and bool(
        _SENSITIVE_TERMS.search(question) or _MEDICAL.search(question)
        or _PERSONAL_HEALTH_CONTEXT.search(question)
        or _LEGAL_OR_PRIVATE.search(question)
        or classify_sensitive_category(question) is not None
        or (_MEDICAL_SOFTWARE.search(question) and not _is_professional_medical_software_question(question))
    )


def _snapshot_value(value):
    # Only profile scalar fields participate. Unexpected values cannot introduce
    # executable serialization or leak arbitrary profile objects into a result.
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return {"invalid_type": type(value).__name__}


def assess_answer_review(question, profile_answers, policy=None, *, expected_fingerprint=None):
    """Assess one question against a bounded immutable saved-answer snapshot.

    ``matches`` contains IDs and matching evidence, never answer values. A
    conflicting, unknown, sensitive, or changed snapshot returns no reusable IDs.
    Consumers can bind a pending review to ``fingerprint`` and re-evaluate on
    resume; an old fingerprint cannot establish approval of new answer bytes.
    """
    policy = validate_answer_confidence_policy(
        dict(DEFAULT_ANSWER_CONFIDENCE_POLICY) if policy is None else policy,
    )
    valid_question = isinstance(question, str) and bool(question.strip()) and len(question) <= 2000
    valid_rows = isinstance(profile_answers, (list, tuple)) and len(profile_answers) <= 1000
    rows = [row for row in profile_answers if isinstance(row, dict)] if valid_rows else []
    bindings = [{field: _snapshot_value(row.get(field)) for field in _BINDING_FIELDS} for row in rows]
    # Canonical row order makes database readback ordering immaterial.
    encoded_rows = sorted(json.dumps(row, sort_keys=True, ensure_ascii=True) for row in bindings)
    encoded = json.dumps({"schema": 1, "question": question if valid_question else None,
                          "answers": encoded_rows, "policy": policy,
                          "valid_rows": valid_rows}, sort_keys=True, ensure_ascii=True)
    fingerprint = hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def decision(reason, matches=None):
        return {"review_required": reason is not None, "reason": reason,
                "fingerprint": fingerprint, "matches": matches or []}

    if expected_fingerprint is not None and (
            not isinstance(expected_fingerprint, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_fingerprint)
            or not hmac.compare_digest(expected_fingerprint, fingerprint)):
        return decision("CHANGED_ANSWER")
    if not valid_question or not valid_rows:
        return decision("UNKNOWN_ANSWER")
    if is_review_sensitive_question(question):
        return decision("SENSITIVE_QUESTION")

    matches = []
    values = set()
    ids = set()
    for row in rows:
        if (any(not isinstance(row.get(key), str) or not row[key].strip()
                for key in ("id", "question", "text", "source"))
                or row.get("verified") is not True or row.get("user_approved") is not True
                or type(row.get("confidence")) not in (int, float)
                or not math.isfinite(row["confidence"])
                or not policy["minimum_saved_answer_confidence"] <= row["confidence"] <= 100):
            continue
        if (is_review_sensitive_question(row["question"])
                or is_restricted_personal_content(row["text"])):
            continue
        match = match_answer_question(question, row["question"], policy["minimum_question_match_confidence"])
        if match is None:
            continue
        if not confidence_allowed(saved_match_confidence(match), policy):
            continue
        if row.get("requires_review") is True or row.get("allowed_for_auto_use") is False:
            return decision("CHANGED_ANSWER")
        if row["id"] in ids:
            return decision("CONFLICTING_ANSWERS")
        ids.add(row["id"])
        values.add(" ".join(row["text"].split()))
        matches.append({"answer_id": row["id"], **match})
    if len(values) > 1:
        return decision("CONFLICTING_ANSWERS")
    if not matches:
        return decision("UNKNOWN_ANSWER")
    matches.sort(key=lambda item: (-item["score"], item["answer_id"]))
    return decision(None, matches)
