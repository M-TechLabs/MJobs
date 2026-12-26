"""Single Python sensitivity classifier shared by all answer reuse/export gates."""
from __future__ import annotations

import re

from services.answers.legal_question_patterns import (
    ALWAYS_HELD_QUESTION_PATTERNS,
    SAFE_ANSWER_QUESTIONS,
    SENSITIVE_TERMS,
    matches_legal_question_wording,
    legal_question_classes,
)
from services.documents.sensitive_answer_policy import classify_sensitive_category


def valid_question_text(question: object) -> bool:
    """Return True for bounded, non-blank question wording without control characters."""
    return (
        isinstance(question, str)
        and bool(question.strip())
        and len(question) <= 2000
        and all(character.isprintable() or character.isspace() for character in question)
    )


def safe_question_key(question: object) -> str:
    """Only complete contact labels can match. Never normalize internal text."""
    if not valid_question_text(question) or question.count("*") > 1:
        return ""
    label = question.strip(" ").removeprefix("*").removesuffix("*").strip(" ")
    label = label.rstrip(".?!,:;").rstrip(" ")
    key = label.lower() if label.isascii() else ""
    return key if key in SAFE_ANSWER_QUESTIONS else ""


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


def is_sensitive_question(question: object) -> bool:
    """Recognize private, demographic, legal and salary wording without inference."""
    return isinstance(question, str) and not safe_question_key(question) and bool(
        SENSITIVE_TERMS.search(question) or _MEDICAL.search(question)
        or _PERSONAL_HEALTH_CONTEXT.search(question)
        or matches_legal_question_wording(question)
        or classify_sensitive_category(question) is not None
        or (_MEDICAL_SOFTWARE.search(question)
            and not _is_professional_medical_software_question(question))
    )


def is_always_held_question(question: object) -> bool:
    """Return True for legal, eligibility, attestation and related hard holds."""
    return isinstance(question, str) and bool(
        legal_question_classes(question)
        or any(pattern.search(question) for pattern in ALWAYS_HELD_QUESTION_PATTERNS)
    )


def classify_question(question: object, reviewed_ordinary_questions=()) -> str:
    """Old review marks are inert, including marks with owner-screen proof."""
    if safe_question_key(question):
        return "ORDINARY"
    if valid_question_text(question) and (is_always_held_question(question) or is_sensitive_question(question)):
        return "SENSITIVE"
    return "UNKNOWN"
