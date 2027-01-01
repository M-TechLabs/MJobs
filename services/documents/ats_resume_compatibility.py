"""Read-only, evidence-bound resume compatibility observations.

This module reports local parser observations and explicitly documented rule
profiles.  It does not predict hiring outcomes, modify document bytes, or infer
provider rules from ATS detection signatures.
"""
from __future__ import annotations

from datetime import date
import hashlib
import re


_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PROVIDERS = frozenset({
    "adp_recruiting", "applicantpro", "ashby", "bamboohr", "breezy",
    "dayforce", "greenhouse", "icims", "jazzhr", "jobvite", "lever",
    "neogov", "oracle_taleo", "paycom", "paylocity", "recruitee",
    "smartrecruiters", "successfactors", "teamtailor", "ukg", "workable",
    "workday",
})
_FORMATS = frozenset({"docx", "pdf", "txt"})
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_PROFILE_RULES = 100
MAX_PROFILE_EVIDENCE = 64
MAX_EVIDENCE_BYTES = 1024 * 1024
MAX_EVIDENCE_TOTAL_BYTES = 4 * 1024 * 1024
MAX_PROFILE_ID_CHARS = 128
_EVALUATORS = frozenset({
    "LOCAL_FORMAT_SUPPORTED",
    "LOCAL_PARSER_TEXT_AVAILABLE",
    "PROVIDER_RULE_UNAVAILABLE",
})
TRUSTED_APPLICABILITY_BASIS_VERIFIED_ATS_ROUTE = "VERIFIED_ATS_ROUTE"


class AtsProfileIntegrityError(LookupError):
    """A stored compatibility profile failed application-owned readback checks."""


def _unknown(reason: str, *, signals: list | None = None, document_sha256=None) -> dict:
    return {
        "schema_version": 1,
        "status": "UNKNOWN",
        "reason": reason,
        "provider": None,
        "document_sha256": document_sha256,
        "signals": signals or [],
        "score": None,
        "score_kind": None,
        "score_label": None,
        "scoring_explanation": None,
    }


def _digest(value: object) -> bool:
    return type(value) is str and len(value) == 64 and _SHA256.fullmatch(value) is not None


def _profile_valid(
    profile: object,
    evidence_content: dict,
    *,
    verify_evidence_digests: bool = True,
) -> bool:
    if (type(profile) is not dict
            or set(profile) != {"schema_version", "provider", "version", "effective_from",
                                "expires_on", "evidence", "rules"}
            or type(profile.get("schema_version")) is not int or profile["schema_version"] != 1):
        return False
    provider = profile.get("provider")
    if provider is not None and (type(provider) is not str or len(provider) > 32 or provider not in _PROVIDERS):
        return False
    if (type(profile.get("version")) is not str or not profile["version"].strip()
            or type(profile.get("effective_from")) is not str
            or len(profile["effective_from"]) != 10
            or type(profile.get("expires_on")) is not str
            or len(profile["expires_on"]) != 10
            or type(profile.get("evidence")) is not list
            or type(profile.get("rules")) is not list
            or len(profile["version"]) > 64
            or len(profile["rules"]) > MAX_PROFILE_RULES
            or len(profile["evidence"]) > MAX_PROFILE_EVIDENCE):
        return False
    try:
        effective_from = date.fromisoformat(profile["effective_from"])
        expires_on = date.fromisoformat(profile["expires_on"])
    except ValueError:
        return False
    if effective_from > expires_on:
        return False
    refs = set()
    for source in profile["evidence"]:
        if (type(source) is not dict or set(source) != {"id", "source", "sha256"}
                or type(source.get("id")) is not str
                or not source["id"] or len(source["id"]) > 128
                or type(source.get("source")) is not str
                or not source["source"] or len(source["source"]) > 500
                or not _digest(source.get("sha256"))
                or type(evidence_content.get(source["id"])) is not bytes
                or len(evidence_content[source["id"]]) > MAX_EVIDENCE_BYTES
                or (
                    verify_evidence_digests
                    and hashlib.sha256(evidence_content[source["id"]]).hexdigest()
                    != source["sha256"]
                )
                or source["id"] in refs):
            return False
        refs.add(source["id"])
    rule_ids = set()
    for rule in profile["rules"]:
        if (type(rule) is not dict
                or set(rule) != {"id", "scope", "evaluator", "confidence", "explanation", "evidence_refs"}
                or type(rule.get("id")) is not str
                or not rule["id"] or rule["id"] in rule_ids
                or len(rule["id"]) > 128
                or type(rule.get("evaluator")) is not str
                or rule["evaluator"] not in _EVALUATORS
                or type(rule.get("evidence_refs")) is not list
                or not rule["evidence_refs"]
                or len(rule["evidence_refs"]) > 16
                or any(type(ref) is not str or len(ref) > 128 or ref not in refs
                       for ref in rule["evidence_refs"])
                or type(rule.get("confidence")) not in (int, float)
                or not 0 <= rule["confidence"] <= 1
                or type(rule.get("explanation")) is not str
                or not rule["explanation"].strip() or len(rule["explanation"]) > 500):
            return False
        scope = rule.get("scope")
        if type(scope) is not str or scope not in {"GENERIC", "PROVIDER"}:
            return False
        if scope == "PROVIDER" and profile["provider"] is None:
            return False
        rule_ids.add(rule["id"])
    return True


