"""Read-only questionnaire capability checks before any application browser starts."""
from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import now
from services.answers.review import assess_answer_review, is_review_sensitive_question
from services.answers.legal_question_patterns import matches_legal_question_wording
from services.documents.answers import (
    DEFAULT_ANSWER_CONFIDENCE_POLICY,
    validate_answer_confidence_policy,
)


_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_PROFILE_PATH = re.compile(r"^[A-Za-z0-9_-]{1,80}(?:\.[A-Za-z0-9_-]{1,80})?$")
_UNEXPECTED_SENSITIVE_QUESTION = re.compile(
    r"\b(?:race|ethnic\w*|gender|sex|sexual orientation|disabilit\w*|veteran\w*|relig\w*|"
    r"date of birth|birth date|social security(?: number)?|ssn|national id|national origin|"
    r"age|marital|citizenship|citizen|authoriz\w*|work authorization|"
    r"eligible to work|eligible for employment|work eligibility|right to work|"
    r"permi(?:tted|ssion) to work|allow\w* to work|"
    r"visa|sponsorship|criminal|convict\w*|felon\w*|misdemeanor|background (?:check|screen\w*)|"
    r"legally authorized|salary expectation\w*|salary range|"
    r"salary requirements?|expected (?:salary|compensation)|"
    r"desired compensation|compensation expectation\w*|compensation requirements?|"
    r"non[ -]?compete|conflict\w* of interest|"
    r"minimum age|attest\w*|legal\s+certif\w*|under\s+penalty|"
    r"sworn|affidavit)(?=\W|$)",
    re.IGNORECASE)
_PROFILE_PATHS = {
    "name", "email", "preferences.work_authorization", "preferences.sponsorship_needs",
    "preferences.salary_expectations", "preferences.criminal_history_attestation",
    "preferences.minimum_age_attestation", "preferences.conflict_of_interest_disclosure",
    "preferences.legal_certifications", "preferences.non_compete_obligations",
}
_LEGAL_PROFILE_PATHS = {
    "preferences.work_authorization", "preferences.sponsorship_needs",
    "preferences.salary_expectations", "preferences.criminal_history_attestation",
    "preferences.minimum_age_attestation", "preferences.conflict_of_interest_disclosure",
    "preferences.legal_certifications", "preferences.non_compete_obligations",
}
_SUPPORTED_WORK_AUTHORIZATION_QUESTION = re.compile(
    r"^\s*(?:(?:are you\s+|can you\s+)?(?:legally\s+)?authorized (?:to work|for employment)|"
    r"(?:are you\s+|can you\s+)?(?:legally\s+)?(?:eligible|permitted|allowed|able) (?:to work|for employment)|"
    r"(?:can you\s+)?(?:legally\s+|lawfully\s+)?work(?:ing)?(?:\s+(?:legally|lawfully))?|"
    r"(?:do you have\s+)?(?:the\s+)?(?:legal\s+)?(?:right|permission|authorization) to work|"
    r"(?:do you have\s+)?(?:valid\s+)?work authorization|"
    r"(?:what is your\s+)?(?:current\s+)?work authorization(?: status)?)(?:\s+in\s+(?:the\s+)?"
    r"(?:u\.?s\.?a?\.?|united states|canada|(?:this\s+)?country(?:\s+of\s+employment)?))?\s*[.?!]?$",
    re.IGNORECASE)
_SUPPORTED_SPONSORSHIP_QUESTION = re.compile(
    r"^\s*(?:do|will|would) you (?:(?:now|currently)(?: or in the future)?\s+)?"
    r"(?:(?:need|require) (?:employer |immigration |visa )?sponsorship"
    r"(?:\s+(?:for|to)\s+(?:(?:employment\s+)?visa(?: status)?|employment|work(?: authorization)?|an? employment visa))?"
    r"|(?:need|require) (?:employer\s+)?(?:immigration|visa|work[- ]permit)\s+(?:support|assistance|sponsorship|help)"
    r"|(?:need|require) (?:support|assistance|help)\s+(?:with|for)\s+(?:your\s+)?(?:immigration|visa|work[- ]permit))"
    r"(?:\s+in\s+(?:the\s+)?(?:u\.?s\.?a?\.?|united states|canada|country of employment))?"
    r"\s*[?.!]?$", re.IGNORECASE)
_SUPPORTED_SALARY_EXPECTATIONS_QUESTION = re.compile(
    r"^\s*(?:what (?:are|is) your (?:(?:desired|expected)\s+)?(?:salary|compensation)"
    r"(?:\s+(?:expectations?|requirements?|range))?"
    r"|what (?:salary|compensation) (?:are you expecting|do you expect|are you targeting|would you like)"
    r"|(?:please\s+)?(?:state|provide|share) your (?:(?:desired|expected)\s+)?(?:salary|compensation)"
    r"\s+(?:expectations?|requirements?))\s*[?.!]?$", re.IGNORECASE)
