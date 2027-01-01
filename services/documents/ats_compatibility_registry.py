"""Durable registry and read-only evaluation integration for MJ-REF-051.

The pure evaluator in :mod:`services.documents.ats_resume_compatibility` owns
the fail-closed observation contract.  This module adds the application-owned,
versioned profile store and the profile-scoped document evaluation boundary.
It never writes resume bytes, never emits a hiring score, and never turns an
unknown provider or unsupported rule into an observed compatibility claim.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, NoResultFound, SQLAlchemyError

from packages.persistence.ats_compatibility import (
    ats_compatibility_profile_evidence,
    ats_compatibility_profiles,
)
from packages.persistence.store import identity
from services.documents.ats_resume_compatibility import (
    AtsProfileIntegrityError,
    MAX_EVIDENCE_BYTES,
    MAX_EVIDENCE_TOTAL_BYTES,
    MAX_PROFILE_EVIDENCE,
    MAX_PROFILE_ID_CHARS,
    _PROVIDERS,
    _profile_valid,
    evaluate_ats_resume_compatibility,
)
from services.documents.ats_applicability import (
    ApplicationEmployerTenantApplicability,
    AtsApplicabilityError,
    resolve_application_employer_tenant_applicability,
)
from services.documents.library import read_library_document
from services.documents.uploads import UploadIntegrityError, read_resume


PROFILE_APPLICABILITY_GENERIC = "GENERIC_LOCAL_ONLY"
PROFILE_APPLICABILITY_PROVIDER = "PROVIDER_SCOPED_UNVERIFIED"
PROFILE_APPLICABILITY_INVALID = "UNVERIFIED_INVALID_PROFILE"
PROFILE_INTEGRITY_VERIFIED = "VERIFIED"
PROFILE_INTEGRITY_EVIDENCE_MISMATCH = "EVIDENCE_MISMATCH"
PROFILE_INTEGRITY_INVALID = "INVALID_PROFILE"

LIMITATIONS = (
    "This score measures compatibility with MJobs' own parser only and does not "
    "predict how any employer or vendor system reads a resume. It is not an "
    "employer hiring score, ranking, or prediction of hiring outcomes.",
    "Vendor-specific resume profiles are moved to after 1.0; provider-specific "
    "applicability and rules remain UNKNOWN unless verified provider applicability "
    "and source evidence exist.",
    "The original document was read only; no resume bytes, facts, or profile "
    "versions were modified.",
)

# The built-in profile ships with the code whose behaviour it describes. It is
# served from memory rather than seeded into the database, so it cannot drift
# from the running parser or add rows to an otherwise empty workspace. A change
# to the described behaviour needs a new ID, version and contract text.
BUILTIN_PROFILE_ID = "mjobs-builtin-local-parser-1"
BUILTIN_PROFILE_VERSION = "1-builtin"
_BUILTIN_EVIDENCE_ID = "mjobs-local-parser-contract"
_BUILTIN_EVIDENCE = (
    b"MJobs local resume parser contract, version 1.\n"
    b"Accepted input: PDF, DOCX and UTF-8 TXT files of at most 10 MiB.\n"
    b"Observation: whether readable text was extracted from the selected bytes.\n"
    b"Scope: Compatibility with MJobs' own parser only. This does not predict "
    b"how any employer or vendor system reads a resume, ranks it, or rejects it.\n"
)


class AtsCompatibilityRegistryError(ValueError):
    """Sanitized service error for registry and evaluation operations."""

    def __init__(self, code: str, message: str, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _fail(code: str, message: str, status_code: int = 422):
    raise AtsCompatibilityRegistryError(code, message, status_code)


def _valid_text(value: object, *, max_chars: int) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= max_chars
        and value.strip() == value
        and not any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def _validate_profile_id(value: object, *, code: str = "ATS_PROFILE_ID_INVALID",
                         status_code: int = 422) -> str:
    if not _valid_text(value, max_chars=MAX_PROFILE_ID_CHARS):
        _fail(code, "A valid compatibility profile ID is required", status_code)
    return value


def _validate_as_of(value: object, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if type(value) is not str or len(value) != 10:
        _fail("ATS_COMPATIBILITY_DATE_INVALID", "Evaluation date must be YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        _fail("ATS_COMPATIBILITY_DATE_INVALID", "Evaluation date must be YYYY-MM-DD")
    return value


def _validate_evidence_content(value: object, *, profile: dict) -> dict[str, bytes]:
    raw_evidence = profile.get("evidence")
    if type(raw_evidence) is not list:
        _fail(
            "ATS_COMPATIBILITY_PROFILE_INVALID",
            "Compatibility profile evidence metadata must be a bounded list",
        )
    if (type(value) is not dict
            or len(value) > MAX_PROFILE_EVIDENCE
            or not all(
                type(key) is str
                and 0 < len(key) <= 128
                and type(content) is bytes
                and len(content) <= MAX_EVIDENCE_BYTES
                for key, content in value.items()
            )
            or sum(len(content) for content in value.values()) > MAX_EVIDENCE_TOTAL_BYTES):
        _fail(
            "ATS_COMPATIBILITY_PROFILE_INVALID",
            "Profile evidence content is missing, unbounded, or not canonical bytes",
        )
    evidence_ids = {
        item.get("id") for item in raw_evidence
        if type(item) is dict and type(item.get("id")) is str
    }
    if set(value) != evidence_ids:
        _fail(
            "ATS_COMPATIBILITY_PROFILE_INVALID",
            "Profile evidence metadata must exactly match its canonical bytes",
        )
    return {key: bytes(content) for key, content in value.items()}


def _validate_profile(profile: object, evidence_content: object) -> tuple[dict, dict[str, bytes]]:
    if type(profile) is not dict:
        _fail("ATS_COMPATIBILITY_PROFILE_INVALID", "Compatibility profile must be an object")
    copied_profile = deepcopy(profile)
    copied_content = _validate_evidence_content(evidence_content, profile=copied_profile)
    if not _profile_valid(copied_profile, copied_content):
        _fail(
            "ATS_COMPATIBILITY_PROFILE_INVALID",
            "Compatibility profile is malformed, out of bounds, or has mismatched evidence",
        )
    if date.fromisoformat(copied_profile["effective_from"]) > date.fromisoformat(
        copied_profile["expires_on"]
    ):
        _fail(
            "ATS_COMPATIBILITY_PROFILE_INVALID",
            "Compatibility profile effective date must not follow its expiry date",
        )
    return copied_profile, copied_content


def _scope_key(profile: dict) -> str:
    return profile["provider"] or "GENERIC"


def _evidence_metadata(rows: list) -> list[dict]:
    return [
        {
            "id": row["evidence_id"],
            "source": row["source"],
            "sha256": row["sha256"],
        }
        for row in sorted(rows, key=lambda item: item["evidence_id"])
    ]


def _materialize_profile(row, evidence_rows: list) -> tuple[dict, dict[str, bytes]]:
    record = dict(row)
    profile = {
        "schema_version": 1,
        "provider": record.get("provider"),
        "version": record.get("version"),
        "effective_from": record.get("effective_from"),
        "expires_on": record.get("expires_on"),
        "evidence": _evidence_metadata(evidence_rows),
        "rules": deepcopy(record.get("rules")),
    }
    content: dict[str, bytes] = {}
    for item in evidence_rows:
        evidence_id = item.get("evidence_id")
        raw_content = item.get("content")
        if type(evidence_id) is str and type(raw_content) is bytes:
            content[evidence_id] = raw_content
    return profile, content


def _readback_integrity(row, evidence_rows: list) -> str:
    """Verify stored profile metadata and canonical evidence for readback."""
    record = dict(row)
    profile, content = _materialize_profile(record, evidence_rows)
    structure_valid = (
        _valid_text(record.get("id"), max_chars=MAX_PROFILE_ID_CHARS)
        and len(content) <= MAX_PROFILE_EVIDENCE
        and sum(len(value) for value in content.values())
        <= MAX_EVIDENCE_TOTAL_BYTES
        and _profile_valid(profile, content, verify_evidence_digests=False)
    )
    if structure_valid:
        scope_key = record.get("scope_key")
        if scope_key is not None and scope_key != _scope_key(profile):
            structure_valid = False
    if not structure_valid:
        return PROFILE_INTEGRITY_INVALID
    if not _profile_valid(profile, content, verify_evidence_digests=True):
        return PROFILE_INTEGRITY_EVIDENCE_MISMATCH
    return PROFILE_INTEGRITY_VERIFIED


def _safe_date(value: object) -> str:
    if type(value) is not str or len(value) != 10:
        return "unknown"
    try:
        date.fromisoformat(value)
    except ValueError:
        return "unknown"
    return value


def _validity(row, as_of: str | None) -> str:
    if as_of is None:
        return "UNSPECIFIED"
    if as_of < row["effective_from"]:
        return "NOT_YET_EFFECTIVE"
    if as_of > row["expires_on"]:
        return "STALE"
    return "EFFECTIVE"


def _summary(
    row,
    evidence_rows: list,
    *,
    as_of: str | None,
    integrity: str | None = None,
) -> dict:
    if integrity is None:
        integrity = _readback_integrity(row, evidence_rows)
    if integrity == PROFILE_INTEGRITY_INVALID:
        record = dict(row)
        safe_id = (
            record.get("id")
            if _valid_text(record.get("id"), max_chars=MAX_PROFILE_ID_CHARS)
            else "invalid-profile"
        )
        provider = record.get("provider")
        if type(provider) is not str or provider not in _PROVIDERS:
            provider = None
        version = (
            record.get("version")
            if _valid_text(record.get("version"), max_chars=64)
            else "unknown"
        )
        return {
            "ats_profile_id": safe_id,
            "provider": provider,
            "applicability": PROFILE_APPLICABILITY_INVALID,
            "version": version,
            "effective_from": _safe_date(record.get("effective_from")),
            "expires_on": _safe_date(record.get("expires_on")),
            "validity": "INVALID_PROFILE",
            "rules": [],
            "evidence": [],
            "limitations": [
                "Stored compatibility profile failed readback validation and is "
                "not presented as applicable; evaluation remains UNKNOWN until "
                "the stored metadata and canonical evidence are restored.",
            ],
            "integrity": PROFILE_INTEGRITY_INVALID,
        }
    provider = row["provider"]
    rules = deepcopy(row["rules"]) if type(row["rules"]) is list else []
    limitations = [
        "Profile applicability is limited to the recorded rule scope and source "
        "evidence; vendor-specific resume profiles are moved to after 1.0 and "
        "provider-specific applicability is unverified.",
    ]
    if any(rule.get("evaluator") == "PROVIDER_RULE_UNAVAILABLE" for rule in rules):
        limitations.append(
            "Provider-scoped rules without verified evidence remain UNKNOWN and "
            "are not converted into compatibility claims."
        )
    if integrity == PROFILE_INTEGRITY_EVIDENCE_MISMATCH:
        limitations.append(
            "Stored profile evidence bytes no longer match their recorded "
            "SHA-256; evaluation fails closed to UNKNOWN until the evidence is "
            "restored."
        )
    return {
        "ats_profile_id": row["id"],
        "provider": provider,
        "applicability": (
            PROFILE_APPLICABILITY_GENERIC if provider is None
            else PROFILE_APPLICABILITY_PROVIDER
        ),
        "version": row["version"],
        "effective_from": row["effective_from"],
        "expires_on": row["expires_on"],
        "validity": _validity(row, as_of),
        "rules": rules,
        "evidence": _evidence_metadata(evidence_rows),
        "limitations": limitations,
        "integrity": integrity,
    }


def _evidence_rows_for(connection, profile_ids: list[str]) -> dict[str, list]:
    if not profile_ids:
        return {}
    rows = connection.execute(
        select(ats_compatibility_profile_evidence)
        .where(ats_compatibility_profile_evidence.c.profile_id.in_(profile_ids))
        .order_by(
            ats_compatibility_profile_evidence.c.profile_id,
            ats_compatibility_profile_evidence.c.evidence_id,
        )
    ).mappings().all()
    grouped: dict[str, list] = {}
    for row in rows:
        grouped.setdefault(row["profile_id"], []).append(row)
    return grouped


def _require_owner_profile(store, profile_id: object) -> None:
    if not _valid_text(profile_id, max_chars=MAX_PROFILE_ID_CHARS):
        _fail(
            "ATS_COMPATIBILITY_PROFILE_NOT_FOUND",
            "Applicant profile was not found",
            404,
        )
    try:
        store.profile(profile_id)
    except NoResultFound:
        _fail(
            "ATS_COMPATIBILITY_PROFILE_NOT_FOUND",
            "Applicant profile was not found",
            404,
        )


def _builtin_record() -> tuple[dict, list[dict]]:
    """Return fresh copies of the built-in profile row and its evidence row."""
    rules = [
        {
            "id": "local-format",
            "scope": "GENERIC",
            "evaluator": "LOCAL_FORMAT_SUPPORTED",
            "confidence": 1.0,
            "explanation": "MJobs' own parser accepts this file format. This does not "
                           "predict how any employer or vendor system reads a resume.",
            "evidence_refs": [_BUILTIN_EVIDENCE_ID],
        },
        {
            "id": "local-text",
            "scope": "GENERIC",
            "evaluator": "LOCAL_PARSER_TEXT_AVAILABLE",
            "confidence": 1.0,
            "explanation": "MJobs' own parser extracted readable text from these bytes. "
                           "This does not predict how any employer or vendor system "
                           "reads a resume.",
            "evidence_refs": [_BUILTIN_EVIDENCE_ID],
        },
    ]
    row = {
        "id": BUILTIN_PROFILE_ID,
        "provider": None,
        "version": BUILTIN_PROFILE_VERSION,
        "effective_from": "2026-12-22",
        "expires_on": "9999-12-31",
        "rules": rules,
    }
    evidence_row = {
        "evidence_id": _BUILTIN_EVIDENCE_ID,
        "source": "mjobs://built-in/local-parser-contract/1",
        "sha256": hashlib.sha256(_BUILTIN_EVIDENCE).hexdigest(),
        "content": _BUILTIN_EVIDENCE,
    }
    return row, [evidence_row]


def register_ats_compatibility_profile(
    store,
    *,
    profile_id: object,
    profile: object,
    evidence_content: object,
) -> dict:
    """Persist one immutable versioned compatibility profile atomically.

    Registration validates the complete profile, evidence hashes, bounds, dates,
    and rule scopes before writing.  Replaying the exact same registration is
    idempotent; reusing an ID or version for different content is a conflict.
    """

    profile_id = _validate_profile_id(profile_id)
    clean_profile, clean_content = _validate_profile(profile, evidence_content)
    if profile_id == BUILTIN_PROFILE_ID or (
        clean_profile["provider"] is None
        and clean_profile["version"] == BUILTIN_PROFILE_VERSION
    ):
        _fail(
            "ATS_COMPATIBILITY_PROFILE_CONFLICT",
            "This compatibility profile ID or version is reserved for the built-in profile",
            409,
        )
    now = datetime.now(timezone.utc)
    evidence_rows = [
        {
            "id": identity("ats-compat-evidence", profile_id, item["id"]),
            "profile_id": profile_id,
            "evidence_id": item["id"],
            "source": item["source"],
            "sha256": item["sha256"],
            "content": clean_content[item["id"]],
            "created_at": now,
        }
        for item in sorted(clean_profile["evidence"], key=lambda entry: entry["id"])
    ]
    row = {
        "id": profile_id,
        "scope_key": _scope_key(clean_profile),
        "provider": clean_profile["provider"],
        "version": clean_profile["version"],
        "effective_from": clean_profile["effective_from"],
        "expires_on": clean_profile["expires_on"],
        "rules": deepcopy(clean_profile["rules"]),
        "created_at": now,
    }
    try:
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            existing = connection.execute(
                select(ats_compatibility_profiles).where(
                    ats_compatibility_profiles.c.id == profile_id
                )
            ).mappings().one_or_none()
            if existing is not None:
                existing_evidence = list(connection.execute(
                    select(ats_compatibility_profile_evidence).where(
                        ats_compatibility_profile_evidence.c.profile_id == profile_id
                    )
                ).mappings())
                matches = (
                    existing["scope_key"] == row["scope_key"]
                    and existing["provider"] == row["provider"]
                    and existing["version"] == row["version"]
                    and existing["effective_from"] == row["effective_from"]
                    and existing["expires_on"] == row["expires_on"]
                    and existing["rules"] == row["rules"]
                    and sorted(
                        (item["id"], item["profile_id"], item["evidence_id"],
                         item["source"], item["sha256"], bytes(item["content"]))
                        for item in existing_evidence
                    )
                    == sorted(
                        (item["id"], item["profile_id"], item["evidence_id"],
                         item["source"], item["sha256"], bytes(item["content"]))
                        for item in evidence_rows
                    )
                )
                if not matches:
                    _fail(
                        "ATS_COMPATIBILITY_PROFILE_CONFLICT",
                        "An immutable compatibility profile with this ID already exists",
                        409,
                    )
                return _summary(
                    existing,
                    existing_evidence,
                    as_of=None,
                )
            conflict = connection.execute(
                select(ats_compatibility_profiles.c.id).where(
                    ats_compatibility_profiles.c.scope_key == row["scope_key"],
                    ats_compatibility_profiles.c.version == row["version"],
                )
            ).scalar_one_or_none()
            if conflict is not None:
                _fail(
                    "ATS_COMPATIBILITY_PROFILE_VERSION_EXISTS",
                    "This compatibility profile version is already registered",
                    409,
                )
            connection.execute(ats_compatibility_profiles.insert().values(**row))
            for evidence_row in evidence_rows:
                connection.execute(
                    ats_compatibility_profile_evidence.insert().values(**evidence_row)
                )
            return _summary(row, evidence_rows, as_of=None)
    except AtsCompatibilityRegistryError:
        raise
    except IntegrityError:
        _fail(
            "ATS_COMPATIBILITY_PROFILE_CONFLICT",
            "A compatibility profile with this ID or version already exists",
            409,
        )
    except SQLAlchemyError:
        _fail(
            "ATS_COMPATIBILITY_STORAGE_UNAVAILABLE",
            "Compatibility profile storage is unavailable",
            503,
        )


def list_ats_compatibility_profiles(store, profile_id: object, *, as_of: object = None) -> dict:
    """Read registered profile metadata and evidence references without bytes."""

    _require_owner_profile(store, profile_id)
    owner_profile_id = profile_id
    checked_as_of = _validate_as_of(as_of, required=False)
    try:
        with store.engine.connect() as connection:
            rows = connection.execute(
                select(ats_compatibility_profiles)
                .order_by(
                    ats_compatibility_profiles.c.scope_key,
                    ats_compatibility_profiles.c.effective_from,
                    ats_compatibility_profiles.c.version,
                    ats_compatibility_profiles.c.id,
                )
                .limit(500)
            ).mappings().all()
            grouped_evidence = _evidence_rows_for(connection, [row["id"] for row in rows])
    except SQLAlchemyError:
        _fail(
            "ATS_COMPATIBILITY_STORAGE_UNAVAILABLE",
            "Compatibility profile storage is unavailable",
            503,
        )
    builtin_row, builtin_evidence = _builtin_record()
    return {
        "owner_profile_id": owner_profile_id,
        "as_of": checked_as_of,
        "supported_ats_providers": sorted(_PROVIDERS),
        "profiles": [
            _summary(row, grouped_evidence.get(row["id"], []), as_of=checked_as_of)
            for row in rows
        ] + [_summary(builtin_row, builtin_evidence, as_of=checked_as_of)],
    }


class AtsCompatibilityRegistry:
    """Application-owned registry authority consumed by the pure evaluator."""

    def __init__(self, store, *, verify_integrity: bool = False):
        self.store = store
        self.verify_integrity = verify_integrity

    def resolve_profile(self, profile_id: str) -> dict:
        if not _valid_text(profile_id, max_chars=MAX_PROFILE_ID_CHARS):
            raise LookupError("PROFILE_NOT_FOUND")
        if profile_id == BUILTIN_PROFILE_ID:
            row, evidence_rows = _builtin_record()
        else:
            with self.store.engine.connect() as connection:
                row = connection.execute(
                    select(ats_compatibility_profiles).where(
                        ats_compatibility_profiles.c.id == profile_id
                    )
                ).mappings().one_or_none()
                if row is None:
                    raise LookupError("PROFILE_NOT_FOUND")
                evidence_rows = list(connection.execute(
                    select(ats_compatibility_profile_evidence)
                    .where(ats_compatibility_profile_evidence.c.profile_id == profile_id)
                    .order_by(ats_compatibility_profile_evidence.c.evidence_id)
                ).mappings())
        if (
            self.verify_integrity
            and _readback_integrity(row, evidence_rows) != PROFILE_INTEGRITY_VERIFIED
        ):
            raise AtsProfileIntegrityError("PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        return {
            "profile_id": profile_id,
            "profile": {
                "schema_version": 1,
                "provider": row["provider"],
                "version": row["version"],
                "effective_from": row["effective_from"],
                "expires_on": row["expires_on"],
                "evidence": _evidence_metadata(evidence_rows),
                "rules": deepcopy(row["rules"]),
            },
            "evidence_content": {
                item["evidence_id"]: bytes(item["content"])
                for item in evidence_rows
            },
        }


def _version_key(version: str) -> list:
    """Order digit runs numerically so 1.10.0 follows 1.9.0."""
    return [int(part) if index % 2 else part
            for index, part in enumerate(re.split(r"([0-9]+)", version))]


def _choose_profile(rows: list, as_of: str) -> str | None:
    if not rows:
        return None
    effective = [
        row for row in rows
        if row["effective_from"] <= as_of <= row["expires_on"]
    ]
    pool = effective or rows
    selected = max(
        pool,
        key=lambda row: (row["effective_from"], _version_key(row["version"]), row["id"]),
    )
    return selected["id"]


def _unknown_result(
    reason: str,
    *,
    document_sha256: str,
    owner_profile_id: str,
    ats_profile_id: str | None,
    requested_ats_provider: str | None,
    profile_scope: str | None,
    extra_limitations: tuple[str, ...] = (),
) -> dict:
    return {
        "schema_version": 1,
        "status": "UNKNOWN",
        "reason": reason,
        "provider": None,
        "profile": None,
        "owner_profile_id": owner_profile_id,
        "ats_profile_id": ats_profile_id,
        "requested_ats_provider": requested_ats_provider,
        "profile_scope": profile_scope,
        "document_sha256": document_sha256,
        "input_sha256_after": document_sha256,
        "document_unchanged": True,
        "read_only": True,
        "signals": [],
        "score": None,
        "score_kind": None,
        "score_label": None,
        "scoring_explanation": None,
        "limitations": list(LIMITATIONS) + list(extra_limitations),
    }


def _read_selected_document(store, output_dir, profile_id: str,
                            revision_id: object, resume_id: object) -> tuple[dict, bytes]:
    has_revision = revision_id is not None
    has_resume = resume_id is not None
    if has_revision == has_resume:
        _fail(
            "ATS_COMPATIBILITY_DOCUMENT_SELECTION_INVALID",
            "Select exactly one resume revision or base resume",
        )
    selector = revision_id if has_revision else resume_id
    if not _valid_text(selector, max_chars=128):
        _fail(
            "ATS_COMPATIBILITY_DOCUMENT_SELECTION_INVALID",
            "Select a valid resume document",
        )
    try:
        if has_revision:
            return read_library_document(store, output_dir, profile_id, selector)
        return read_resume(
            store,
            output_dir,
            profile_id,
            selector,
            document_kind="BASE_RESUME",
        )
    except NoResultFound:
        _fail(
            "ATS_COMPATIBILITY_DOCUMENT_NOT_FOUND",
            "Resume document was not found for this profile",
            404,
        )
    except UploadIntegrityError:
        _fail(
            "ATS_COMPATIBILITY_DOCUMENT_INTEGRITY_FAILED",
            "Stored resume bytes failed integrity verification",
            409,
        )


def evaluate_document_compatibility(
    store,
    output_dir,
    *,
    profile_id: object,
    revision_id: object = None,
    resume_id: object = None,
    ats_provider: object = None,
    ats_profile_id: object = None,
    as_of: object = None,
    application_id: object = None,
) -> dict:
    """Read one profile-owned resume and evaluate it without mutating state."""

    _require_owner_profile(store, profile_id)
    owner_profile_id = profile_id
    record, document_bytes = _read_selected_document(
        store,
        output_dir,
        owner_profile_id,
        revision_id,
        resume_id,
    )
    document_sha256 = hashlib.sha256(document_bytes).hexdigest()
    if record.get("sha256") != document_sha256:
        _fail(
            "ATS_COMPATIBILITY_DOCUMENT_INTEGRITY_FAILED",
            "Stored resume metadata does not match its verified bytes",
            409,
        )
    if ats_provider is not None and ats_profile_id is not None:
        _fail(
            "ATS_COMPATIBILITY_ATS_SELECTION_INVALID",
            "Choose either an ATS provider or an explicit compatibility profile",
        )
    if ats_provider is None and ats_profile_id is None:
        _fail(
            "ATS_COMPATIBILITY_ATS_SELECTION_REQUIRED",
            "Select an ATS provider or compatibility profile",
        )
    if as_of is None:
        as_of = datetime.now(timezone.utc).date().isoformat()
    requested_provider = None
    selected_profile_id: str | None = None
    profile_scope: str | None = None
    extra_limitations: tuple[str, ...] = ()
    provider_applicability = None
    applicability_authority = None
    if type(as_of) is not str or len(as_of) != 10:
        return _unknown_result(
            "EVALUATION_DATE_INVALID",
            document_sha256=document_sha256,
            owner_profile_id=owner_profile_id,
            ats_profile_id=None,
            requested_ats_provider=ats_provider if type(ats_provider) is str else None,
            profile_scope=None,
        )
    try:
        date.fromisoformat(as_of)
    except ValueError:
        return _unknown_result(
            "EVALUATION_DATE_INVALID",
            document_sha256=document_sha256,
            owner_profile_id=owner_profile_id,
            ats_profile_id=None,
            requested_ats_provider=ats_provider if type(ats_provider) is str else None,
            profile_scope=None,
        )
    checked_as_of = as_of

    if ats_profile_id is not None:
        selected_profile_id = _validate_profile_id(
            ats_profile_id,
            code="ATS_COMPATIBILITY_ATS_SELECTION_INVALID",
        )
        profile_scope = "EXPLICIT_PROFILE"
    else:
        if (type(ats_provider) is not str or not ats_provider
                or len(ats_provider) > 64 or ats_provider.strip() != ats_provider
                or any(ord(character) < 32 or ord(character) == 127
                       for character in ats_provider)):
            _fail(
                "ATS_COMPATIBILITY_ATS_SELECTION_INVALID",
                "Select a valid ATS provider",
            )
        requested_provider = ats_provider
        if ats_provider not in _PROVIDERS:
            return _unknown_result(
                "UNSUPPORTED_OR_UNKNOWN_ATS_PROVIDER",
                document_sha256=document_sha256,
                owner_profile_id=owner_profile_id,
                ats_profile_id=None,
                requested_ats_provider=requested_provider,
                profile_scope="UNKNOWN_PROVIDER",
                extra_limitations=(
                    "The selected ATS provider is not in the supported provider "
                    "catalog; no compatibility signals are reported.",
                ),
            )
        with store.engine.connect() as connection:
            provider_rows = list(connection.execute(
                select(ats_compatibility_profiles).where(
                    ats_compatibility_profiles.c.scope_key == requested_provider
                )
            ).mappings())
            if provider_rows:
                profile_scope = "PROVIDER_PROFILE"
                selected_profile_id = _choose_profile(provider_rows, checked_as_of)
            else:
                generic_rows = list(connection.execute(
                    select(ats_compatibility_profiles).where(
                        ats_compatibility_profiles.c.scope_key == "GENERIC",
                        ats_compatibility_profiles.c.provider.is_(None),
                    )
                ).mappings())
                profile_scope = "GENERIC_FALLBACK"
                selected_profile_id = (
                    _choose_profile(generic_rows, checked_as_of) or BUILTIN_PROFILE_ID
                )
                extra_limitations = (
                    "Vendor-specific resume profiles are moved to after 1.0. No "
                    "provider-scoped compatibility profile is registered for this "
                    "ATS provider; only generic compatibility with MJobs' own parser "
                    "is shown, and it does not predict how any employer or vendor "
                    "system reads a resume.",
                )

    if application_id is not None:
        try:
            resolution = resolve_application_employer_tenant_applicability(
                store,
                owner_profile_id,
                application_id,
            )
        except AtsApplicabilityError as error:
            _fail(error.code, str(error), error.status_code)
        provider_applicability = {
            "status": resolution["status"],
            "basis": resolution["basis"],
            "application_id": resolution["application_id"],
            "route_id": resolution["route_id"],
            "provider": resolution["provider"],
            "tenant_sha256": resolution["tenant_sha256"],
        }
        applicability_authority = ApplicationEmployerTenantApplicability(resolution)
        if resolution["status"] == "VERIFIED":
            extra_limitations += (
                "Provider applicability is limited to the verified persisted "
                "employer/tenant ATS route evidence for the selected application; "
                "provider-scoped rules remain UNKNOWN without verified provider "
                "rule evidence.",
            )
        else:
            extra_limitations += (
                "No verified employer/tenant ATS route evidence exists for the "
                "selected application; provider-specific applicability remains "
                "UNKNOWN and provider-scoped rules remain UNKNOWN.",
            )

    evaluation = evaluate_ats_resume_compatibility(
        document_bytes,
        record.get("format"),
        profile_id=selected_profile_id,
        registry_authority=AtsCompatibilityRegistry(store, verify_integrity=True),
        selected_document_sha256=record.get("sha256"),
        as_of=checked_as_of,
        applicability_authority=applicability_authority,
        requested_provider=requested_provider,
    )
    result = dict(evaluation)
    if provider_applicability is not None:
        if result.get("reason") == "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH":
            if profile_scope == "GENERIC_FALLBACK":
                extra_limitations += (
                    "The verified employer/tenant ATS provider for the selected "
                    "application does not match the selected ATS provider; no "
                    "provider-specific compatibility signals are reported.",
                )
            else:
                extra_limitations += (
                    "The verified employer/tenant ATS provider for the selected "
                    "application does not match the selected compatibility profile; "
                    "no provider-specific compatibility signals are reported.",
                )
        result["provider_applicability"] = provider_applicability
    input_sha256_after = result.get("input_sha256_after")
    document_unchanged = (
        result.get("document_sha256") == document_sha256
        and (input_sha256_after is None or input_sha256_after == document_sha256)
    )
    result["input_sha256_after"] = (
        input_sha256_after if input_sha256_after is not None else document_sha256
    )
    result["owner_profile_id"] = owner_profile_id
    result["ats_profile_id"] = selected_profile_id
    result["requested_ats_provider"] = requested_provider
    result["profile_scope"] = profile_scope
    result["document_unchanged"] = document_unchanged
    result["read_only"] = True
    result["limitations"] = list(LIMITATIONS) + list(extra_limitations)
    return result
