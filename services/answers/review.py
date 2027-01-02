"""Value-free reuse decisions shared by answer suggestions and preflight.

A match is advisory evidence only. No saved or generated answer is ever
automatically reusable: review stays required until the user has reviewed that
exact answer for this question on the specific application.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re

from services.documents.answers import (
    DEFAULT_ANSWER_CONFIDENCE_POLICY,
    match_answer_question,
    validate_answer_confidence_policy,
)
from services.answers.legal_question_patterns import SENSITIVE_TERMS as _SENSITIVE_TERMS
from services.documents.answer_confidence import (
    confidence_allowed,
    saved_match_confidence,
)
from services.documents.sensitive_answer_policy import classify_sensitive_category


_MEDICAL = re.compile(
    r"\b(?:medical(?!\s+software\b)\w*|health(?:care)?\s+(?:condition|status|history)|"
    r"(?:your|my)\s+(?:own\s+)?blood\s+pressure|"
    r"diagnos\w*|illness\w*|disease\w*|medication\w*|treatment\w*)\b", re.IGNORECASE,
)
_MEDICAL_SOFTWARE = re.compile(r"\bmedical\s+software\b", re.IGNORECASE)
_MEDICAL_SOFTWARE_USE = re.compile(
    r"(?:(?:which|what) medical software (have you used|did you use|do you use)|"
    r"(have you used|did you use|do you use) medical software)(?: (.+))?",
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
_KNOWN_HEALTH_TERM = r"(?:asthma|diabetes|migraines?|seizures?|symptoms?)"
_PERSONAL_HEALTH_CONTEXT = re.compile(
    r"\b(?:(?:your|my)\s+(?:own\s+)?|"
    r"(?:do you (?:currently\s+)?(?:have|live with)|"
    r"have you (?:ever\s+)?(?:had|experienced|been treated for))\s+)"
    rf"{_KNOWN_HEALTH_TERM}\b"
    r"(?!\s+(?:patients?|clients?|registr(?:y|ies)|research|(?:management\s+)?software)\b)",
    re.IGNORECASE,
)
_LEGAL_OR_PRIVATE = re.compile(
    r"\b(?:social security(?: number)?|ssn|national id|arrest\w*|"
    r"expected salary|expected compensation|salary requirements?|"
    r"restrictive covenants?|legal certifications?|"
    r"(?:at least |over |under )?\d{1,3}\s*(?:"
    # Require the plus before its whitespace so the two runs cannot overlap.
    r"(?:\+\s*)?years?\s*(?:of age|old|or older)|"
    r"\+\s*years?\b(?!\s+(?:experience|working|work|"
    r"of\s+(?:[\w.+#/-]+\s+)*(?:experience|working|work))\b))|"
    r"permi(?:tted|ssion) to work|allow\w* to work)\b", re.IGNORECASE,
)
# Bounded lexical concepts, kept identical to apps/web/src/answer-matching.ts:
# any applicant age/birth question, and any attestation that information is
# true, accurate, correct or complete.
_AGE_OR_BIRTH = re.compile(
    r"(?:"
    r"\bhow\s+old\s+(?:are|were)\s+you\b"
    r"|\bhow\s+old\s+is\s+(?:the\s+)?(?:applicant|candidate)\b"
    r"|\bbirth\w*\b"
    r"|\bdob\b"
    r"|\bages?\b|\baged\b"
    r"|\b(?:were|was)\s+you\s+born\b"
    r"|\byou\s+(?:were|was)\s+born\b"
    r"|\b(?:are|were)\s+you\s+(?:(?:legally\s+)?(?:an?\s+)?(?:adult|minor)|old\s+enough)\b"
    r"|(?:\b(?:are|were)\s+you\s+(?:(?:at\s+least|over|under|older\s+than|younger\s+than|above|below)\s+)?"
    r"(?:[0-9]{1,3}|eighteen|nineteen|twenty(?:[-\s]?one)?)\b"
    r"(?:\s*(?:\+|plus|or\s+(?:older|younger|more|over)|and\s+over|years?\b))?"
    r"|\b(?:at\s+least|over|under|older\s+than|younger\s+than|above|below|minimum\s+age(?:\s+of)?)\s+"
    r"(?:[0-9]{1,3}|eighteen|nineteen|twenty(?:[-\s]?one)?)\b"
    r"|\b(?:1[0-9]|[2-9][0-9])\s*(?:\+|plus)(?=\s*(?:years?\b|or\s+(?:older|more)\b|[?.!]|$))"
    r")(?!\s*(?:years?\s+)?(?:of\s+)?(?:[\w.+#/-]+\s+)*(?:experience|working|work)\b))",
    re.IGNORECASE,
)
_TRUTH_OR_ACCURACY = (
    r"(?:true|truthful|untrue|accurate|inaccurate|correct|incorrect|"
    r"complete|incomplete|factual|accuracy|correctness|truthfulness)"
)
_INFORMATION = (
    r"(?:information|answers?|responses?|application|details|statements?|particulars)"
)
_ATTESTATION = re.compile(
    rf"(?:"
    rf"\b(?:declar\w*|swear\w*|swore|sworn|affirm\w*|attest\w*|certif\w*|"
    rf"acknowledg\w*|confirm\w*|agree\w*|warrant\w*|represent\w*|assur\w*|assert\w*|vouch\w*)\b"
    rf"[\s\S]*\b{_TRUTH_OR_ACCURACY}\b"
    rf"|\b(?:is|are|was|were)\s+(?:all\s+)?(?:the\s+|your\s+|my\s+|our\s+)?{_INFORMATION}\b"
    rf"[\s\S]*\b{_TRUTH_OR_ACCURACY}\b"
    rf"|\b{_INFORMATION}\b[\s\S]*\b(?:is|are|was|were)\b[\s\S]*\b{_TRUTH_OR_ACCURACY}\b"
    rf"|\b(?:attest\w*|certif(?:y|ies)|under\s+penalty|sworn|affidavit|legal\s+certif\w*)\b"
    rf"|\b(?:true\s+and\s+(?:complete|correct)|accurate\s+and\s+complete)\b"
    rf")",
    re.IGNORECASE,
)
_FIRST_PERSON = re.compile(
    r"\b(?:i|i['’]m|i['’]ve|i['’]d|me|my|mine|myself)\b", re.IGNORECASE)
_HEALTH_TOPIC = re.compile(
    r"\b(?:hiv|aids|ptsd|post[-\s]?traumatic\s+stress(?:\s+disorder)?|asthma|epilepsy|"
    r"seizures?|diabetes|cancer\w*|depression|anxiety|adhd|"
    r"mental\s+(?:health|illness|condition|disorder)|pregnan\w*|hospitaliz\w*|"
    r"medical\s+(?:condition|history|diagnosis|treatment|issue)|diagnos\w*|"
    r"illness\w*|disease\w*|medication\w*|treatment\w*|blood\s+pressure|"
    r"migraines?|disabilit\w*|chronic\s+(?:pain|illness|condition)|fatigue|"
    r"recovery|symptoms?|tumou?r\w*|chemotherapy|being\s+treated|"
    r"treated\s+(?:for|with))\b", re.IGNORECASE)
_PROFESSIONAL_HEALTH_CONTEXT = re.compile(
    r"\b(?:medical\s+software|ehr|emr|electronic\s+health\s+records?|"
    r"health\s+records?|patients?|clinical|clinic|research|stud(?:y|ies)|trials?|"
    r"registry|registries|epidemiolog\w*|public\s+health|"
    r"mental\s+health\s+(?:software|ehr|emr|platforms?|tools?|systems?|records?|"
    r"data))\b", re.IGNORECASE)
_PAY_TOPIC = re.compile(
    r"\b(?:salary|pay|compensation|wage|income|earnings|day\s+rate|daily\s+rate|"
    r"hourly\s+rate|weekly\s+rate|monthly\s+rate|annual\s+rate|"
    r"minimum\s+acceptable\s+salary|total\s+compensation|"
    r"earn(?:s|ed|ing)?|paid|remuneration|stipend|usd|dollars?)\b",
    re.IGNORECASE)
_CREDENTIAL_TOPIC = re.compile(
    r"\b(?:attorney|lawyer|cpa|pe\s+license|professional\s+license|"
    r"licensed\s+(?:attorney|lawyer|cpa|nurse|physician|doctor|therapist|"
    r"engineer|electrician|plumber|architect|accountant|teacher|pharmacist|"
    r"social\s+worker|psychologist|dentist|veterinarian|realtor)|"
    r"licensed\s+to\s+practice|admitted\s+to\s+(?:the\s+)?(?:state\s+)?bar|"
    r"member\s+of\s+(?:the\s+)?(?:state\s+)?bar|bar\s+(?:admission|membership|exam)|"
    r"professional\s+certification|legal\s+certifications?|"
    r"certified\s+public\s+accountant|admitted\s+to\s+practice|"
    r"(?:i\s+am|i['’]m)\s+(?:an?\s+)?(?:certified|licensed)\b)\b",
    re.IGNORECASE)
_AGE_BIRTH_TOPIC = re.compile(
    r"\b(?:born|birthdate|birthday|birth\s+date|date\s+of\s+birth|birth\s+year|"
    r"year\s+of\s+birth|how\s+old\s+are\s+you|your\s+age|my\s+age|minimum\s+age|"
    r"age\s+requirement|(?:i\s+am|i['’]m|being|aged?)\s+\d{1,3}\s+years?\s+old|"
    r"(?:are|were)\s+you\s+\d{1,3}\s+years?\s+old|being\s+(?:1[3-9]|2[0-1])|"
    r"(?:i\s+am|i['’]m|aged?)\s+\d{1,3}\b(?!\s*(?:years?\s+of\s+experience|"
    r"years?\s+experienced|people|engineers|projects|servers|users|clients)))\b",
    re.IGNORECASE)
_CITIZENSHIP_TOPIC = re.compile(
    r"\b(?:citizenship|citizen|green\s+card|permanent\s+residen\w*|"
    r"work\s+authorization|authorized\s+to\s+work|eligible\s+to\s+work|"
    r"right\s+to\s+work|legally\s+authorized|visa|sponsorship|national\s+origin|"
    r"work\s+permit|residency\s+status|immigration\s+status|nationality|"
    r"naturalized)\b", re.IGNORECASE)
_FIRST_PERSON_CREDENTIAL_STATEMENT = re.compile(
    r"\b(?:i\s+(?:have|hold|held|possess|obtained|received|earned)|i['’]m)\b"
    r"[^.!?]{0,40}\b(?:licen[cs]e|licen[cs]ed|certification|certified|credential|"
    r"degree|diploma|bachelors?|masters?|ph\.?d)\b", re.IGNORECASE)
# Additional deny vocabulary for stored answer text. Sensitive wording in a
# saved answer must never be suggested as a reusable value.
_RESTRICTED_HEALTH_TEXT = re.compile(
    r"\b(?:hiv|aids|ptsd|post[-\s]?traumatic\s+stress(?:\s+disorder)?|asthma|"
    r"epilepsy|seizures?|diabetes|cancer\w*|depression|anxiety|adhd|"
    r"mental\s+(?:health|illness|condition|disorder)|pregnan\w*|hospitaliz\w*|"
    r"medical|health|healthcare|patient|clinical|diagnos\w*|illness\w*|"
    r"disease\w*|medication\w*|treatment\w*|blood\s+pressure|migraines?|"
    r"disabilit\w*|chronic\s+(?:pain|illness|condition)|fatigue|recovery|"
    r"symptoms?|tumou?r\w*|chemotherapy|being\s+treated|treated\s+(?:for|with))\b",
    re.IGNORECASE,
)
_RESTRICTED_PRIVATE_TEXT = re.compile(
    r"\b(?:salary|pay|payroll|compensation|wage|income|bonus|equity|earn\w*|"
    r"day\s+rate|hourly\s+rate|annual\s+rate|usd|dollars?|"
    r"age|aged|birth\w*|born|race|racial|ethnic\w*|gender|sex|sexual|"
    r"relig\w*|veteran\w*|marital|citizen\w*|visa|sponsor\w*|criminal|"
    r"convict\w*|felon\w*|arrest\w*|ssn|social\s+security|national\s+id|"
    r"attest\w*|certif\w*|swear\w*|affirm\w*|declar\w*|legal|attorney|"
    r"lawyer|cpa|licen[cs]\w*|identity)\b",
    re.IGNORECASE,
)

_BINDING_FIELDS = ("id", "question", "text", "source", "confidence", "verified",
                   "user_approved", "requires_review", "allowed_for_auto_use")



def _is_professional_medical_software_question(question):

    # Exempt complete questions about tool experience or professional use.
    # A work-related fragment cannot exempt a separate request about the applicant.
    normalized = " ".join(question.casefold().strip().removesuffix("?").split())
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


def is_restricted_personal_content(text):
    """True when free text contains a personal restricted statement or topic."""
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        return True
    if _CREDENTIAL_TOPIC.search(text):
        return True
    if _FIRST_PERSON_CREDENTIAL_STATEMENT.search(text):
        return True
    if _AGE_BIRTH_TOPIC.search(text):
        return True
    if _CITIZENSHIP_TOPIC.search(text):
        return True
    if _HEALTH_TOPIC.search(text):
        if _FIRST_PERSON.search(text) or not _PROFESSIONAL_HEALTH_CONTEXT.search(text):
            return True
    if _PAY_TOPIC.search(text) and _FIRST_PERSON.search(text):
        return True
    return False


def is_review_sensitive_question(question):
    """Recognize known private, demographic and legal wording without inference."""
    return isinstance(question, str) and bool(
        _SENSITIVE_TERMS.search(question) or _MEDICAL.search(question)
        or _PERSONAL_HEALTH_CONTEXT.search(question)
        or _LEGAL_OR_PRIVATE.search(question)
        or _AGE_OR_BIRTH.search(question)
        or _ATTESTATION.search(question)
        or is_restricted_personal_content(question)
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


def _reviewed_for_application(question, rows, matches, application_reviews):
    """True when a validated application review selects one matched answer.

    Rows come from ``active_application_answer_reviews``, which already bound
    them to the application, route and form. Profile-level approvals lack the
    application and answer digest, so they never qualify.
    """
    matched_ids = {match["answer_id"] for match in matches}
    by_id = {row["id"]: row for row in rows if row.get("id") in matched_ids}
    from services.applications.answer_review_gate import answer_digest

    for review in application_reviews or ():
        if (not isinstance(review, dict)
                or not review.get("application_id")
                or not review.get("answer_sha256")
                or not isinstance(review.get("question"), str)
                or " ".join(review["question"].split()) != " ".join(question.split())):
            continue
        row = by_id.get(review.get("answer_id"))
        if row is None or answer_digest(row) != review["answer_sha256"]:
            continue
        # Older test callers may supply a content-bearing projection. Current
        # durable records remain value-free and are checked by exact digest.
        if "text" not in review or row["text"].strip() == review.get("text"):
            return True
    return False


def assess_answer_review(question, profile_answers, policy=None, *, expected_fingerprint=None,
                         approvals=(), field_type=None, application_reviews=()):
    """Assess one question against a bounded immutable saved-answer snapshot.

    Every answer requires deliberate review for the specific application.
    ``review_required`` is False only when ``application_reviews`` holds the
    user's validated review of a matched answer for this question. ``matches``
    contains only value-free IDs and matching evidence for suggestions; it never
    authorizes automatic reuse. ``approvals`` and ``field_type`` are accepted for
    backwards compatibility but are never consulted. A conflicting, unknown,
    sensitive, or changed snapshot returns no matches.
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
                          "valid_rows": valid_rows},
                         sort_keys=True, ensure_ascii=True)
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
        # Health words in a question are judged in context by the classifier, so
        # professional questions about patients or clinical tools stay available.
        if (is_review_sensitive_question(row["question"])
                or _RESTRICTED_PRIVATE_TEXT.search(row["question"])):
            continue
        if (is_review_sensitive_question(row["text"])
                or is_restricted_personal_content(row["text"])
                or _RESTRICTED_HEALTH_TEXT.search(row["text"])
                or _RESTRICTED_PRIVATE_TEXT.search(row["text"])):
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
    # Never auto-use: only the user's review for this application clears the gate.
    if _reviewed_for_application(question, rows, matches, application_reviews):
        return decision(None, matches)
    return decision("REVIEW_REQUIRED", matches)
