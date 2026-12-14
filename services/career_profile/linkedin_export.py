"""Bounded local parser and profile-scoped staging for user supplied LinkedIn exports.

No network or AI calls are made. Parsed claims remain pending until a separate
explicit review action saves an approved claim as a CareerFact.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, StringIO
import csv
import os
from pathlib import Path
import stat
import tempfile
import unicodedata
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import ProfileVersionConflict, identity, now
from services.documents.private_storage import (
    PrivateStorageError, require_private_file_descriptor,
)
from services.documents.uploads import (
    UploadIntegrityError, _read_original, _uploads_root,
)


MAX_IMPORT_BYTES = 10 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 100
MAX_MEMBER_BYTES = 2 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 20 * 1024 * 1024
MAX_ROWS_PER_SECTION = 200
MAX_CLAIMS = 500
MAX_FIELD_CHARS = 4_000
MAX_COLUMNS = 64


class LinkedInExportError(ValueError):
    """A safe, value-free LinkedIn import error."""

    def __init__(self, code: str, status_code: int = 422):
        self.code = code
        self.status_code = status_code
        super().__init__(code)


@dataclass(frozen=True)
class Claim:
    section: str
    source_file: str
    source_field: str
    source_row: int
    kind: str
    original_text: str


# Allowlisted fields keep contact data, account identifiers, URLs and unrelated
# archive content out of staged claims. Every accepted value remains verbatim.
SECTIONS: dict[str, tuple[str, dict[str, str]]] = {
    "profile.csv": ("profile", {
        "headline": "summary", "summary": "summary",
    }),
    "positions.csv": ("positions", {
        "position name": "experience", "title": "experience",
        "company name": "experience", "location": "experience",
        "description": "experience", "started on": "experience",
        "finished on": "experience", "start date": "experience",
        "end date": "experience",
    }),
    "education.csv": ("education", {
        "school name": "education", "degree name": "education",
        "field of study": "education", "start date": "education",
        "end date": "education", "notes": "education",
    }),
    "skills.csv": ("skills", {"name": "skill", "skill name": "skill"}),
    "certifications.csv": ("certifications", {
        "name": "certification", "authority": "certification",
        "started on": "certification", "finished on": "certification",
        "issue date": "certification", "expiration date": "certification",
    }),
    "projects.csv": ("projects", {
        "title": "project", "description": "project", "start date": "project",
        "end date": "project",
    }),
    "volunteer experience.csv": ("volunteer experience", {
        "role": "experience", "organization": "experience", "cause": "experience",
        "description": "experience", "start date": "experience", "end date": "experience",
    }),
    "publications.csv": ("publications", {
        "name": "accomplishment", "publisher": "accomplishment",
        "description": "accomplishment", "published on": "accomplishment",
    }),
}


def _safe_member(info) -> None:
    name = info.filename
    normalized = name.replace("\\", "/")
    parts = normalized.split("/")
    if info.is_dir() and parts[-1] == "":
        parts.pop()
    mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    if (not name or name.startswith("/") or "\\" in name or
            any(part in ("", ".", "..") for part in parts) or
            ":" in name or
            (file_type and file_type not in (stat.S_IFREG, stat.S_IFDIR)) or
            (info.is_dir() != (file_type == stat.S_IFDIR) if file_type else False) or
            stat.S_ISLNK(mode) or info.flag_bits & 1):
        raise LinkedInExportError("INVALID_ARCHIVE_MEMBER")


def _decode_csv(data: bytes) -> tuple[list[str], list[list[str]]]:
    try:
        text = data.decode("utf-8-sig", errors="strict")
        reader = csv.reader(StringIO(text, newline=""), strict=True)
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error):
        raise LinkedInExportError("INVALID_CSV") from None
    if not rows:
        raise LinkedInExportError("EMPTY_CSV")
    headers = [header.strip() for header in rows[0]]
    normalized = [header.casefold() for header in headers]
    if (not headers or len(headers) > MAX_COLUMNS or any(not value for value in normalized)
            or len(set(normalized)) != len(normalized)):
        raise LinkedInExportError("INVALID_CSV_HEADER")
    if len(rows) - 1 > MAX_ROWS_PER_SECTION:
        raise LinkedInExportError("TOO_MANY_ROWS", 413)
    body = []
    for row in rows[1:]:
        if len(row) != len(headers):
            raise LinkedInExportError("INVALID_CSV_ROW")
        body.append(row)
    return headers, body


def parse_linkedin_export(raw: bytes) -> list[Claim]:
    """Parse only bounded, known LinkedIn CSV sections from a ZIP export."""
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_IMPORT_BYTES:
        raise LinkedInExportError("IMPORT_TOO_LARGE_OR_EMPTY", 413)
    try:
        archive = ZipFile(BytesIO(raw))
    except (BadZipFile, OSError):
        raise LinkedInExportError("INVALID_ZIP") from None
    with archive:
        members = archive.infolist()
        if not members or len(members) > MAX_ARCHIVE_MEMBERS:
            raise LinkedInExportError("ARCHIVE_LIMIT_EXCEEDED", 413)
        names: set[str] = set()
        supported: dict[str, object] = {}
        total = 0
        for info in members:
            _safe_member(info)
            if info.filename in names:
                raise LinkedInExportError("DUPLICATE_ARCHIVE_MEMBER")
            names.add(info.filename)
            if info.is_dir():
                continue
            if info.file_size > MAX_MEMBER_BYTES:
                raise LinkedInExportError("ARCHIVE_LIMIT_EXCEEDED", 413)
            total += info.file_size
            if total > MAX_TOTAL_UNCOMPRESSED:
                raise LinkedInExportError("ARCHIVE_LIMIT_EXCEEDED", 413)
            if info.file_size and (not info.compress_size or info.file_size > info.compress_size * 200):
                raise LinkedInExportError("ARCHIVE_LIMIT_EXCEEDED", 413)
            basename = info.filename.rsplit("/", 1)[-1].casefold()
            if basename in SECTIONS:
                if "/" in info.filename or basename in supported:
                    raise LinkedInExportError("DUPLICATE_OR_NESTED_SECTION")
                supported[basename] = info
        if not supported:
            raise LinkedInExportError("NO_SUPPORTED_SECTIONS")

        claims: list[Claim] = []
        for filename, info in supported.items():
            section, fields = SECTIONS[filename]
            try:
                content = archive.read(info)
            except (BadZipFile, OSError, RuntimeError):
                raise LinkedInExportError("INVALID_ARCHIVE_MEMBER") from None
            headers, rows = _decode_csv(content)
            for row_index, values in enumerate(rows, start=2):
                for header, value in zip(headers, values):
                    kind = fields.get(header.strip().casefold())
                    text = value.strip()
                    if kind is None or not text:
                        continue
                    if len(text) > MAX_FIELD_CHARS:
                        raise LinkedInExportError("CLAIM_TOO_LARGE", 413)
                    if any(unicodedata.category(ch) == "Cc" and ch not in "\n\r\t" for ch in text):
                        raise LinkedInExportError("INVALID_CLAIM_TEXT")
                    claims.append(Claim(section, filename, header, row_index, kind, text))
                    if len(claims) > MAX_CLAIMS:
                        raise LinkedInExportError("TOO_MANY_CLAIMS", 413)
        if not claims:
            raise LinkedInExportError("NO_SUPPORTED_CLAIMS")
        return claims


def _validate_filename(filename: str) -> str:
    if (not isinstance(filename, str) or not 1 <= len(filename) <= 200 or
            filename != filename.strip() or not filename.lower().endswith(".zip") or
            any(ch in filename for ch in "/\\:") or
            any(unicodedata.category(ch).startswith("C") for ch in filename)):
        raise LinkedInExportError("INVALID_FILENAME")
    return filename


def _write_private(uploads: Path, path: Path, raw: bytes) -> bool:
    staged: Path | None = None
    linked = False
    complete = False
    try:
        with tempfile.NamedTemporaryFile(dir=uploads, prefix=".linkedin-", delete=False) as handle:
            staged = Path(handle.name)
            if os.name == "nt":
                try:
                    require_private_file_descriptor(handle.fileno())
                except PrivateStorageError:
                    raise UploadIntegrityError("Uploaded export storage is not private") from None
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(staged, path)
        except FileExistsError:
            _read_original(uploads, path.name, len(raw), sha256(raw).hexdigest())
            complete = True
            return False
        else:
            linked = True
            os.chmod(path, 0o600)
            complete = True
            return True
    except OSError as error:
        if linked:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise UploadIntegrityError("Uploaded export storage path is unavailable or unsafe") from error
    finally:
        if staged is not None:
            try:
                staged.unlink(missing_ok=True)
            except OSError as error:
                if complete:
                    raise UploadIntegrityError("Uploaded export storage path is unavailable or unsafe") from error


def import_linkedin_export(store, output_dir: str | Path, profile_id: str,
                           filename: str, raw: bytes) -> dict:
    """Store an exact private source and idempotently stage its pending claims.

    Claim rows intentionally carry no profile_id. Every ownership check joins
    through their import parent, which is itself profile-scoped.
    """
    filename = _validate_filename(filename)
    claims = parse_linkedin_export(raw)
    store.profile(profile_id)
    digest = sha256(raw).hexdigest()
    import_id = identity("linkedin-profile-import", profile_id, digest)
    uploads = _uploads_root(output_dir, create=True)
    storage_key = f"{import_id}.zip"
    created_file = _write_private(uploads, uploads / storage_key, raw)
    stamp = now()
    try:
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == profile_id).with_for_update()).one()
            existing = connection.execute(select(m.linkedin_profile_imports).where(
                m.linkedin_profile_imports.c.profile_id == profile_id,
                m.linkedin_profile_imports.c.sha256 == digest)).mappings().one_or_none()
            if existing:
                if existing["id"] != import_id or existing["storage_key"] != storage_key:
                    raise LinkedInExportError("IMPORT_IDENTITY_CONFLICT", 409)
            else:
                connection.execute(m.linkedin_profile_imports.insert().values(
                    id=import_id, profile_id=profile_id, filename=filename,
                    size_bytes=len(raw), sha256=digest, storage_key=storage_key, created_at=stamp))
                connection.execute(m.linkedin_profile_import_claims.insert(), [
                    dict(id=identity("linkedin-import-claim", import_id, claim.source_file,
                                     claim.source_row, claim.source_field),
                         import_id=import_id, section=claim.section,
                         source_file=claim.source_file, source_field=claim.source_field,
                         source_row=claim.source_row, kind=claim.kind,
                         original_text=claim.original_text, reviewed_text=None,
                         state="PENDING", fact_id=None, created_at=stamp, reviewed_at=None)
                    for claim in claims])
            import_record = dict(connection.execute(select(m.linkedin_profile_imports).where(
                m.linkedin_profile_imports.c.id == import_id,
                m.linkedin_profile_imports.c.profile_id == profile_id)).mappings().one())
            import_record.pop("storage_key", None)
            staged = connection.execute(select(m.linkedin_profile_import_claims).where(
                m.linkedin_profile_import_claims.c.import_id == import_id).order_by(
                    m.linkedin_profile_import_claims.c.source_file,
                    m.linkedin_profile_import_claims.c.source_row,
                    m.linkedin_profile_import_claims.c.source_field)).mappings().all()
    except Exception:
        if created_file:
            try:
                _read_original(uploads, storage_key, len(raw), digest)
                (uploads / storage_key).unlink(missing_ok=True)
            except (OSError, UploadIntegrityError):
                pass
        raise
    claim_rows = []
    for claim in staged:
        row = dict(claim)
        row["text_sha256"] = sha256((row["reviewed_text"] or row["original_text"]).encode("utf-8")).hexdigest()
        claim_rows.append(row)
    return {"import": import_record, "claims": claim_rows}


def read_linkedin_import(store, output_dir: str | Path, profile_id: str, import_id: str) -> dict:
    store.profile(profile_id)
    with store.engine.connect() as connection:
        record = connection.execute(select(m.linkedin_profile_imports).where(
            m.linkedin_profile_imports.c.id == import_id,
            m.linkedin_profile_imports.c.profile_id == profile_id)).mappings().one_or_none()
        if record is None:
            raise LinkedInExportError("IMPORT_NOT_FOUND", 404)
        item = dict(record)
        original = _read_original(_uploads_root(output_dir, create=False), item["storage_key"],
                                  item["size_bytes"], item["sha256"])
        if len(original) != item["size_bytes"]:
            raise UploadIntegrityError("Uploaded export size changed")
        item.pop("storage_key", None)
        claims = connection.execute(select(m.linkedin_profile_import_claims).where(
            m.linkedin_profile_import_claims.c.import_id == import_id).order_by(
                m.linkedin_profile_import_claims.c.source_file,
                m.linkedin_profile_import_claims.c.source_row,
                m.linkedin_profile_import_claims.c.source_field)).mappings().all()
        item["claims"] = []
        for claim in claims:
            row = dict(claim)
            row["text_sha256"] = sha256((row["reviewed_text"] or row["original_text"]).encode("utf-8")).hexdigest()
            item["claims"].append(row)
        return item


def list_linkedin_imports(store, profile_id: str) -> list[dict]:
    store.profile(profile_id)
    with store.engine.connect() as connection:
        imports = connection.execute(select(m.linkedin_profile_imports).where(
            m.linkedin_profile_imports.c.profile_id == profile_id).order_by(
                m.linkedin_profile_imports.c.created_at.desc()).limit(100)).mappings().all()
        return [{key: value for key, value in dict(record).items() if key != "storage_key"}
                for record in imports]


def _expected_approved_fact_version(store, connection, profile_id: str,
                                   base_version: str, fact: dict) -> str | None:
    """Recreate the immutable profile version produced by this exact fact write."""
    exists = connection.execute(select(m.profile_versions.c.id).where(
        m.profile_versions.c.profile_id == profile_id,
        m.profile_versions.c.version == base_version)).first()
    if exists is None:
        return None
    profile = store.profile(profile_id, version=base_version, connection=connection)
    if any(row.get("fact_id", row.get("id")) == fact["id"] for row in profile.get("facts", [])):
        return None
    profile["facts"] = [*profile.get("facts", []), fact]
    return identity(profile)


def _saved_fact_status(connection, profile_id: str, fact_id: str, text: str,
                       source: str, kind: str, expected_fact_version: str | None) -> str:
    rows = connection.execute(select(m.facts).where(
        m.facts.c.profile_id == profile_id, m.facts.c.fact_id == fact_id)).mappings().all()
    if not rows:
        return "MISSING"
    if expected_fact_version is not None and any(row["version"] == expected_fact_version
           and row["text"] == text and row["source"] == source and row["kind"] == kind
           and row["verified"] is True and row["user_approved"] is True for row in rows):
        return "EXACT"
    return "CONFLICT"


def _saved_fact_has_exact_history(connection, profile_id: str, fact_id: str, text: str,
                                  source: str, kind: str) -> bool:
    """An approved receipt remains valid when a later profile version edits its fact."""
    return connection.execute(select(m.facts.c.id).where(
        m.facts.c.profile_id == profile_id, m.facts.c.fact_id == fact_id,
        m.facts.c.text == text, m.facts.c.source == source, m.facts.c.kind == kind,
        m.facts.c.verified.is_(True), m.facts.c.user_approved.is_(True),
    ).limit(1)).first() is not None


def _finish_approval(store, import_id: str, claim_id: str, decision_token: str,
                     expected_profile_version: str, fact_id: str) -> dict:
    with store.engine.begin() as connection:
        result = connection.execute(update(m.linkedin_profile_import_claims).where(
            m.linkedin_profile_import_claims.c.id == claim_id,
            m.linkedin_profile_import_claims.c.import_id == import_id,
            m.linkedin_profile_import_claims.c.state == "APPROVING",
            m.linkedin_profile_import_claims.c.decision_token == decision_token,
            m.linkedin_profile_import_claims.c.expected_profile_version == expected_profile_version,
            m.linkedin_profile_import_claims.c.fact_id == fact_id).values(
                state="APPROVED", reviewed_at=now()))
        if result.rowcount == 1:
            return {"claim_id": claim_id, "state": "APPROVED", "fact_id": fact_id}
        existing = connection.execute(select(m.linkedin_profile_import_claims).where(
            m.linkedin_profile_import_claims.c.id == claim_id,
            m.linkedin_profile_import_claims.c.import_id == import_id)).mappings().one_or_none()
        if existing and existing["state"] == "APPROVED" and existing["fact_id"] == fact_id:
            return {"claim_id": claim_id, "state": "APPROVED", "fact_id": fact_id}
    raise LinkedInExportError("APPROVAL_RECEIPT_CONFLICT", 409)


def _append_approved_fact(store, profile: dict, fact: dict) -> None:
    facts = list(profile.get("facts", []))
    facts.append(fact)
    if len(facts) > 200:
        raise LinkedInExportError("PROFILE_FACT_LIMIT", 409)
    profile["facts"] = facts
    try:
        store.save_profile(profile, expected_version=profile.get("version"),
                           require_expected_version=True)
    except ProfileVersionConflict:
        raise LinkedInExportError("PROFILE_VERSION_CHANGED", 409) from None


def _confirm_approval_retry(store, profile_id: str, import_id: str, claim_id: str,
                            claim: dict, fact_id: str, source_text: str, source: str,
                            expected_sha256: str, decision_token: str,
                            expected_current_profile_version: str) -> dict:
    """Rebind only a user-confirmed stale intent while the current profile is locked."""
    prior_version = claim["expected_profile_version"]
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        version = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == profile_id).with_for_update()).scalar_one_or_none()
        if version is None:
            raise LinkedInExportError("PROFILE_NOT_FOUND", 404)
        if version != expected_current_profile_version:
            raise LinkedInExportError("PROFILE_VERSION_CHANGED", 409)

        current = connection.execute(select(
            m.linkedin_profile_import_claims,
            m.linkedin_profile_imports.c.profile_id,
        ).join(m.linkedin_profile_imports,
            m.linkedin_profile_imports.c.id == m.linkedin_profile_import_claims.c.import_id
        ).where(
            m.linkedin_profile_imports.c.profile_id == profile_id,
            m.linkedin_profile_imports.c.id == import_id,
            m.linkedin_profile_import_claims.c.id == claim_id,
        )).mappings().one_or_none()
        if current is None:
            raise LinkedInExportError("CLAIM_NOT_FOUND", 404)
        current_text = current["reviewed_text"] or current["original_text"]
        if (current["state"] != "APPROVING"
                or current["decision_token"] != decision_token
                or current["fact_id"] != fact_id
                or current["original_text"] != claim["original_text"]
                or current["reviewed_text"] != claim["reviewed_text"]
                or current["expected_profile_version"] not in {prior_version, version}
                or current_text != source_text
                or sha256(current_text.encode("utf-8")).hexdigest() != expected_sha256):
            raise LinkedInExportError("APPROVAL_INTENT_CONFLICT", 409)

        expected_fact_version = _expected_approved_fact_version(
            store, connection, profile_id, current["expected_profile_version"],
            {"id": fact_id, "kind": claim["kind"], "text": source_text,
             "source": source, "verified": True, "user_approved": True, "confidence": 100},
        )
        fact_status = _saved_fact_status(
            connection, profile_id, fact_id, source_text, source, claim["kind"],
            expected_fact_version,
        )
        if fact_status == "CONFLICT":
            raise LinkedInExportError("FACT_IDENTITY_CONFLICT", 409)
        if fact_status == "EXACT":
            return {
                "state": "SAVED",
                "expected_profile_version": current["expected_profile_version"],
            }

        profile = store.profile(profile_id, connection=connection)
        if len(profile.get("facts", [])) >= 200 and not any(
                row.get("fact_id") == fact_id for row in profile.get("facts", [])):
            raise LinkedInExportError("PROFILE_FACT_LIMIT", 409)

        if current["expected_profile_version"] != version:
            rebound = connection.execute(update(m.linkedin_profile_import_claims).where(
                m.linkedin_profile_import_claims.c.id == claim_id,
                m.linkedin_profile_import_claims.c.import_id == import_id,
                m.linkedin_profile_import_claims.c.state == "APPROVING",
                m.linkedin_profile_import_claims.c.original_text == claim["original_text"],
                m.linkedin_profile_import_claims.c.reviewed_text == source_text,
                m.linkedin_profile_import_claims.c.fact_id == fact_id,
                m.linkedin_profile_import_claims.c.decision_token == decision_token,
                m.linkedin_profile_import_claims.c.expected_profile_version == prior_version,
            ).values(expected_profile_version=version))
            if rebound.rowcount != 1:
                raise LinkedInExportError("APPROVAL_RETRY_CONFLICT", 409)

    return {"state": "RETRY", "expected_profile_version": version}


def review_linkedin_claim(store, profile_id: str, import_id: str, claim_id: str, *,
                          decision: str, expected_sha256: str, edited_text: str | None = None,
                          confirm_retry: bool = False,
                          retry_decision_token: str | None = None,
                          expected_current_profile_version: str | None = None) -> dict:
    if decision not in {"APPROVE", "REJECT", "EDIT"} or (edited_text is not None and
            (not isinstance(edited_text, str) or not edited_text.strip() or len(edited_text) > MAX_FIELD_CHARS)):
        raise LinkedInExportError("INVALID_REVIEW")
    retry_fields_present = (confirm_retry or retry_decision_token is not None
                            or expected_current_profile_version is not None)
    if retry_fields_present and (decision != "APPROVE" or confirm_retry is not True
            or not retry_decision_token or not expected_current_profile_version):
        raise LinkedInExportError("APPROVAL_RETRY_CONFIRMATION_INVALID")
    with store.engine.connect() as connection:
        claim = connection.execute(select(m.linkedin_profile_import_claims,
            m.linkedin_profile_imports.c.profile_id, m.linkedin_profile_imports.c.sha256.label("import_sha256"),
            m.linkedin_profile_imports.c.filename).join(m.linkedin_profile_imports,
            m.linkedin_profile_imports.c.id == m.linkedin_profile_import_claims.c.import_id).where(
                m.linkedin_profile_imports.c.profile_id == profile_id,
                m.linkedin_profile_imports.c.id == import_id,
                m.linkedin_profile_import_claims.c.id == claim_id)).mappings().one_or_none()
    if claim is None:
        raise LinkedInExportError("CLAIM_NOT_FOUND", 404)
    current_text = claim["reviewed_text"] or claim["original_text"]
    if expected_sha256 != sha256(current_text.encode("utf-8")).hexdigest():
        raise LinkedInExportError("CLAIM_CONTENT_CHANGED", 409)
    if retry_fields_present and claim["state"] != "APPROVING":
        raise LinkedInExportError("APPROVAL_RETRY_STATE_INVALID", 409)
    if decision == "EDIT":
        if claim["state"] != "PENDING":
            raise LinkedInExportError("CLAIM_ALREADY_REVIEWED", 409)
        if edited_text is None:
            raise LinkedInExportError("EDITED_TEXT_REQUIRED")
        with store.engine.begin() as connection:
            result = connection.execute(update(m.linkedin_profile_import_claims).where(
                m.linkedin_profile_import_claims.c.id == claim_id,
                m.linkedin_profile_import_claims.c.import_id == import_id,
                m.linkedin_profile_import_claims.c.state == "PENDING",
                m.linkedin_profile_import_claims.c.original_text == claim["original_text"],
                m.linkedin_profile_import_claims.c.reviewed_text.is_not_distinct_from(claim["reviewed_text"])).values(
                    reviewed_text=edited_text.strip()))
        if result.rowcount != 1:
            raise LinkedInExportError("CLAIM_CONTENT_CHANGED", 409)
        return {"claim_id": claim_id, "state": "PENDING",
                "text_sha256": sha256(edited_text.strip().encode("utf-8")).hexdigest()}
    if decision == "REJECT":
        if claim["state"] != "PENDING":
            raise LinkedInExportError("CLAIM_ALREADY_REVIEWED", 409)
        with store.engine.begin() as connection:
            result = connection.execute(update(m.linkedin_profile_import_claims).where(
                m.linkedin_profile_import_claims.c.id == claim_id,
                m.linkedin_profile_import_claims.c.import_id == import_id,
                m.linkedin_profile_import_claims.c.state == "PENDING",
                m.linkedin_profile_import_claims.c.original_text == claim["original_text"],
                m.linkedin_profile_import_claims.c.reviewed_text.is_not_distinct_from(claim["reviewed_text"])).values(
                    reviewed_text=edited_text, state="REJECTED", reviewed_at=now()))
        if result.rowcount != 1:
            raise LinkedInExportError("CLAIM_CONTENT_CHANGED", 409)
        return {"claim_id": claim_id, "state": "REJECTED"}

    if claim["state"] == "REJECTED":
        raise LinkedInExportError("CLAIM_ALREADY_REVIEWED", 409)
    fact_id = identity("linkedin-profile-fact", import_id, claim_id)
    source_text = current_text if edited_text is None else edited_text.strip()
    source = (f"LinkedIn export {claim['filename']} · {claim['source_file']} row "
              f"{claim['source_row']} field {claim['source_field']} · SHA-256 {claim['import_sha256']}")
    if claim["state"] == "APPROVED":
        if claim["fact_id"] != fact_id:
            raise LinkedInExportError("FACT_IDENTITY_CONFLICT", 409)
        with store.engine.connect() as connection:
            if not _saved_fact_has_exact_history(connection, profile_id, fact_id, source_text,
                                                 source, claim["kind"]):
                raise LinkedInExportError("APPROVAL_RECEIPT_INVALID", 409)
        return {"claim_id": claim_id, "state": "APPROVED", "fact_id": fact_id}

    fact = {"id": fact_id, "kind": claim["kind"], "text": source_text,
            "source": source, "verified": True, "user_approved": True, "confidence": 100}

    if claim["state"] == "PENDING":
        profile = store.profile(profile_id)
        if len(profile.get("facts", [])) >= 200 and not any(
                row.get("fact_id") == fact_id for row in profile.get("facts", [])):
            raise LinkedInExportError("PROFILE_FACT_LIMIT", 409)
        decision_token = identity("linkedin-claim-approval", profile_id, import_id, claim_id,
                                  claim["original_text"], claim["reviewed_text"],
                                  expected_sha256, profile["version"])
        with store.engine.begin() as connection:
            claimed = connection.execute(update(m.linkedin_profile_import_claims).where(
                m.linkedin_profile_import_claims.c.id == claim_id,
                m.linkedin_profile_import_claims.c.import_id == import_id,
                m.linkedin_profile_import_claims.c.state == "PENDING",
                m.linkedin_profile_import_claims.c.original_text == claim["original_text"],
                m.linkedin_profile_import_claims.c.reviewed_text.is_not_distinct_from(claim["reviewed_text"]),
                m.linkedin_profile_import_claims.c.fact_id.is_(None),
                m.linkedin_profile_import_claims.c.decision_token.is_(None),
                m.linkedin_profile_import_claims.c.expected_profile_version.is_(None)).values(
                    state="APPROVING", reviewed_text=source_text, fact_id=fact_id,
                    decision_token=decision_token, expected_profile_version=profile["version"]))
        if claimed.rowcount != 1:
            raise LinkedInExportError("CLAIM_CONTENT_CHANGED", 409)
        claim = dict(claim, state="APPROVING", reviewed_text=source_text,
                     fact_id=fact_id, decision_token=decision_token,
                     expected_profile_version=profile["version"])
    elif claim["state"] == "APPROVING":
        if claim["fact_id"] != fact_id or claim["reviewed_text"] != source_text:
            raise LinkedInExportError("APPROVAL_INTENT_CONFLICT", 409)
        decision_token = claim["decision_token"]
        if not decision_token or not claim["expected_profile_version"]:
            raise LinkedInExportError("APPROVAL_INTENT_INVALID", 409)
        if retry_fields_present:
            if decision_token != retry_decision_token:
                raise LinkedInExportError("APPROVAL_INTENT_CONFLICT", 409)
            retry = _confirm_approval_retry(
                store, profile_id, import_id, claim_id, claim, fact_id,
                source_text, source, expected_sha256, decision_token,
                expected_current_profile_version,
            )
            if retry["state"] == "SAVED":
                return _finish_approval(
                    store, import_id, claim_id, decision_token,
                    retry["expected_profile_version"], fact_id,
                )
            claim = dict(claim, expected_profile_version=retry["expected_profile_version"])
    else:
        raise LinkedInExportError("CLAIM_STATE_INVALID", 409)

    # First prove a prior attempt committed the exact approved fact. This is
    # read-only recovery after a crash between profile save and receipt write.
    with store.engine.connect() as connection:
        expected_fact_version = _expected_approved_fact_version(
            store, connection, profile_id, claim["expected_profile_version"], fact,
        )
        saved = _saved_fact_status(connection, profile_id, fact_id, source_text, source,
                                   claim["kind"], expected_fact_version)
    if saved == "CONFLICT":
        raise LinkedInExportError("FACT_IDENTITY_CONFLICT", 409)
    if saved == "EXACT":
        return _finish_approval(store, import_id, claim_id, decision_token,
                                claim["expected_profile_version"], fact_id)

    profile = store.profile(profile_id)
    expected_version = claim["expected_profile_version"]
    if profile["version"] != expected_version:
        raise LinkedInExportError("PROFILE_VERSION_CHANGED", 409)
    try:
        _append_approved_fact(store, profile, fact)
    except LinkedInExportError as error:
        if error.code != "PROFILE_VERSION_CHANGED":
            raise
        with store.engine.connect() as connection:
            expected_fact_version = _expected_approved_fact_version(
                store, connection, profile_id, expected_version, fact,
            )
            saved = _saved_fact_status(connection, profile_id, fact_id, source_text, source,
                                       claim["kind"], expected_fact_version)
        if saved == "CONFLICT":
            raise LinkedInExportError("FACT_IDENTITY_CONFLICT", 409) from None
        if saved == "EXACT":
            return _finish_approval(store, import_id, claim_id, decision_token,
                                    expected_version, fact_id)
        raise
    with store.engine.connect() as connection:
        expected_fact_version = _expected_approved_fact_version(
            store, connection, profile_id, expected_version, fact,
        )
        committed = _saved_fact_status(connection, profile_id, fact_id, source_text, source,
                                       claim["kind"], expected_fact_version)
    if committed == "CONFLICT":
        raise LinkedInExportError("FACT_IDENTITY_CONFLICT", 409)
    if committed != "EXACT":
        raise LinkedInExportError("APPROVED_FACT_NOT_CONFIRMED", 409)
    return _finish_approval(store, import_id, claim_id, decision_token,
                            expected_version, fact_id)
