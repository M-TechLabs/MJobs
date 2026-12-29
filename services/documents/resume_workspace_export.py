"""Save explicitly reviewed, immutable resume workspace render snapshots."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from sqlalchemy import select

from packages.domain.filesystem_bounds import (
    FilesystemOperationTimeout,
    bounded_filesystem_call,
)
from packages.persistence.resume_workspace import resume_workspace_revisions
from services.documents.language import set_docx_run_language, set_pdf_document_language
from services.documents.resume_templates import list_resume_templates
from services.documents.resume_workspace import (
    ResumeWorkspaceError,
    _scope_lock,
    _scope_snapshot,
    _validated_sections,
    explicit_workspace_language_metadata,
    list_resume_workspace_revisions,
    with_workspace_language_metadata,
    workspace_language_metadata,
)
from services.documents.resume_workspace_preview import build_resume_workspace_draft_preview
from services.documents.tailor import target_fingerprint


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
EXPORT_FILESYSTEM_TIMEOUT_SECONDS = 10.0


def _conflict(code: str, message: str):
    raise ResumeWorkspaceError(code, message)


def save_reviewed_resume_workspace_export(store, *, profile_id: str, job_id: str,
                                          expected_version: int | None,
                                          profile_version: str, job_fingerprint: str,
                                          template_id: str, sections: list[dict],
                                          preview_fingerprint: str, reviewed: bool,
                                          request_id: str,
                                          source_language: str | None = None,
                                          document_language: str | None = None) -> dict:
    """Re-render and append one reviewed revision; exact retries return the same row."""
    if reviewed is not True:
        raise ResumeWorkspaceError("RESUME_WORKSPACE_REVIEW_REQUIRED",
                                   "Review the current preview before saving.")
    if (type(request_id) is not str or not request_id.strip() or
            request_id != request_id.strip() or len(request_id) > 128):
        raise ResumeWorkspaceError("RESUME_WORKSPACE_INVALID", "A stable request identifier is required.")
    if type(preview_fingerprint) is not str or not _SHA256.fullmatch(preview_fingerprint):
        raise ResumeWorkspaceError("RESUME_WORKSPACE_PREVIEW_STALE",
                                   "Refresh and review the current workspace preview before saving.")
    language_metadata = explicit_workspace_language_metadata(
        source_language, document_language,
    )

    catalog = {row["template_id"]: row for row in list_resume_templates()}
    template = catalog.get(template_id)
    if template is None:
        raise ResumeWorkspaceError("RESUME_WORKSPACE_INVALID", "The selected template is unavailable.")
    payload = {
        "expected_version": expected_version,
        "profile_version": profile_version,
        "job_fingerprint": job_fingerprint,
        "template_id": template_id,
        "sections": sections,
        "preview_fingerprint": preview_fingerprint,
    }
    if language_metadata:
        payload["language"] = language_metadata
    payload_fingerprint = hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()

    # Exact idempotent retries return their original revision even if the live
    # profile/job has moved on. Reusing an ID with changed content fails before
    # rendering the changed content.
    with store.engine.connect() as connection:
        existing = connection.execute(
            select(resume_workspace_revisions)
            .where(resume_workspace_revisions.c.profile_id == profile_id,
                   resume_workspace_revisions.c.job_id == job_id,
                   resume_workspace_revisions.c.request_id == request_id)
        ).mappings().one_or_none()
    if existing is not None:
        if existing["payload_fingerprint"] != payload_fingerprint:
            _conflict("RESUME_WORKSPACE_REQUEST_CONFLICT",
                      "This request identifier was already used for a different reviewed layout.")
        result = with_workspace_language_metadata(dict(existing))
        result["replayed"] = True
        return result

    preview = build_resume_workspace_draft_preview(
        store, profile_id, job_id,
        template_id=template_id,
        sections=sections,
        expected_profile_version=profile_version,
        expected_job_fingerprint=job_fingerprint,
        expected_template_version=template["version"],
        source_language=source_language,
        document_language=document_language,
    )
    if preview["preview_fingerprint"] != preview_fingerprint:
        raise ResumeWorkspaceError("RESUME_WORKSPACE_PREVIEW_STALE",
                                   "The reviewed preview no longer matches current approved facts or job data.")

    try:
        with store.engine.begin() as connection:
            _scope_lock(connection, profile_id, job_id)
            profile, job = _scope_snapshot(connection, store, profile_id, job_id)
            if profile.get("version") != profile_version or target_fingerprint(job) != job_fingerprint:
                _conflict("RESUME_WORKSPACE_STALE_CONTEXT",
                          "Profile or job data changed after preview; reload and preview again.")
            normalized_sections = _validated_sections(preview["sections"], profile)
            existing = connection.execute(
                select(resume_workspace_revisions)
                .where(resume_workspace_revisions.c.profile_id == profile_id,
                       resume_workspace_revisions.c.job_id == job_id,
                       resume_workspace_revisions.c.request_id == request_id)
                .with_for_update()
            ).mappings().one_or_none()
            if existing is not None:
                if existing["payload_fingerprint"] != payload_fingerprint:
                    _conflict("RESUME_WORKSPACE_REQUEST_CONFLICT",
                              "This request identifier was already used for a different reviewed layout.")
                result = with_workspace_language_metadata(dict(existing))
                result["replayed"] = True
                return result

            latest = connection.execute(
                select(resume_workspace_revisions.c.version)
                .where(resume_workspace_revisions.c.profile_id == profile_id,
                       resume_workspace_revisions.c.job_id == job_id)
                .order_by(resume_workspace_revisions.c.version.desc())
                .limit(1).with_for_update()
            ).first()
            current_version = latest[0] if latest else 0
            if current_version != (expected_version or 0):
                _conflict("RESUME_WORKSPACE_STALE_VERSION",
                          "The workspace version changed; reload before saving.")

            row_id = uuid4().hex
            connection.execute(resume_workspace_revisions.insert().values(
                id=row_id,
                profile_id=profile_id,
                job_id=job_id,
                version=current_version + 1,
                profile_version=profile_version,
                job_fingerprint=job_fingerprint,
                template_id=template_id,
                sections=normalized_sections,
                preview_fingerprint=preview_fingerprint,
                rendered_text=preview["rendered_text"],
                source_refs=preview["source_refs"],
                request_id=request_id,
                payload_fingerprint=payload_fingerprint,
                created_at=datetime.now(timezone.utc),
            ))
            saved = connection.execute(
                select(resume_workspace_revisions)
                .where(resume_workspace_revisions.c.id == row_id)
            ).mappings().one()
            result = with_workspace_language_metadata(dict(saved))
            result["replayed"] = False
            return result
    except ResumeWorkspaceError:
        raise
    except Exception as error:
        raise ResumeWorkspaceError("RESUME_WORKSPACE_INVALID",
                                   "The reviewed workspace could not be saved.") from error


def read_reviewed_resume_workspace_export(store, profile_id: str, job_id: str,
                                          version: int) -> str:
    """Return only a stored immutable text export for the exact scoped revision."""
    rows = list_resume_workspace_revisions(store, profile_id, job_id)
    row = next((item for item in rows if item.get("version") == version), None)
    if row is None or not isinstance(row.get("rendered_text"), str):
        raise ResumeWorkspaceError("RESUME_WORKSPACE_NOT_FOUND",
                                   "The reviewed text export is unavailable.")
    try:
        profile = store.profile(profile_id)
    except Exception:
        raise ResumeWorkspaceError("RESUME_WORKSPACE_NOT_FOUND",
                                   "The reviewed text export is unavailable.") from None
    from services.documents.avoid_list import validate_content
    validate_content(row["rendered_text"], profile.get("preferences"), "resume")
    return row["rendered_text"]


def render_reviewed_resume_workspace_export(store, profile_id: str, job_id: str,
                                             version: int, format: str) -> bytes:
    """Render the immutable saved text into a supported format and read it back."""
    if format not in {"docx", "pdf", "txt"}:
        raise ResumeWorkspaceError("RESUME_WORKSPACE_INVALID", "The requested export format is unsupported.")
    text = read_reviewed_resume_workspace_export(store, profile_id, job_id, version)
    paragraphs = text.splitlines()
    if not paragraphs or "\n".join(paragraphs) != text:
        raise ResumeWorkspaceError("RESUME_WORKSPACE_INVALID", "The saved text snapshot cannot be rendered faithfully.")
    rows = list_resume_workspace_revisions(store, profile_id, job_id)
    revision = next((item for item in rows if item.get("version") == version), None)
    document_language = workspace_language_metadata(
        revision.get("source_refs") if revision is not None else None,
    ).get("document_language")

    def render_export():
        from docx import Document
        from docx.shared import Pt
        from services.documents.render import render_pdf
        from services.documents.validation import _read, pdf_tokens_match
        from services.documents.errors import PreparationError
        from pypdf import PdfReader

        with tempfile.TemporaryDirectory(
                prefix="mjobs-resume-workspace-export-") as directory:
            root = Path(directory)
            docx_path, pdf_path = root / "resume.docx", root / "resume.pdf"
            if format == "txt":
                return text.encode("utf-8")
            if format == "docx":
                document = Document()
                document.styles["Normal"].font.name = "Arial"
                document.styles["Normal"].font.size = Pt(11)
                for line in paragraphs:
                    if document_language:
                        run = document.add_paragraph().add_run(line)
                        set_docx_run_language(run, document_language)
                    else:
                        document.add_paragraph(line)
                document.save(str(docx_path))
                if _read(
                    docx_path,
                    lambda path: [
                        paragraph.text for paragraph in Document(path).paragraphs
                    ],
                ) != paragraphs:
                    raise PreparationError(
                        'DOCUMENT_CONTENT_MISMATCH',
                        'DOCX content differs from validated assertions',
                    )
                return docx_path.read_bytes()
            render_pdf(pdf_path, paragraphs)
            if document_language:
                set_pdf_document_language(pdf_path, document_language)
            pdf_text = _read(
                pdf_path,
                lambda path: ' '.join(
                    page.extract_text() for page in PdfReader(path).pages
                ),
            )
            if not pdf_tokens_match(pdf_text, ' '.join(paragraphs)):
                raise PreparationError(
                    'DOCUMENT_CONTENT_MISMATCH',
                    'PDF content differs from validated assertions',
                )
            return pdf_path.read_bytes()

    try:
        return bounded_filesystem_call(
            render_export,
            deadline=time.monotonic() + EXPORT_FILESYSTEM_TIMEOUT_SECONDS,
            timeout_code="RESUME_WORKSPACE_EXPORT_TIMEOUT",
        )
    except FilesystemOperationTimeout:
        raise ResumeWorkspaceError(
            "RESUME_WORKSPACE_EXPORT_TIMEOUT",
            "The reviewed resume export exceeded its time limit.",
        ) from None