# MJ-REQ-107: exact single-class wording only; anything else stays UNKNOWN.
_SUPPORTED_CRIMINAL_HISTORY_QUESTION = re.compile(
    r"^\s*(?:"
    r"(?:have you (?:ever\s+)?been (?:convicted|found guilty) of|"
    r"have you (?:ever\s+)?(?:plead(?:ed)?|pled) guilty (?:to|of)|"
    r"were you (?:ever\s+)?convicted of)\s+(?:a|any)\s+(?:felony|crime|misdemeanor)"
    r"(?:\s+or\s+(?:a\s+|any\s+)?(?:felony|crime|misdemeanor))?"
    r"|do you have (?:any\s+)?(?:felony|misdemeanor|criminal) convictions?"
    r"|do you have a criminal record)\s*[?.!]?$",
    re.IGNORECASE)
_SUPPORTED_MINIMUM_AGE_QUESTION = re.compile(
    r"^\s*(?:are you\s+(?:(?:at least|over|older than|above|over the age of|above the age of)\s+)?"
    r"(?:16|18|21|sixteen|eighteen|twenty[-\s]?one)(?:\s*\(\d+\))?(?:\s*\+)?"
    r"(?:\s+years?)?(?:\s*(?:old|of age))?(?:\s*(?:or|and)\s+(?:older|over|above|more))?"
    r"|do you meet the minimum age(?: requirement)?(?:\s+of)?\s+(?:16|18|21|sixteen|eighteen|twenty[-\s]?one)"
    r"(?:\s+years?)?(?:\s*(?:old|of age))?)\s*[?.!]?$",
    re.IGNORECASE)
_SUPPORTED_CONFLICT_OF_INTEREST_QUESTION = re.compile(
    r"^\s*(?:do you have|are you aware of)\s+(?:(?:a|an|any)\s+)?"
    r"(?:(?:actual|potential|outside|personal|or|and)\s+)*conflicts? of interest"
    r"(?:\s+(?:with|that\s+could\s+affect)\s+(?:a|the|our|this)\s+(?:employer|company|position|role))?"
    r"\s*[?.!]?$", re.IGNORECASE)
_SUPPORTED_LEGAL_CERTIFICATION_QUESTION = re.compile(
    r"^\s*(?:"
    r"(?:(?:do you|are you)\s+(?:certify|certifying|attest|attesting|confirm|confirming|"
    r"acknowledge|acknowledging)|i\s+(?:certify|attest|confirm|acknowledge))"
    r"\s+(?:that\s+)?"
    r"(?:(?:all\s+)?(?:the\s+)?(?:information|answers?|responses?|statements?|details?)"
    r"(?:\s+(?:provided|you\s+(?:have\s+)?provided|in\s+this\s+application|on\s+this\s+application))?)"
    r"\s+(?:is|are)\s+(?:true|accurate|correct|truthful|complete)"
    r"(?:\s+and\s+(?:complete|correct|accurate|truthful|true))?"
    r"|(?:under\s+penalty\s+of\s+perjury[,\s]+)?(?:is|are)\s+(?:the\s+)?"
    r"(?:information|answers?|responses?|statements?|details?)"
    r"(?:\s+(?:provided|in\s+this\s+application|on\s+this\s+application))?"
    r"\s+(?:true|accurate|correct|truthful|complete)"
    r"(?:\s+and\s+(?:complete|correct|accurate|truthful|true))?"
    r")\s*[?.!]?$", re.IGNORECASE)
_SUPPORTED_NON_COMPETE_QUESTION = re.compile(
    r"^\s*(?:are you\s+(?:(?:currently\s+)?(?:subject to|bound by|under|party to)|currently\s+subject to)"
    r"\s+(?:a|an|any)\s+non[ -]?(?:compete|competition)\s+(?:agreement|obligation|clause|covenant)s?"
    r"|do you have\s+(?:a|an|any)\s+non[ -]?(?:compete|competition)\s+(?:agreement|obligation|clause|covenant)s?)"
    r"\s*[?.!]?$",
    re.IGNORECASE)