def evaluate_ats_resume_compatibility(
    document_bytes: object,
    document_format: object,
    *,
    profile_id: object,
    registry_authority: object,
    selected_document_sha256: object,
    as_of: object,
    detected_ats: object = None,
    parser_observation: object = None,
    applicability_authority: object = None,
    requested_provider: object = None,
) -> dict:
    """Evaluate a byte snapshot against a trusted registry profile and local parse.

    The injected registry is an application-owned authority, not request data;
    its profile evidence is resolved to canonical bytes and SHA-256 checked.
    Parser results are produced here for these exact bounded bytes. Optional
    parser/detector arguments are untrusted hints and never establish evidence;
    raw detector dictionaries cannot verify ATS identity or tenant applicability.
    Only an application-owned ``applicability_authority`` injected by the local
    caller can establish trusted employer/tenant provider applicability.
    A requested ATS provider never overrides that authority: an explicit
    provider selection conflicting with verified applicability fails closed.
    """
    if type(document_bytes) is not bytes:
        return _unknown("DOCUMENT_BYTES_MISSING_OR_INVALID")
    if not document_bytes or len(document_bytes) > MAX_DOCUMENT_BYTES:
        return _unknown("DOCUMENT_SIZE_OUT_OF_BOUNDS")
    digest = hashlib.sha256(document_bytes).hexdigest()
    if not _digest(selected_document_sha256):
        return _unknown("IMMUTABLE_DOCUMENT_SELECTOR_MISSING", document_sha256=digest)
    if selected_document_sha256 != digest:
        return _unknown("IMMUTABLE_DOCUMENT_SELECTOR_MISMATCH", document_sha256=digest)
    if type(as_of) is not str:
        return _unknown("EVALUATION_DATE_MISSING", document_sha256=digest)
    if len(as_of) != 10:
        return _unknown("EVALUATION_DATE_INVALID", document_sha256=digest)
    try:
        evaluated_on = date.fromisoformat(as_of)
    except ValueError:
        return _unknown("EVALUATION_DATE_INVALID", document_sha256=digest)
    if (type(profile_id) is not str or not profile_id or len(profile_id) > MAX_PROFILE_ID_CHARS
            or not callable(getattr(registry_authority, "resolve_profile", None))):
        return _unknown("TRUSTED_PROFILE_AUTHORITY_MISSING", document_sha256=digest)
    try:
        resolved = registry_authority.resolve_profile(profile_id)
    except AtsProfileIntegrityError:
        return _unknown("PROFILE_EVIDENCE_MISMATCH_OR_INVALID", document_sha256=digest)
    except Exception:
        return _unknown("TRUSTED_PROFILE_UNAVAILABLE", document_sha256=digest)
    if (type(resolved) is not dict
            or set(resolved) != {"profile_id", "profile", "evidence_content"}
            or resolved.get("profile_id") != profile_id
            or type(resolved.get("profile")) is not dict
            or type(resolved.get("evidence_content")) is not dict
            or len(resolved["evidence_content"]) > MAX_PROFILE_EVIDENCE
            or not all(type(key) is str and len(key) <= 128
                       and type(value) is bytes and len(value) <= MAX_EVIDENCE_BYTES
                       for key, value in resolved["evidence_content"].items())
            or sum(len(value) for value in resolved["evidence_content"].values()) > MAX_EVIDENCE_TOTAL_BYTES):
        return _unknown("TRUSTED_PROFILE_RECORD_INVALID", document_sha256=digest)
    profile = resolved["profile"]
    if not _profile_valid(profile, resolved["evidence_content"]):
        return _unknown("PROFILE_EVIDENCE_MISMATCH_OR_INVALID", document_sha256=digest)
    if evaluated_on < date.fromisoformat(profile["effective_from"]):
        return _unknown("PROFILE_NOT_YET_EFFECTIVE", document_sha256=digest)
    if evaluated_on > date.fromisoformat(profile["expires_on"]):
        return _unknown("PROFILE_STALE", document_sha256=digest)

    provider = profile["provider"]
    provider_verified = False
    applicability_evidence = []
    if applicability_authority is not None:
        resolver = getattr(
            applicability_authority,
            "resolve_employer_tenant_applicability",
            None,
        )
        if not callable(resolver):
            return _unknown(
                "TRUSTED_APPLICABILITY_AUTHORITY_MISSING",
                document_sha256=digest,
            )
        try:
            trusted = resolver()
        except Exception:
            return _unknown("TRUSTED_APPLICABILITY_UNAVAILABLE", document_sha256=digest)
        if trusted is not None:
            if (type(trusted) is not dict
                    or set(trusted) != {"provider", "basis", "route_id", "tenant_sha256"}
                    or type(trusted.get("provider")) is not str
                    or trusted["provider"] not in _PROVIDERS
                    or trusted.get("basis")
                    != TRUSTED_APPLICABILITY_BASIS_VERIFIED_ATS_ROUTE
                    or type(trusted.get("route_id")) is not str
                    or not trusted["route_id"] or len(trusted["route_id"]) > 128
                    or trusted["route_id"] != trusted["route_id"].strip()
                    or any(ord(character) < 32 or ord(character) == 127
                           for character in trusted["route_id"])
                    or not _digest(trusted.get("tenant_sha256"))):
                return _unknown(
                    "TRUSTED_APPLICABILITY_RECORD_INVALID",
                    document_sha256=digest,
                )
            if provider is not None and trusted["provider"] != provider:
                return _unknown(
                    "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH",
                    document_sha256=digest,
                )
            if (requested_provider is not None
                    and (type(requested_provider) is not str
                         or requested_provider not in _PROVIDERS
                         or trusted["provider"] != requested_provider)):
                return _unknown(
                    "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH",
                    document_sha256=digest,
                )
            if provider is not None:
                provider_verified = True
                applicability_evidence = [{
                    "basis": trusted["basis"],
                    "route_id": trusted["route_id"],
                    "tenant_sha256": trusted["tenant_sha256"],
                }]
    # These raw caller hints are intentionally not consumed as verified records.
    parser_refused = False
    parser_unavailable = False
    try:
        if type(document_format) is str and len(document_format) <= 8 and document_format.casefold() in _FORMATS:
            from services.career_profile.extraction import (
                NATIVE_PARSER_START_FAILURE_WARNING,
                NATIVE_PARSER_TIMEOUT_WARNING,
                extract_resume_text,
            )
            parser_result = extract_resume_text(document_bytes, document_format.casefold())
            parser_warnings = parser_result.get("warnings")
            parser_unavailable = (
                parser_result.get("status") == "UNREADABLE"
                and isinstance(parser_warnings, list)
                and any(
                    warning in {
                        NATIVE_PARSER_TIMEOUT_WARNING,
                        NATIVE_PARSER_START_FAILURE_WARNING,
                    }
                    for warning in parser_warnings
                )
            )
        else:
            parser_result = {"status": "UNKNOWN"}
    except ValueError:
        # The parser raises this for its size, page and archive limits. That is
        # a local refusal to read these bytes, not a missing observation.
        parser_result, parser_refused = {"status": "UNKNOWN"}, True
    except Exception:
        parser_result = {"status": "UNKNOWN"}

    signals = []
    for rule in profile["rules"]:
        applicability = "APPLICABLE" if rule["scope"] == "GENERIC" else "UNKNOWN_PROVIDER_APPLICABILITY"
        status = "UNKNOWN"
        reason = "RULE_NOT_IMPLEMENTED"
        # A local observation cannot establish a provider-scoped result.
        if rule["scope"] == "PROVIDER" or rule["evaluator"] == "PROVIDER_RULE_UNAVAILABLE":
            if provider_verified:
                applicability = "UNKNOWN_PROVIDER_RULE"
                reason = "NO_VERIFIED_PROVIDER_RULE"
            else:
                applicability = "UNKNOWN_PROVIDER_APPLICABILITY"
                reason = "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE"
        elif rule["evaluator"] == "LOCAL_FORMAT_SUPPORTED":
            if type(document_format) is str and len(document_format) <= 8 and document_format.casefold() in _FORMATS:
                status, reason = "OBSERVED", "SUPPORTED_LOCAL_FORMAT"
            elif document_format is not None:
                status, reason = "NOT_OBSERVED", "UNSUPPORTED_OR_UNKNOWN_LOCAL_FORMAT"
            else:
                reason = "DOCUMENT_FORMAT_MISSING"
        elif rule["evaluator"] == "LOCAL_PARSER_TEXT_AVAILABLE":
            if parser_refused:
                status, reason = "NOT_OBSERVED", "LOCAL_TEXT_EXTRACTION_LIMIT_EXCEEDED"
            elif parser_unavailable:
                reason = "LOCAL_PARSER_OBSERVATION_UNKNOWN"
            elif parser_result.get("status") == "READY_FOR_REVIEW":
                status, reason = "OBSERVED", "LOCAL_TEXT_EXTRACTION_REPORTED_READY"
            elif parser_result.get("status") in {"UNREADABLE", "NEEDS_OCR"}:
                status, reason = "NOT_OBSERVED", "LOCAL_TEXT_EXTRACTION_NOT_READY"
            else:
                reason = "LOCAL_PARSER_OBSERVATION_UNKNOWN"
        signals.append({
            "id": rule["id"],
            "scope": rule["scope"],
            "status": status,
            "reason": reason,
            "applicability": applicability,
            "confidence": rule["confidence"],
            "explanation": rule["explanation"],
            "evidence_refs": list(rule["evidence_refs"]),
            "applicability_evidence": (
                list(applicability_evidence)
                if (rule["scope"] == "PROVIDER"
                    or rule["evaluator"] == "PROVIDER_RULE_UNAVAILABLE")
                else []
            ),
        })

    has_known_signal = any(signal["status"] in {"OBSERVED", "NOT_OBSERVED"}
                           for signal in signals)
    # This score summarizes only the local format/parser observations above.
    # Provider-scoped rules and UNKNOWN observations have no verified weight.
    scored_signals = [
        signal for signal in signals
        if signal["scope"] == "GENERIC"
        and signal["applicability"] == "APPLICABLE"
        and signal["status"] in {"OBSERVED", "NOT_OBSERVED"}
        and signal["confidence"] > 0
    ]
    # An applicable rule that could not be observed makes the share unrepresentative:
    # a format match alone must not read as a fully compatible parse.
    if any(signal["applicability"] == "APPLICABLE" and signal["status"] == "UNKNOWN"
           and signal["confidence"] > 0 for signal in signals):
        scored_signals = []
    total_weight = sum(signal["confidence"] for signal in scored_signals)
    score = (
        round(100 * sum(
            signal["confidence"] for signal in scored_signals
            if signal["status"] == "OBSERVED"
        ) / total_weight)
        if total_weight else None
    )
    scoring_explanation = ({
        "basis": (
            "confidence-weighted share of evaluated generic signals for MJobs' own "
            "parser; does not predict how any employer or vendor system reads a resume"
        ),
        "eligible_signal_ids": [signal["id"] for signal in scored_signals],
        "excluded_unknown_signal_ids": [
            signal["id"] for signal in signals if signal["status"] == "UNKNOWN"
        ],
        "denominator": total_weight,
    } if score is not None else None)
    referenced_evidence = {
        ref for signal in signals for ref in signal["evidence_refs"]
    }
    evidence_provenance = [
        {"id": source["id"], "source": source["source"], "sha256": source["sha256"]}
        for source in sorted(profile["evidence"], key=lambda item: item["id"])
        if source["id"] in referenced_evidence
    ]
    return {
        "schema_version": 1,
        "status": "AVAILABLE" if has_known_signal else "UNKNOWN",
        "reason": ("EVIDENCE_BOUND_OBSERVATIONS" if has_known_signal else
                   "NO_EVALUABLE_SIGNALS" if signals else "PROFILE_HAS_NO_RULES"),
        "provider": provider if provider_verified else None,
        "profile": {"version": profile["version"], "effective_from": profile["effective_from"],
                    "expires_on": profile["expires_on"], "evidence": evidence_provenance},
        "document_sha256": digest,
        "input_sha256_after": hashlib.sha256(document_bytes).hexdigest(),
        "signals": signals,
        "score": score,
        "score_kind": "LOCAL_FORMAT_PARSE_COMPATIBILITY" if score is not None else None,
        "score_label": "Compatibility with MJobs' own parser" if score is not None else None,
        "scoring_explanation": scoring_explanation,
    }
