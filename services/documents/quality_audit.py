"""Bounded literal-term audit of an already validated, saved resume preview.

This module does not validate files, resolve facts, or look up current targets.
Its source pointers describe recorded metadata; they are not an independent
cryptographic attestation of that metadata or a claim of candidate qualification.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata


MAX_TARGET_TERMS = 100
MAX_TERM_CHARS = 120
MAX_PREVIEW_CHARS = 200_000
MAX_VERSION = 2**53 - 1
METHOD = "CASEFOLD_LITERAL_TERMS_V1"
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_SHA256 = re.compile(r"[0-9a-fA-F]{64}\Z")
_VALID_CLAIM_STRATEGIES = frozenset({
    "DETERMINISTIC_EXACT_FACT_PRESERVATION",
    "USER_REVIEWED_FACTUAL_PARAPHRASE_WITH_EXACT_NUMERIC_PRESERVATION",
})
_VALID_CLAIM_DECISIONS = frozenset({
    "PRESERVED_EXACT",
    "USER_ATTESTED_FACTUAL_PARAPHRASE",
})


def _unavailable(reason: str, *, validated: bool) -> dict:
    return {
        "schema_version": 1,
        "method": METHOD,
        "status": "UNAVAILABLE",
        "reason": reason,
        "factual_validation": "VALIDATED_SAVED_SOURCES" if validated else "NOT_VALIDATED",
        "source": None,
        "present_terms": [],
        "missing_terms": [],
        "term_count": 0,
    }


def _identifier(value: object) -> bool:
    return type(value) is str and len(value) <= 128 and _IDENTIFIER.fullmatch(value) is not None


def _digest(value: object) -> bool:
    return type(value) is str and len(value) == 64 and _SHA256.fullmatch(value) is not None


def _version(value: object) -> bool:
    # JSON consumers must be able to bind this revision without rounding it.
    return type(value) is int and 1 <= value <= MAX_VERSION


def _safe_unicode(value: str) -> bool:
    # Whitespace is normalized, while invisible controls and lone surrogates
    # cannot become displayed target labels or split an apparent whole term.
    return all(character.isspace() or unicodedata.category(character) not in {"Cc", "Cf", "Cs"}
               for character in value)


def _normal_whitespace(value: str) -> str:
    return " ".join(value.split())


def _identifier_character(character: str) -> bool:
    return (character.isalnum() or character in "_+#"
            or unicodedata.category(character).startswith("M"))


def _joined_identifier(text: str, position: int, direction: int) -> bool:
    if not 0 <= position < len(text):
        return False
    character = text[position]
    if _identifier_character(character):
        return True
    # An internal dot continues identifiers such as ASP.NET or Python.py;
    # sentence punctuation does not. Hyphens and slashes delimit terms in
    # phrases/lists such as Python-based and C/C++.
    adjacent = position + direction
    return (character == "." and 0 <= adjacent < len(text)
            and _identifier_character(text[adjacent]))


def _contains_literal_term(text: str, term: str) -> bool:
    pattern = re.compile(re.escape(term))
    position = 0
    dot_prefixed = not term.startswith(".")
    while (match := pattern.search(text, position)) is not None:
        start, end = match.span()
        if (not (dot_prefixed and start > 0 and text[start - 1] == ".")
                and not _joined_identifier(text, start - 1, -1)
                and not _joined_identifier(text, end, 1)):
            return True
        # Rejected matches can overlap a later valid multiword occurrence.
        position = start + 1
    return False


def _valid_claim_validation(value: object) -> bool:
    if type(value) is not dict:
        return False
    strategy = value.get("strategy")
    if type(strategy) is not str or strategy not in _VALID_CLAIM_STRATEGIES:
        return False
    claims = value.get("claims")
    if type(claims) is not list:
        return False
    return all(
        type(claim) is dict
        and _identifier(claim.get("fact_id"))
        and type(claim.get("decision")) is str
        and claim["decision"] in _VALID_CLAIM_DECISIONS
        for claim in claims
    )


def _valid_jd_quality_audit(audit: object, document: dict, context: dict) -> str | None:
    if type(audit) is not dict:
        return "TARGET_SNAPSHOT_INVALID"
    factual_validation = audit.get("factual_validation")
    if type(factual_validation) is not str or factual_validation != "PASS":
        return "DOCUMENT_NOT_VALIDATED"
    if (type(audit.get("job_id")) is not str
            or audit["job_id"] != document["job_id"]
            or type(audit.get("profile_version")) is not str
            or audit["profile_version"] != document["profile_version"]
            or not _digest(audit.get("job_fingerprint"))
            or audit["job_fingerprint"].lower() != context["target_fingerprint"].lower()
            or type(audit.get("document_id")) is not str
            or audit["document_id"] != document["id"]
            or type(audit.get("document_version")) is not int
            or audit["document_version"] != document["version"]):
        return "TARGET_SNAPSHOT_INVALID"
    artifact_sha256 = audit.get("artifact_sha256")
    if (type(artifact_sha256) is not dict
            or not _digest(artifact_sha256.get("txt"))
            or artifact_sha256["txt"].lower() != document["sha256"]["txt"].lower()):
        return "TARGET_SNAPSHOT_INVALID"
    return None


def audit_saved_resume(document: object, preview_text: object, *, validation_state: object) -> dict:
    """Report recorded target terms literally present in validated saved text.

    Whitespace is collapsed and Unicode casefolding is applied for comparison.
    Case/whitespace duplicates keep their first cleaned spelling and order.
    Source ``target_terms_sha256`` hashes compact UTF-8 JSON of the original
    recorded ``job_skills`` list, before deduplication or normalization. The
    recorded TXT checksum is retained; it is not a hash of the preview string.
    No aliases, stemming, qualification scores, or suggested claims are added.
    """
    validated = type(validation_state) is str and validation_state == "VALIDATED"
    if not validated or type(preview_text) is not str:
        return _unavailable("DOCUMENT_NOT_VALIDATED", validated=False)

    if (type(document) is not dict or type(document.get("kind")) is not str
            or document["kind"] != "resume"
            or not _identifier(document.get("id"))
            or not _identifier(document.get("job_id"))
            or not _version(document.get("version"))
            or not _identifier(document.get("profile_version"))
            or type(document.get("sha256")) is not dict
            or not _digest(document["sha256"].get("txt"))):
        return _unavailable("DOCUMENT_IDENTITY_INVALID", validated=True)

    if len(preview_text) > MAX_PREVIEW_CHARS:
        return _unavailable("AUDIT_INPUT_LIMIT_EXCEEDED", validated=True)
    if not _safe_unicode(preview_text):
        return _unavailable("DOCUMENT_NOT_VALIDATED", validated=False)
    text = _normal_whitespace(preview_text).casefold()
    if not text:
        return _unavailable("DOCUMENT_NOT_VALIDATED", validated=False)
    if len(text) > MAX_PREVIEW_CHARS:
        return _unavailable("AUDIT_INPUT_LIMIT_EXCEEDED", validated=True)
    if "responsibility_context_valid" in document and document["responsibility_context_valid"] is not True:
        return _unavailable("TARGET_SNAPSHOT_INVALID", validated=True)

    context = document.get("generation_context")
    if context is None:
        return _unavailable("TARGET_SNAPSHOT_MISSING", validated=True)
    if type(context) is not dict:
        return _unavailable("TARGET_SNAPSHOT_INVALID", validated=True)
    mode = context.get("mode")
    if mode is None or (type(mode) is str and mode != "APPROVED_SKILL_ORDER"):
        return _unavailable("TARGET_SNAPSHOT_MISSING", validated=True)
    if (type(mode) is not str or not _digest(context.get("target_fingerprint"))
            or not _identifier(context.get("job_id"))
            or context["job_id"] != document["job_id"]
            or type(context.get("job_skills")) is not list):
        return _unavailable("TARGET_SNAPSHOT_INVALID", validated=True)
    if "claim_validation" in context and not _valid_claim_validation(context["claim_validation"]):
        return _unavailable("DOCUMENT_NOT_VALIDATED", validated=False)
    if "jd_quality_audit" in context:
        jd_audit_error = _valid_jd_quality_audit(context["jd_quality_audit"], document, context)
        if jd_audit_error is not None:
            return _unavailable(
                jd_audit_error,
                validated=(jd_audit_error != "DOCUMENT_NOT_VALIDATED"),
            )

    recorded_terms = context["job_skills"]
    if len(recorded_terms) > MAX_TARGET_TERMS:
        return _unavailable("AUDIT_INPUT_LIMIT_EXCEEDED", validated=True)
    if not recorded_terms:
        return _unavailable("NO_TARGET_TERMS", validated=True)

    terms = []
    seen = set()
    for value in recorded_terms:
        if type(value) is not str:
            return _unavailable("TARGET_SNAPSHOT_INVALID", validated=True)
        if len(value) > MAX_TERM_CHARS:
            return _unavailable("AUDIT_INPUT_LIMIT_EXCEEDED", validated=True)
        if not _safe_unicode(value):
            return _unavailable("TARGET_SNAPSHOT_INVALID", validated=True)
        label = _normal_whitespace(value)
        normalized = label.casefold()
        if not normalized:
            return _unavailable("TARGET_SNAPSHOT_INVALID", validated=True)
        if len(normalized) > MAX_TERM_CHARS:
            return _unavailable("AUDIT_INPUT_LIMIT_EXCEEDED", validated=True)
        if normalized not in seen:
            terms.append((label, normalized))
            seen.add(normalized)

    present = []
    missing = []
    for label, normalized in terms:
        (present if _contains_literal_term(text, normalized) else missing).append(label)

    return {
        "schema_version": 1,
        "method": METHOD,
        "status": "AVAILABLE",
        "reason": "RECORDED_TARGET_TERMS",
        "factual_validation": "VALIDATED_SAVED_SOURCES",
        "source": {
            "document_id": document["id"],
            "document_version": document["version"],
            "profile_version": document["profile_version"],
            "text_sha256": document["sha256"]["txt"],
            "target_fingerprint": context["target_fingerprint"],
            "target_terms_sha256": hashlib.sha256(json.dumps(
                recorded_terms, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")).hexdigest(),
            "job_id": document["job_id"],
        },
        "present_terms": present,
        "missing_terms": missing,
        "term_count": len(terms),
    }


# --- Saved bounded-regeneration record readback (MJ-REF-041) -----------------
#
# Preparation stores the JD audit and its single permitted feedback pass in the
# resume's generation context and in the DOCUMENTS_VALIDATED receipt written in
# the same transaction. Readback re-checks that record against the immutable
# document row, the approved facts of its profile snapshot and that receipt, and
# projects only target terms and counts. Fact identifiers and fact text are not
# echoed. Any inconsistency withholds the whole projection.

REGENERATION_METHOD = "BOUNDED_REGENERATION_RECORD_V1"
REGENERATION_INTERPRETATION = "EXACT_TERM_PRESENCE_NOT_QUALIFICATION"
MAX_REGENERATIONS = 1
MAX_RECORD_TERMS = 1000
MAX_RECORD_FACTS = 1000
MAX_RECORD_TERM_CHARS = 100
_ARTIFACT_FORMATS = frozenset({"docx", "pdf", "txt"})
_REGENERATION_RECORD_KEYS = frozenset({
    "schema_version", "job_id", "job_fingerprint", "profile_version", "interpretation",
    "max_regenerations", "regeneration_count", "added_fact_ids", "factual_validation",
    "before", "after", "application_id", "document_id", "document_version",
    "artifact_sha256",
})
_PASS_KEYS = frozenset({
    "keyword_mentions", "supported_gaps", "source_supported_unmentioned",
    "unsupported_gaps", "fact_ids",
})
_TERM_FACT_KEYS = frozenset({"term", "fact_ids"})


class _RecordInvalid(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _regeneration_unavailable(reason: str, *, validated: bool) -> dict:
    return {
        "schema_version": 1,
        "method": REGENERATION_METHOD,
        "status": "UNAVAILABLE",
        "reason": reason,
        "factual_validation": "VALIDATED_SAVED_SOURCES" if validated else "NOT_VALIDATED",
        "source": None,
        "max_regenerations": None,
        "regeneration_count": None,
        "added_fact_count": None,
        "before": None,
        "after": None,
    }


def _record_term(value: object) -> bool:
    return (type(value) is str and 0 < len(value) <= MAX_RECORD_TERM_CHARS
            and _safe_unicode(value) and _normal_whitespace(value) == value)


def _fact_id_list(value: object, *, allow_empty: bool) -> list[str]:
    if (type(value) is not list or len(value) > MAX_RECORD_FACTS
            or (not allow_empty and not value)
            or not all(_identifier(item) for item in value)
            or len(set(value)) != len(value)):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    return list(value)


def _term_fact_rows(value: object) -> list[tuple[str, list[str]]]:
    if type(value) is not list or len(value) > MAX_RECORD_TERMS:
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    rows = []
    for row in value:
        if type(row) is not dict or set(row) != _TERM_FACT_KEYS or not _record_term(row["term"]):
            raise _RecordInvalid("REGENERATION_RECORD_INVALID")
        rows.append((row["term"], _fact_id_list(row["fact_ids"], allow_empty=False)))
    return rows


def _project_pass(value: object, approved: frozenset) -> tuple[dict, list[str], set[str], set[str]]:
    """Validate one stored audit pass and return its value-free projection."""
    if type(value) is not dict or set(value) != _PASS_KEYS:
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    fact_ids = _fact_id_list(value["fact_ids"], allow_empty=True)
    selected = set(fact_ids)
    mentions = _term_fact_rows(value["keyword_mentions"])
    gaps = _term_fact_rows(value["supported_gaps"])
    unmentioned = _term_fact_rows(value["source_supported_unmentioned"])
    unsupported = value["unsupported_gaps"]
    if (type(unsupported) is not list or len(unsupported) > MAX_RECORD_TERMS
            or not all(_record_term(term) for term in unsupported)):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    referenced = set(fact_ids)
    for _, ids in (*mentions, *gaps, *unmentioned):
        referenced.update(ids)
    if not referenced.issubset(approved):
        raise _RecordInvalid("FACT_PROVENANCE_INVALID")
    # Mentions and unmentioned support cite selected facts; supported gaps cite
    # only approved facts the pass did not select.
    if (any(not set(ids).issubset(selected) for _, ids in (*mentions, *unmentioned))
            or any(set(ids) & selected for _, ids in gaps)):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    mention_keys = [term.casefold() for term, _ in mentions]
    gap_keys = [term.casefold() for term, _ in gaps]
    unmentioned_keys = [term.casefold() for term, _ in unmentioned]
    unsupported_keys = [term.casefold() for term in unsupported]
    for keys in (mention_keys, gap_keys, unmentioned_keys, unsupported_keys):
        if len(set(keys)) != len(keys):
            raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    supported_keys = set(gap_keys) | set(unmentioned_keys)
    if (set(mention_keys) & supported_keys or set(mention_keys) & set(unsupported_keys)
            or supported_keys & set(unsupported_keys)):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    universe = set(mention_keys) | supported_keys | set(unsupported_keys)
    if len(universe) > MAX_RECORD_TERMS:
        raise _RecordInvalid("AUDIT_INPUT_LIMIT_EXCEEDED")
    projection = {
        "mentioned_terms": [term for term, _ in mentions],
        "supported_omitted_terms": [term for term, _ in gaps],
        "supported_unmentioned_terms": [term for term, _ in unmentioned],
        "unsupported_terms": list(unsupported),
        "fact_count": len(fact_ids),
    }
    gap_fact_ids = {identifier for _, ids in gaps for identifier in ids}
    return projection, fact_ids, universe, gap_fact_ids


def _receipt_matches(document: dict, record: dict, receipts: object) -> str | None:
    """Require one consistent same-application validation receipt for the row."""
    if type(receipts) is not list or not receipts:
        return "REGENERATION_RECEIPT_MISSING"
    context = document["generation_context"]
    for receipt in receipts:
        if (type(receipt) is not dict
                or type(receipt.get("profile_version")) is not str
                or receipt["profile_version"] != document["profile_version"]
                or type(receipt.get("document")) is not dict):
            return "REGENERATION_RECEIPT_MISMATCH"
        entry = receipt["document"]
        if (entry.get("id") != document["id"]
                or entry.get("fact_ids") != document["fact_ids"]
                or entry.get("sha256") != document["sha256"]
                or entry.get("claim_validation") != context.get("claim_validation")
                or entry.get("jd_quality_audit") != record):
            return "REGENERATION_RECEIPT_MISMATCH"
    return None


def project_regeneration_audit(document: object, *, validation_state: object,
                               approved_fact_ids: object, receipts: object) -> dict:
    """Project the saved JD audit and bounded regeneration pass of a resume.

    ``approved_fact_ids`` must contain the verified, user-approved facts of the
    document's own profile snapshot. ``receipts`` contains the matching
    DOCUMENTS_VALIDATED entries for this document, each as
    ``{"profile_version": ..., "document": <receipt entry>}``. The function
    performs no I/O and never regenerates or rescores content.
    """
    validated = type(validation_state) is str and validation_state == "VALIDATED"
    if not validated:
        return _regeneration_unavailable("DOCUMENT_NOT_VALIDATED", validated=False)
    if (type(document) is not dict or type(document.get("kind")) is not str
            or document["kind"] != "resume"
            or not _identifier(document.get("id"))
            or not _identifier(document.get("application_id"))
            or not _identifier(document.get("job_id"))
            or not _version(document.get("version"))
            or not _identifier(document.get("profile_version"))
            or type(document.get("fact_ids")) is not list
            or type(document.get("sha256")) is not dict
            or set(document["sha256"]) != _ARTIFACT_FORMATS
            or not all(_digest(document["sha256"][key]) for key in _ARTIFACT_FORMATS)):
        return _regeneration_unavailable("DOCUMENT_IDENTITY_INVALID", validated=True)
    if "responsibility_context_valid" in document and document["responsibility_context_valid"] is not True:
        return _regeneration_unavailable("REGENERATION_RECORD_INVALID", validated=True)
    context = document.get("generation_context")
    if context is None or (type(context) is dict and "jd_quality_audit" not in context):
        return _regeneration_unavailable("REGENERATION_RECORD_MISSING", validated=True)
    if type(context) is not dict:
        return _regeneration_unavailable("REGENERATION_RECORD_INVALID", validated=True)
    if "claim_validation" in context and not _valid_claim_validation(context["claim_validation"]):
        return _regeneration_unavailable("DOCUMENT_NOT_VALIDATED", validated=False)
    if (type(approved_fact_ids) not in (set, frozenset, list, tuple)
            or not all(_identifier(item) for item in approved_fact_ids)):
        return _regeneration_unavailable("FACT_PROVENANCE_INVALID", validated=True)
    approved = frozenset(approved_fact_ids)
    record = context["jd_quality_audit"]
    try:
        return _project_record(document, context, record, approved, receipts)
    except _RecordInvalid as error:
        return _regeneration_unavailable(error.reason, validated=True)


def _project_record(document, context, record, approved, receipts):
    if type(record) is not dict or set(record) != _REGENERATION_RECORD_KEYS:
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    if (type(record["schema_version"]) is not int or record["schema_version"] != 1
            or type(record["interpretation"]) is not str
            or record["interpretation"] != REGENERATION_INTERPRETATION
            or type(record["factual_validation"]) is not str
            or record["factual_validation"] != "PASS"
            or type(record["max_regenerations"]) is not int
            or record["max_regenerations"] != MAX_REGENERATIONS
            or type(record["regeneration_count"]) is not int
            or not 0 <= record["regeneration_count"] <= record["max_regenerations"]):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    # Job, profile, application and document tuple of the saved row.
    if (type(record["job_id"]) is not str or record["job_id"] != document["job_id"]
            or type(record["profile_version"]) is not str
            or record["profile_version"] != document["profile_version"]
            or type(record["application_id"]) is not str
            or record["application_id"] != document["application_id"]
            or type(record["document_id"]) is not str
            or record["document_id"] != document["id"]
            or type(record["document_version"]) is not int
            or record["document_version"] != document["version"]
            or not _digest(record["job_fingerprint"])
            or record["job_fingerprint"] != record["job_fingerprint"].lower()):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    if context.get("mode") == "APPROVED_SKILL_ORDER" and (
            not _digest(context.get("target_fingerprint"))
            or record["job_fingerprint"] != context["target_fingerprint"].lower()):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    artifacts = record["artifact_sha256"]
    if (type(artifacts) is not dict or set(artifacts) != _ARTIFACT_FORMATS
            or any(type(artifacts[key]) is not str or artifacts[key] != document["sha256"][key]
                   for key in _ARTIFACT_FORMATS)):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")

    before, before_ids, before_terms, before_gap_ids = _project_pass(record["before"], approved)
    after, after_ids, after_terms, _ = _project_pass(record["after"], approved)
    if before_terms != after_terms:
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    if context.get("mode") == "APPROVED_SKILL_ORDER":
        recorded = context.get("job_skills")
        if (type(recorded) is not list or len(recorded) > MAX_RECORD_TERMS
                or not all(type(term) is str for term in recorded)
                or {_normal_whitespace(term).casefold() for term in recorded} != before_terms):
            raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    if after_ids != document["fact_ids"]:
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    added = _fact_id_list(record["added_fact_ids"], allow_empty=True)
    if not set(added).issubset(approved):
        raise _RecordInvalid("FACT_PROVENANCE_INVALID")
    if record["regeneration_count"] == 0:
        if added or record["before"] != record["after"]:
            raise _RecordInvalid("REGENERATION_RECORD_INVALID")
    elif (not added or not set(added).issubset(before_gap_ids)
            or set(added) & set(before_ids)
            or set(after_ids) != set(before_ids) | set(added)):
        raise _RecordInvalid("REGENERATION_RECORD_INVALID")

    receipt_error = _receipt_matches(document, record, receipts)
    if receipt_error is not None:
        raise _RecordInvalid(receipt_error)
    return {
        "schema_version": 1,
        "method": REGENERATION_METHOD,
        "status": "AVAILABLE",
        "reason": "RECORDED_REGENERATION_AUDIT",
        "factual_validation": "VALIDATED_SAVED_SOURCES",
        "source": {
            "document_id": document["id"],
            "document_version": document["version"],
            "application_id": document["application_id"],
            "profile_version": document["profile_version"],
            "job_id": document["job_id"],
            "job_fingerprint": record["job_fingerprint"],
            "text_sha256": document["sha256"]["txt"],
        },
        "max_regenerations": record["max_regenerations"],
        "regeneration_count": record["regeneration_count"],
        "added_fact_count": len(added),
        "before": before,
        "after": after,
    }