_LEGAL_QUESTION_CLASSES = {
    "preferences.work_authorization": _SUPPORTED_WORK_AUTHORIZATION_QUESTION,
    "preferences.sponsorship_needs": _SUPPORTED_SPONSORSHIP_QUESTION,
    "preferences.salary_expectations": _SUPPORTED_SALARY_EXPECTATIONS_QUESTION,
    "preferences.criminal_history_attestation": _SUPPORTED_CRIMINAL_HISTORY_QUESTION,
    "preferences.minimum_age_attestation": _SUPPORTED_MINIMUM_AGE_QUESTION,
    "preferences.conflict_of_interest_disclosure": _SUPPORTED_CONFLICT_OF_INTEREST_QUESTION,
    "preferences.legal_certifications": _SUPPORTED_LEGAL_CERTIFICATION_QUESTION,
    "preferences.non_compete_obligations": _SUPPORTED_NON_COMPETE_QUESTION,
}
_AMBIGUOUS_WORK_AUTHORIZATION = re.compile(
    r"\b(?:unknown|unspecified|not specified|not sure|unsure|uncertain|maybe|"
    r"i think|i believe|i expect|i hope|i guess|i assume|think|believe|expect|hope|guess|assume|"
    r"probably|likely|possibly|potentially|might|may|could|should|"
    r"prefer not to answer|decline to answer|do not know|don't know)\b", re.IGNORECASE)
_FACT_KEYS = {"fact_ids", "answer_ids", "profile_paths", "document_kinds", "application_context"}
_DOCUMENT_KINDS = {"resume", "cover-letter"}
_APPLICATION_CONTEXT = {"application_id"}
MAX_QUESTIONS = 200
MAX_QUESTION_LABEL = 300
_DYNAMIC_TYPES = {"text", "email", "number", "date", "file", "select", "boolean", "choice"}
_DYNAMIC_QUESTION_KEYS = {
    "fact_ids", "answer_ids", "profile_paths", "document_kinds", "application_context",
}
_DYNAMIC_META_KEYS = {
    "metadata_provider", "metadata_tenant", "metadata_requisition", "metadata_revision",
}


def questionnaire_fingerprint(questionnaire: dict) -> str:
    canonical = json.dumps(questionnaire, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _base_result(profile, route, questionnaire, document_kinds):
    return {
        "result": "UNKNOWN",
        "reason": None,
        "profile_version": profile.get("version"),
        "route_id": route.get("id"),
        "provider": route.get("provider"),
        "tenant": route.get("tenant"),
        "requisition": route.get("requisition"),
        "observed_at": now(),
        "metadata_fingerprint": None,
        "document_kinds": sorted(document_kinds),
        "mappings": [],
        "missing": [],
    }


def _unknown(profile, route, questionnaire, document_kinds, reason):
    result = _base_result(profile, route, questionnaire, document_kinds)
    result["reason"] = reason
    if isinstance(questionnaire, dict):
        try:
            result["metadata_fingerprint"] = questionnaire_fingerprint(questionnaire)
        except (TypeError, ValueError):
            pass
    return result


def _valid_mapping(question):
    mapping = question.get("requirements")
    if not isinstance(mapping, dict) or any(key not in _FACT_KEYS for key in mapping):
        return None
    clean = {}
    allowed = {
        "fact_ids": None,
        "answer_ids": None,
        "profile_paths": _PROFILE_PATHS,
        "document_kinds": _DOCUMENT_KINDS,
        "application_context": _APPLICATION_CONTEXT,
    }
    for key, choices in allowed.items():
        values = mapping.get(key, [])
        if not isinstance(values, list) or len(values) > 50:
            return None
        pattern = _PROFILE_PATH if key == "profile_paths" else _IDENTIFIER
        if any(not isinstance(value, str) or not pattern.fullmatch(value)
               for value in values):
            return None
        if choices is not None and any(value not in choices for value in values):
            return None
        if len(set(values)) != len(values):
            return None
        clean[key] = list(values)
    return clean


def _approved(rows, minimum_confidence=80):
    return {
        row.get("fact_id", row.get("id"))
        for row in rows
        if isinstance(row, dict)
        and row.get("verified") is True
        and row.get("user_approved") is True
        and type(row.get("confidence")) in (int, float)
        and row["confidence"] >= minimum_confidence
        and isinstance(row.get("source"), str) and row["source"].strip()
        and isinstance(row.get("text"), str) and row["text"].strip()
    }


def build_preflight_result(profile: dict, route: dict, questionnaire: dict | None,
                           document_kinds: set[str], application_id: str | None = None,
                           expected_answer_review_fingerprints: dict | None = None,
                           answer_confidence_policy: dict | None = None,
                           review_profile_answers=None) -> dict:
    """Evaluate supported structured questions against one immutable profile snapshot."""
    if route.get("provider") != "mock-ats" or route.get("tenant") != "example":
        return _unknown(profile, route, questionnaire, document_kinds, "UNSUPPORTED_ATS")
    if not isinstance(questionnaire, dict):
        return _unknown(profile, route, questionnaire, document_kinds, "QUESTION_METADATA_UNAVAILABLE")
    if (questionnaire.get("provider") != route.get("provider")
            or questionnaire.get("tenant") != route.get("tenant")
            or questionnaire.get("requisition") != route.get("requisition")
            or type(questionnaire.get("revision")) is not int
            or questionnaire["revision"] < 1
            or not isinstance(questionnaire.get("questions"), list)
            or len(questionnaire["questions"]) > MAX_QUESTIONS):
        return _unknown(profile, route, questionnaire, document_kinds, "INVALID_QUESTION_METADATA")

    result = _base_result(profile, route, questionnaire, document_kinds)
    try:
        result["metadata_fingerprint"] = questionnaire_fingerprint(questionnaire)
    except (TypeError, ValueError):
        return _unknown(profile, route, questionnaire, document_kinds, "INVALID_QUESTION_METADATA")

    try:
        effective_answer_policy = validate_answer_confidence_policy(
            dict(DEFAULT_ANSWER_CONFIDENCE_POLICY)
            if answer_confidence_policy is None else answer_confidence_policy,
        )
    except ValueError:
        return _unknown(profile, route, questionnaire, document_kinds,
                        "INVALID_ANSWER_REVIEW_POLICY")
    fact_ids = _approved(profile.get("facts", []))
    answer_ids = _approved(
        profile.get("answers", []),
        effective_answer_policy["minimum_saved_answer_confidence"],
    )
    normalized_answers_by_id = {
        row.get("fact_id", row.get("id")): row
        for row in profile.get("answers", [])
        if isinstance(row, dict)
        and isinstance(row.get("fact_id", row.get("id")), str)
    }
    # The caller can supply the untouched source snapshot when its availability
    # projection intentionally drops question text.
    review_source_supplied = review_profile_answers is not None
    review_answers = (profile.get("answers", []) if review_profile_answers is None
                      else review_profile_answers)
    review_input_invalid = (review_source_supplied and (
        not isinstance(review_answers, (list, tuple))
        or len(review_answers) > 1000
        or any(not isinstance(answer, dict) for answer in review_answers)
    ))
    review_answers_by_id = {
        row.get("fact_id", row.get("id")): row
        for row in review_answers if isinstance(row, dict)
        and isinstance(row.get("fact_id", row.get("id")), str)
    } if isinstance(review_answers, (list, tuple)) else {}
    missing = []
    seen = set()
    for question in questionnaire["questions"]:
        if (not isinstance(question, dict)
                or not isinstance(question.get("id"), str)
                or not _IDENTIFIER.fullmatch(question["id"])
                or not isinstance(question.get("label"), str)
                or not question["label"].strip()
                or len(question["label"]) > MAX_QUESTION_LABEL
                or type(question.get("required")) is not bool
                or question["id"] in seen):
            return _unknown(profile, route, questionnaire, document_kinds, "INVALID_QUESTION_METADATA")
        seen.add(question["id"])
        mapping = _valid_mapping(question)
        legal_path = _legal_profile_mapping(question, mapping)
        tag = question.get("tag")
        input_type = question.get("input_type")
        has_tag = "tag" in question and tag is not None
        has_input_type = "input_type" in question and input_type is not None
        if not has_tag and not has_input_type:
            compatible_control_shape = True
        elif tag == "input" and input_type == "text":
            compatible_control_shape = True
        elif tag == "textarea" and input_type in (None, "textarea"):
            compatible_control_shape = True
        else:
            compatible_control_shape = False
        control_shape_incompatible = (
            not compatible_control_shape
            or ("type" in question and question["type"] != "text")
            or ("options" in question and bool(question["options"]))
        )
        if legal_path is not None and control_shape_incompatible:
            return _unknown(profile, route, questionnaire, document_kinds,
                            "UNMAPPED_REQUIRED_QUESTION")
        mapped_question_answer_ids = set() if mapping is None else {
            answer_id for answer_id in mapping["answer_ids"]
            if answer_id in review_answers_by_id
            and isinstance(review_answers_by_id[answer_id].get("question"), str)
            and review_answers_by_id[answer_id]["question"].strip()
        }
        mapped_profile_ids = (set() if mapping is None else
                              set(mapping["answer_ids"]) & set(normalized_answers_by_id))
        incomplete_mapped_review = bool(
            review_source_supplied and mapped_profile_ids
            and (review_input_invalid
                 or mapped_profile_ids - set(review_answers_by_id))
        )
        sensitive_question = (
            question["required"]
            and legal_path is None
            and is_review_sensitive_question(question["label"])
        )
        expected_review_requested = (
            expected_answer_review_fingerprints is not None
            and mapping is not None and bool(mapping["answer_ids"])
        )
        if (mapped_question_answer_ids or sensitive_question or incomplete_mapped_review
                or expected_review_requested):
            if expected_answer_review_fingerprints is None:
                expected = None
            elif (isinstance(expected_answer_review_fingerprints, dict)
                  and question["id"] in expected_answer_review_fingerprints):
                expected = expected_answer_review_fingerprints[question["id"]]
                if expected is None:
                    expected = ""
            else:
                # A supplied but incomplete/malformed expectation cannot silently
                # disable the stale-answer check.
                expected = ""
            assessment = assess_answer_review(
                question["label"], review_answers, effective_answer_policy,
                expected_fingerprint=expected,
            )
            matched_ids = {match["answer_id"] for match in assessment["matches"]}
            missing_mapped_match = bool(mapped_question_answer_ids - matched_ids)
            review_required = (assessment["review_required"] or missing_mapped_match
                               or incomplete_mapped_review)
            if incomplete_mapped_review:
                review_reason = "UNKNOWN_ANSWER"
            elif assessment["reason"] is not None:
                review_reason = assessment["reason"]
            elif missing_mapped_match:
                review_reason = "UNKNOWN_ANSWER"
            else:
                review_reason = None
            gate = {
                "question_id": question["id"],
                "fingerprint": assessment["fingerprint"],
                "reason": review_reason,
                "review_required": review_required,
            }
            result.setdefault("answer_review", []).append(gate)
            if review_required and question["required"]:
                reason = ("UNEXPECTED_SENSITIVE_REQUIRED_QUESTION"
                          if review_reason == "SENSITIVE_QUESTION"
                          and _is_unexpected_sensitive_question(question)
                          else "ANSWER_REVIEW_" + review_reason)
                blocked = _unknown(
                    profile, route, questionnaire, document_kinds, reason,
                )
                blocked["answer_review"] = result["answer_review"]
                blocked["missing"] = [{
                    "question_id": question["id"], "question": question["label"],
                }]
                return blocked
        if (question["required"] and _is_unexpected_sensitive_question(question)
                and legal_path is None):
            sensitive = _unknown(profile, route, questionnaire, document_kinds,
                                 "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION")
            sensitive["missing"] = [{
                "question_id": question["id"], "question": question["label"],
            }]
            if result.get("answer_review"):
                sensitive["answer_review"] = result["answer_review"]
            return sensitive
        if (mapping is not None and legal_path is None
                and (_legal_question_classes(question)
                     or any(path in _LEGAL_PROFILE_PATHS
                            for path in mapping["profile_paths"]))):
            return _unknown(profile, route, questionnaire, document_kinds,
                            "UNMAPPED_REQUIRED_QUESTION")
        if mapping is None:
            if question["required"]:
                return _unknown(profile, route, questionnaire, document_kinds,
                                "UNMAPPED_REQUIRED_QUESTION")
            continue
        mapped_count = sum(map(len, mapping.values()))
        if question["required"] and not mapped_count:
            return _unknown(profile, route, questionnaire, document_kinds,
                            "UNMAPPED_REQUIRED_QUESTION")
        row = {"question_id": question["id"], "question": question["label"],
               **mapping}
        result["mappings"].append(row)
        if not question["required"]:
            continue
        if legal_path is not None and not _legal_profile_value(profile, legal_path):
            unavailable = _unknown(profile, route, questionnaire, document_kinds,
                                   "LEGAL_PROFILE_VALUE_UNAVAILABLE")
            unavailable["missing"] = [{
                "question_id": question["id"], "question": question["label"],
            }]
            return unavailable
        absent = {
            "fact_ids": [value for value in mapping["fact_ids"] if value not in fact_ids],
            "answer_ids": [value for value in mapping["answer_ids"] if value not in answer_ids],
            "profile_paths": [value for value in mapping["profile_paths"]
                              if (value != legal_path and not _profile_value(profile, value))],
            "document_kinds": [value for value in mapping["document_kinds"]
                               if value not in document_kinds],
            "application_context": [value for value in mapping["application_context"]
                                    if value == "application_id" and not application_id],
        }
        if any(absent.values()):
            missing.append({"question_id": question["id"], "question": question["label"],
                            **absent})
    result["missing"] = missing
    result["result"] = "FAIL" if missing else "PASS"
    return result


def _profile_value(profile, path):
    value = profile.get(path)
    return isinstance(value, str) and bool(value.strip())


def _legal_question_classes(question):
    label = question["label"]
    return [key for key, pattern in _LEGAL_QUESTION_CLASSES.items()
            if pattern.fullmatch(label) is not None]


def _legal_profile_mapping(question, mapping):
    """Return the one supported legal profile field only for its exact question class."""
    if mapping is None or any(mapping[key] for key in (
            "fact_ids", "answer_ids", "document_kinds", "application_context")):
        return None
    paths = mapping["profile_paths"]
    if len(paths) != 1:
        return None
    path = paths[0]
    matched = _legal_question_classes(question)
    # A compound question requires two answers. This preflight intentionally
    # supports only one legal answer class per structured question.
    if len(matched) == 1 and matched[0] == path:
        return path
    return None


def _legal_profile_value(profile, path):
    preferences = profile.get("preferences")
    if not isinstance(preferences, dict):
        return False
    value = preferences.get(path.split(".", 1)[1])
    if path == "preferences.sponsorship_needs":
        return isinstance(value, str) and value in {"REQUIRED", "NOT_REQUIRED"}
    if not isinstance(value, str):
        return False
    normalized = " ".join(value.split()).casefold()
    return (bool(normalized) and normalized not in {"n/a", "na"}
            and _AMBIGUOUS_WORK_AUTHORIZATION.search(normalized) is None)


def _is_unexpected_sensitive_question(question):
    """Recognize high-risk/legal question wording without evaluating any answers."""
    label = question["label"]
    return (_UNEXPECTED_SENSITIVE_QUESTION.search(label) is not None
            or matches_legal_question_wording(label))


def _bounded_string_list(value, *, maximum, pattern=None, label=False):
    if not isinstance(value, list) or len(value) > maximum:
        return None
    output = []
    for item in value:
        if not isinstance(item, str):
            return None
        clean = " ".join(item.split()) if label else item
        if not clean or (label and len(clean) > MAX_QUESTION_LABEL):
            return None
        if pattern is not None and not pattern.fullmatch(clean):
            return None
        if clean in output:
            return None
        output.append(clean)
    return output


def build_dynamic_form_snapshot(result: dict) -> dict | None:
    """Return bounded, value-free form metadata suitable for durable readback.

    The upstream fingerprint remains the browser freshness token. A second hash
    binds the exact safe projection retained by this service.
    """
    fingerprint = result.get("metadata_fingerprint")
    rows = result.get("mappings")
    if (not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            or not isinstance(rows, list) or not rows or len(rows) > MAX_QUESTIONS):
        return None

    scope = None
    fields = []
    sections: dict[str, list[str]] = {}
    groups: dict[str, dict] = {}
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        field_id = row.get("field_id")
        question_id = row.get("question_id")
        label = row.get("question")
        field_type = row.get("type")
        if (not isinstance(field_id, str) or not _IDENTIFIER.fullmatch(field_id)
                or field_id in seen
                or not isinstance(question_id, str) or not _IDENTIFIER.fullmatch(question_id)
                or not isinstance(label, str) or not label.strip()
                or len(label) > MAX_QUESTION_LABEL
                or not isinstance(field_type, str) or field_type not in _DYNAMIC_TYPES
                or type(row.get("type_explicit")) is not bool
                or type(row.get("required")) is not bool
                or type(row.get("visible")) is not bool
                or type(row.get("optional")) is not bool
                or type(row.get("conditional")) is not bool
                or type(row.get("repeatable")) is not bool
                or type(row.get("supported", False)) is not bool
                or type(row.get("manual_review_required", True)) is not bool
                or type(row.get("ambiguous", True)) is not bool
                or row.get("sensitivity", "UNKNOWN") not in {"STANDARD", "SENSITIVE", "CREDENTIAL", "UNKNOWN"}):
            return None
        seen.add(field_id)

        provider, tenant, requisition, revision = (
            row.get("metadata_provider"), row.get("metadata_tenant"),
            row.get("metadata_requisition"), row.get("metadata_revision"),
        )
        row_scope = (provider, tenant, requisition, revision)
        if (not isinstance(provider, str) or not _IDENTIFIER.fullmatch(provider)
                or not isinstance(tenant, str) or not _IDENTIFIER.fullmatch(tenant)
                or not isinstance(requisition, str) or not _IDENTIFIER.fullmatch(requisition)
                or type(revision) is not int or revision < 1
                or (scope is not None and row_scope != scope)):
            return None
        scope = row_scope

        options = _bounded_string_list(row.get("options"), maximum=100, label=True)
        section_ids = _bounded_string_list(row.get("optional_sections"), maximum=50,
                                           pattern=_IDENTIFIER)
        if options is None or section_ids is None:
            return None
        depends_on = row.get("depends_on")
        if depends_on is not None and (
                not isinstance(depends_on, str) or not _IDENTIFIER.fullmatch(depends_on)):
            return None

        field = {
            "field_id": field_id,
            "question_id": question_id,
            "label": " ".join(label.split()),
            "type": field_type,
            "type_explicit": row["type_explicit"],
            "required": row["required"],
            "visible": row["visible"],
            "optional": row["optional"],
            "conditional": row["conditional"],
            "depends_on": depends_on,
            "options": options,
            "repeatable": row["repeatable"],
            "optional_sections": section_ids,
            "supported": row.get("supported") is True,
            "manual_review_required": row.get("manual_review_required", True) is True,
            "ambiguous": row.get("ambiguous", True) is True,
            "sensitivity": row.get("sensitivity", "UNKNOWN"),
        }
        if field["type_explicit"] is not True:
            field["supported"] = False
            field["manual_review_required"] = True
        if field["sensitivity"] != "STANDARD" or field["ambiguous"]:
            field["supported"] = False
            field["manual_review_required"] = True
            field["options"] = []
            field["label"] = "Sensitive or ambiguous question requires manual review"

        condition = row.get("condition")
        if condition is not None:
            if (not isinstance(condition, dict) or set(condition) != {"question_id", "equals"}
                    or not isinstance(condition.get("question_id"), str)
                    or not _IDENTIFIER.fullmatch(condition["question_id"])
                    or not isinstance(condition.get("equals"), str)
                    or len(condition["equals"]) > MAX_QUESTION_LABEL):
                return None
            field["condition"] = {"question_id": condition["question_id"],
                                  "equals": " ".join(condition["equals"].split())}
        options_by = row.get("options_by")
        if options_by is not None:
            if (not isinstance(options_by, dict) or set(options_by) != {"question_id", "choices"}
                    or not isinstance(options_by.get("question_id"), str)
                    or not _IDENTIFIER.fullmatch(options_by["question_id"])
                    or not isinstance(options_by.get("choices"), dict)
                    or not 1 <= len(options_by["choices"]) <= 100):
                return None
            choices = {}
            for parent_value, child_options in options_by["choices"].items():
                if not isinstance(parent_value, str) or len(parent_value) > MAX_QUESTION_LABEL:
                    return None
                normalized = _bounded_string_list(child_options, maximum=100, label=True)
                if not normalized:
                    return None
                choices[" ".join(parent_value.split())] = normalized
            field["options_by"] = {"question_id": options_by["question_id"],
                                    "choices": choices}
        for section_id in section_ids:
            sections.setdefault(section_id, []).append(field_id)

        if field["repeatable"]:
            group_id = row.get("repeatable_group")
            minimum = row.get("repeatable_min_rows")
            maximum = row.get("repeatable_max_rows")
            group_required = row.get("repeatable_group_required")
            group_visible = row.get("repeatable_group_visible")
            if (not isinstance(group_id, str) or not _IDENTIFIER.fullmatch(group_id)
                    or type(minimum) is not int or type(maximum) is not int
                    or minimum < 0 or maximum < minimum or maximum > 20
                    or type(group_required) is not bool or type(group_visible) is not bool):
                return None
            group = groups.get(group_id)
            details = {"minimum_rows": minimum, "maximum_rows": maximum,
                       "required": group_required, "visible": group_visible}
            if group is not None and any(group[key] != value for key, value in details.items()):
                return None
            if group is None:
                groups[group_id] = {"group_id": group_id, "field_ids": [], **details}
            groups[group_id]["field_ids"].append(field_id)
            field.update({
                "repeatable_group": group_id,
                "repeatable_min_rows": minimum,
                "repeatable_max_rows": maximum,
            })
        elif any(key in row for key in (
                "repeatable_group", "repeatable_min_rows", "repeatable_max_rows",
                "repeatable_group_required", "repeatable_group_visible")):
            return None
        fields.append(field)

    parents_by_id = {field["field_id"]: field["depends_on"] for field in fields}
    for field in fields:
        parent = field["depends_on"]
        if parent is not None:
            parents = [candidate for candidate in fields if candidate["field_id"] == parent]
            if (parent == field["field_id"] or not parents
                    or parents[0]["type"] not in {"select", "choice"}
                    or field["type"] not in {"select", "choice"}):
                return None
    for field_id in parents_by_id:
        seen_dependencies = set()
        current = field_id
        while current is not None:
            if current in seen_dependencies:
                return None
            seen_dependencies.add(current)
            current = parents_by_id.get(current)

    dependent_choices = [
        {"field_id": field["field_id"], "depends_on": field["depends_on"],
         "options": field["options"]}
        for field in fields if field["depends_on"] is not None
    ]
    snapshot = {
        "schema_version": 1,
        "fingerprint": fingerprint,
        "scope": {"provider": scope[0], "tenant": scope[1],
                  "requisition": scope[2], "revision": scope[3]},
        "fields": fields,
        "optional_sections": [
            {"section_id": section_id, "field_ids": sorted(field_ids)}
            for section_id, field_ids in sorted(sections.items())
        ],
        "repeatable_groups": [groups[key] for key in sorted(groups)],
        "dependent_choices": dependent_choices,
    }
    canonical = json.dumps(snapshot, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), allow_nan=False)
    snapshot["snapshot_fingerprint"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return snapshot


def _safe_preflight_rows(rows):
    if not isinstance(rows, list) or len(rows) > MAX_QUESTIONS:
        return []
    safe = []
    for row in rows:
        if (not isinstance(row, dict)
                or not isinstance(row.get("question_id"), str)
                or not _IDENTIFIER.fullmatch(row["question_id"])
                or not isinstance(row.get("question"), str)
                or not row["question"].strip()
                or len(row["question"]) > MAX_QUESTION_LABEL):
            continue
        item = {key: row[key] for key in ("question_id", "question")}
        valid = True
        for key in _DYNAMIC_QUESTION_KEYS:
            values = row.get(key, [])
            choices = (_PROFILE_PATHS if key == "profile_paths" else
                       _DOCUMENT_KINDS if key == "document_kinds" else
                       _APPLICATION_CONTEXT if key == "application_context" else None)
            pattern = _PROFILE_PATH if key == "profile_paths" else _IDENTIFIER
            if (not isinstance(values, list) or len(values) > 50
                    or any(not isinstance(value, str) or not pattern.fullmatch(value)
                           or (choices is not None and value not in choices) for value in values)
                    or len(set(values)) != len(values)):
                valid = False
                break
            item[key] = list(values)
        if valid:
            for key in _DYNAMIC_META_KEYS:
                if key not in row:
                    continue
                value = row[key]
                if key == "metadata_revision":
                    if type(value) is not int or value < 1:
                        valid = False
                        break
                elif not isinstance(value, str) or not value or len(value) > 80:
                    valid = False
                    break
                item[key] = value
        if valid:
            safe.append(item)
    return safe


def _safe_answer_review_metadata(rows):
    """Keep only value-free answer-review gate evidence in the audit record."""
    allowed_reasons = {
        None, "CHANGED_ANSWER", "UNKNOWN_ANSWER", "SENSITIVE_QUESTION",
        "CONFLICTING_ANSWERS",
    }
    if not isinstance(rows, list) or len(rows) > MAX_QUESTIONS:
        return []
    safe = []
    seen = set()
    for row in rows:
        if (not isinstance(row, dict)
                or set(row) != {"question_id", "fingerprint", "reason", "review_required"}
                or not isinstance(row.get("question_id"), str)
                or not _IDENTIFIER.fullmatch(row["question_id"])
                or row["question_id"] in seen
                or not isinstance(row.get("fingerprint"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["fingerprint"])
                or type(row.get("review_required")) is not bool
                or row.get("reason") not in allowed_reasons):
            continue
        seen.add(row["question_id"])
        safe.append({"question_id": row["question_id"],
                     "fingerprint": row["fingerprint"], "reason": row["reason"],
                     "review_required": row["review_required"]})
    return safe


def persist_preflight(store, application_id: str, result: dict) -> None:
    if result.get("result") not in ("PASS", "FAIL", "UNKNOWN"):
        raise ValueError("Unsupported question preflight result")
    mappings = _safe_preflight_rows(result.get("mappings", []))
    missing = _safe_preflight_rows(result.get("missing", []))
    payload = {
            "result": result["result"],
            "reason": result.get("reason"),
            "observed_at": result["observed_at"],
            "profile_version": result.get("profile_version"),
            "document_version": result.get("document_version"),
            "route_id": result.get("route_id"),
            "provider": result.get("provider"),
            "tenant": result.get("tenant"),
            "requisition": result.get("requisition"),
            "metadata_fingerprint": result.get("metadata_fingerprint"),
            "mappings": mappings,
            "missing": missing,
        }
    answer_review = _safe_answer_review_metadata(result.get("answer_review"))
    if answer_review:
        payload["answer_review"] = answer_review
    snapshot = build_dynamic_form_snapshot(result)
    if snapshot is not None:
        payload.update({
            "dynamic_fields": snapshot["fields"],
            "dynamic_fields_fingerprint": snapshot["fingerprint"],
            "dynamic_form_metadata": snapshot,
            "optional_sections": [
                {"id": section["section_id"], "field_ids": section["field_ids"]}
                for section in snapshot["optional_sections"]
            ],
        })
    with store.engine.begin() as connection:
        store._audit(connection, application_id, "APPLICATION_QUESTION_PREFLIGHT", payload)


def latest_preflight(store, application_id: str) -> dict | None:
    with store.engine.connect() as connection:
        row = connection.execute(select(m.audit).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).mappings().one_or_none()
    if row is None:
        return None
    payload = row["payload"]
    # This API is also the safe historical audit readback path, including legacy
    # synthetic records which intentionally have no application row. Preserve
    # the record and report currentness separately; consumers that authorize a
    # current action must require is_current is True.
    try:
        application = store.application(application_id)
    except NoResultFound:
        return {**payload, "event_id": row["id"], "is_current": None}

    try:
        profile = store.profile(application["profile_id"])
    except NoResultFound:
        profile = None
    is_current = bool(
        profile is not None
        and profile.get("version") == application["profile_version"]
        and payload.get("profile_version") == application["profile_version"]
        and payload.get("document_version") == application["document_version"]
        and payload.get("route_id") == application["route_id"]
    )
    return {**payload, "event_id": row["id"], "is_current": is_current}
