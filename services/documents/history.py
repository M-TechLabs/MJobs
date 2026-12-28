"""Read document evidence from its original immutable profile snapshot."""
import hashlib
import os
import re
from pathlib import Path

from docx import Document
from sqlalchemy import select
from packages.persistence import models as m
from services.documents.avoid_list import validate_content as validate_avoid_list
from services.documents.company_claim_sources import saved_letter_claim_sources
from services.documents.cover_letter import COVER_LETTER_TEMPLATE, build_cover_letter
from services.documents.errors import PreparationError
from services.documents.fact_eligibility import approved_fact_row
from services.documents.quality_audit import audit_saved_resume, project_regeneration_audit
from services.documents.private_storage import (
    PrivateStorageError,
    read_private_file_bytes,
)
from services.documents.validation import (
    cover_letter_has_job_identity, expected_source_fact_fingerprints,
    validate_assertions, validate_formats,
)


# API input permits 100 items of up to 2,000 question and 10,000 answer
# characters each. Five MiB covers worst-case four-byte UTF-8 encoding plus
# the fixed labels and separators without admitting unbounded legacy files.
MAX_ANSWER_EXPORT_HISTORY_BYTES = 5 * 1024 * 1024
ANSWER_EXPORT_STORAGE_REFUSAL = (
    "Saved answer export could not be checked because private storage was not verified."
)


def _saved_context(document, label):
    """Return a persisted generation context or refuse a malformed shape."""
    context = document.get("generation_context")
    if context is None:
        return {}
    if not isinstance(context, dict):
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            f"{label} generation context is invalid",
        )
    return context


def _saved_story_refs(context, label):
    refs = context.get("story_refs", [])
    if not isinstance(refs, list) or any(not isinstance(ref, dict) for ref in refs):
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            f"{label} story provenance is invalid",
        )
    return refs


def _verify_retained_fact_fingerprints(profile, document, context, label):
    try:
        expected = expected_source_fact_fingerprints(
            profile, document.get("fact_ids"),
        )
    except PreparationError as error:
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            f"{label} fact provenance is invalid",
        ) from error
    if context.get("source_fact_fingerprints") != expected:
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            f"{label} fact provenance differs from its profile snapshot",
        )


def _ensure_current_revision_profile(application, document, label):
    if (application.get("document_version") is not None
            and document.get("version") == application.get("document_version")
            and document.get("profile_version")
            != application.get("profile_version")):
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            f"{label} belongs to an earlier profile snapshot and cannot "
            "represent the current application revision",
        )


def validated_resume_preview(store, document, output_dir):
    """Validate immutable resume bytes and resolve any selected story revisions."""
    application = store.application(document["application_id"])
    document.setdefault("profile_id", application["profile_id"])
    document.setdefault("job_id", application["job_id"])
    _ensure_current_revision_profile(application, document, "Resume")
    root = Path(output_dir).resolve()
    application_root = (root / document["application_id"]).resolve()
    if not application_root.is_relative_to(root):
        raise PreparationError("DOCUMENT_CONTENT_MISMATCH", "Resume storage path is invalid")
    paths = {}
    for format, relative in document["files"].items():
        path = (application_root / relative).resolve()
        if format not in ("docx", "pdf", "txt") or not path.is_relative_to(application_root) or not path.is_file():
            raise PreparationError("DOCUMENT_CONTENT_MISMATCH", "Resume file is missing or outside its revision")
        if hashlib.sha256(path.read_bytes()).hexdigest() != document["sha256"].get(format):
            raise PreparationError("DOCUMENT_CONTENT_MISMATCH", "Resume integrity check failed")
        paths[format] = path
    if not {"docx", "pdf", "txt"}.issubset(paths):
        raise PreparationError("DOCUMENT_CONTENT_MISMATCH", "Validated resume formats are incomplete")
    text = paths["txt"].read_text(encoding="utf-8")
    paragraphs = [paragraph.text for paragraph in Document(paths["docx"]).paragraphs]
    profile = store.profile(document["profile_id"], document["profile_version"])
    context = _saved_context(document, "Resume")
    if "provenance_schema" in context and context.get("provenance_schema") != 1:
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            "Resume provenance schema is invalid",
        )
    if (("source_fact_fingerprints" in context)
            and context.get("provenance_schema") != 1):
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            "Resume provenance schema is missing",
        )
    if ("provenance_schema" in context
            or "source_fact_fingerprints" in context):
        _verify_retained_fact_fingerprints(
            profile, document, context, "Resume",
        )
    from services.documents.ai_resume import validate_saved_trace
    validate_saved_trace(store, document, profile, context)
    story_refs = _saved_story_refs(context, "Resume")
    selected_stories = []
    if story_refs:
        from services.career_profile.story_selection import StorySelectionError, resolve_story_revisions
        try:
            selected_stories = resolve_story_revisions(
                store, document["profile_id"], story_refs,
                document["profile_version"], "RESUME",
            )
        except StorySelectionError as error:
            raise PreparationError(error.code, str(error)) from error
    validate_assertions(
        "resume", paragraphs, profile, document["fact_ids"],
        template=document["template"], generation_context=context,
        selected_stories=selected_stories,
    )
    validate_formats(paths, paragraphs)
    current_profile = store.profile(document["profile_id"])
    validate_avoid_list("\n".join(paragraphs), current_profile.get("preferences"), "resume")
    return "\n".join(paragraphs)


def validated_letter_preview(store, document, output_dir):
    application = store.application(document["application_id"])
    document.setdefault("profile_id", application["profile_id"])
    _ensure_current_revision_profile(application, document, "Cover letter")
    root = Path(output_dir).resolve()
    application_root = (root / document["application_id"]).resolve()
    if not application_root.is_relative_to(root):
        raise PreparationError("DOCUMENT_CONTENT_MISMATCH", "Cover-letter storage path is invalid")
    paths = {}
    for format, relative in document["files"].items():
        path = (application_root / relative).resolve()
        if format not in ("docx", "pdf", "txt") or not path.is_relative_to(application_root) or not path.is_file():
            raise PreparationError("DOCUMENT_CONTENT_MISMATCH", "Cover-letter file is missing or outside its revision")
        if hashlib.sha256(path.read_bytes()).hexdigest() != document["sha256"].get(format):
            raise PreparationError("DOCUMENT_CONTENT_MISMATCH", "Cover-letter integrity check failed")
        paths[format] = path
    if not {"docx", "pdf", "txt"}.issubset(paths):
        raise PreparationError("DOCUMENT_CONTENT_MISMATCH", "Validated cover-letter formats are incomplete")
    text = paths["txt"].read_text(encoding="utf-8")
    profile = store.profile(document["profile_id"], document["profile_version"])
    context = _saved_context(document, "Cover-letter")
    if "provenance_schema" in context and context.get("provenance_schema") != 1:
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            "Cover-letter provenance schema is invalid",
        )
    if ((("source_fact_fingerprints" in context)
         or ("company_claims" in context))
            and context.get("provenance_schema") != 1):
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            "Cover-letter provenance schema is missing",
        )
    snapshot = context.get("job_snapshot")
    if snapshot is not None and not isinstance(snapshot, dict):
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            "Cover-letter job snapshot provenance is invalid",
        )
    if (document.get("template") == COVER_LETTER_TEMPLATE
            or context.get("user_edited") is True) and not isinstance(snapshot, dict):
        raise PreparationError(
            "DOCUMENT_CONTENT_MISMATCH",
            "Cover-letter job snapshot provenance is missing",
        )
    preferred_fact_ids = None
    if "ai_selected_fact_ids" in context:
        selected = context["ai_selected_fact_ids"]
        if (not isinstance(selected, list) or not selected
                or any(type(identifier) is not str
                       or not identifier.strip()
                       or len(identifier) > 128
                       for identifier in selected)
                or len(set(selected)) != len(selected)
                or selected != document.get("fact_ids")
                or context.get("fact_ids") != selected):
            raise PreparationError(
                "DOCUMENT_CONTENT_MISMATCH",
                "Cover-letter AI fact selection does not match its persisted revision",
            )
        preferred_fact_ids = list(selected)
    reviewed_markers = (
        document.get("generation_model") == "deterministic-reviewed-preview-v1"
        or context.get("user_edited") is True
        or any(key in context for key in (
            "review_status",
            "approval_request_id",
            "reviewed_preview_sha256",
            "base_document_version",
            "generated_preview_sha256",
            "edited_text_sha256",
        ))
    )
    retains_provenance = (
        "provenance_schema" in context
        or "source_fact_fingerprints" in context
        or "company_claims" in context
    )
    if reviewed_markers or retains_provenance:
        _verify_retained_fact_fingerprints(
            profile, document, context, "Cover-letter",
        )
    expected_claims = None
    if reviewed_markers or retains_provenance:
        expected_claims = saved_letter_claim_sources(document)
        if (expected_claims is None
                or "company_claims" not in context
                or context.get("company_claims") != expected_claims):
            raise PreparationError(
                "DOCUMENT_CONTENT_MISMATCH",
                "Cover-letter company claims differ from its retained source snapshot",
            )
    story_refs = _saved_story_refs(context, "Cover-letter")
    selected_stories = []
    if story_refs:
        from services.career_profile.story_selection import (
            StorySelectionError,
            resolve_story_revisions,
        )
        try:
            selected_stories = resolve_story_revisions(
                store, document["profile_id"], story_refs,
                document["profile_version"], "COVER_LETTER",
            )
        except StorySelectionError as error:
            raise PreparationError(error.code, str(error)) from error
    if context.get("user_edited") is True:
        if (not isinstance(context.get("edited_text_sha256"), str)
                or not text.endswith("\n")
                or hashlib.sha256(text[:-1].encode("utf-8")).hexdigest()
                != context["edited_text_sha256"]):
            raise PreparationError(
                "DOCUMENT_CONTENT_MISMATCH",
                "Edited cover-letter text differs from its reviewed revision",
            )
        baseline_paragraphs, baseline_context = build_cover_letter(
            profile, snapshot if isinstance(snapshot, dict) else {},
            profile["facts"],
            context.get("style"), context.get("length"),
            selected_stories=selected_stories,
            preferred_fact_ids=preferred_fact_ids,
        )
        rebuilt_fact_ids = baseline_context.get("fact_ids")
        if (rebuilt_fact_ids != document.get("fact_ids")
                or (preferred_fact_ids is not None
                    and rebuilt_fact_ids != preferred_fact_ids)
                or ("fact_ids" in context
                    and context.get("fact_ids") != rebuilt_fact_ids)):
            raise PreparationError(
                "DOCUMENT_CONTENT_MISMATCH",
                "Edited cover-letter baseline facts differ from the reviewed selection",
            )
        baseline_text = "\n\n".join(baseline_paragraphs)
        if hashlib.sha256(baseline_text.encode("utf-8")).hexdigest() != context.get(
                "generated_preview_sha256"):
            raise PreparationError(
                "DOCUMENT_CONTENT_MISMATCH",
                "Edited cover-letter baseline differs from its reviewed source snapshot",
            )
        paragraphs = text[:-1].splitlines()
        from services.documents.validation import validate_reviewed_cover_letter_edit
        validate_reviewed_cover_letter_edit(
            paragraphs, profile, document["fact_ids"], expected_claims,
            baseline_text=baseline_text,
        )
    elif document["template"] == COVER_LETTER_TEMPLATE:
        paragraphs, _ = build_cover_letter(
            profile, snapshot if isinstance(snapshot, dict) else {},
            profile["facts"],
            context.get("style"), context.get("length"),
            selected_stories=selected_stories,
            preferred_fact_ids=preferred_fact_ids,
        )
        if text != "\n".join(paragraphs) + "\n":
            raise PreparationError(
                "DOCUMENT_CONTENT_MISMATCH",
                "Cover-letter text differs from its reviewed facts and story sources",
            )
    else:
        paragraphs = text.splitlines()
    if context.get("user_edited") is not True:
        validate_assertions("cover-letter", paragraphs, profile, document["fact_ids"],
                            document.get("job_title"), document["template"],
                            generation_context=context, selected_stories=selected_stories)
    validate_formats(paths, paragraphs)
    current_profile = store.profile(document["profile_id"])
    validate_avoid_list('\n'.join(paragraphs), current_profile.get('preferences'), 'cover letter')
    return "\n".join(paragraphs)


def _approved_fact(fact):
    """Mirror the preparation-time eligibility gate for one saved fact row."""
    return approved_fact_row(fact) is not None


def _validation_receipts(connection, application_id):
    """Index DOCUMENTS_VALIDATED entries of this application by document ID."""
    receipts = {}
    for event in connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == 'DOCUMENTS_VALIDATED')).mappings():
        payload = event['payload']
        documents = payload.get('documents') if isinstance(payload, dict) else None
        if not isinstance(documents, list):
            continue
        for entry in documents:
            if isinstance(entry, dict) and isinstance(entry.get('id'), str):
                receipts.setdefault(entry['id'], []).append({
                    'profile_version': payload.get('profile_version'), 'document': entry})
    return receipts


def application_documents(store, application_id, output_dir=None):
    application = store.application(application_id)
    # Files belong to the loaded canonical record, never a request spelling.
    # Reject corrupt/legacy traversal components before any filesystem operation;
    # resolved containment below still guards stored relative paths and symlinks.
    application_id = application['id']
    if output_dir is not None and (not isinstance(application_id, str)
            or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', application_id) is None):
        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'Document storage path is invalid')
    current_preferences = store.profile(application['profile_id']).get('preferences', {})
    with store.engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(select(m.documents).where(
            m.documents.c.application_id == application_id).order_by(
            m.documents.c.version.desc(), m.documents.c.kind)).mappings()]
        from services.documents.answer_story_citations import answer_story_citations_by_document
        story_citations = answer_story_citations_by_document(connection, application_id)
        facts = {}
        versions = {row['profile_version'] for row in rows}
        if versions:
            for fact in connection.execute(select(m.facts).where(
                m.facts.c.profile_id == application['profile_id'], m.facts.c.version.in_(versions)
            )).mappings():
                facts[(fact['version'], fact['fact_id'])] = dict(fact)
        receipts = (_validation_receipts(connection, application_id)
                    if any(row['kind'] == 'resume' for row in rows) else {})
        for row in rows:
            row['job_id'] = application['job_id']
            row['profile_id'] = application['profile_id']
            if row['kind'] == 'application-answer-export':
                row['story_citations'] = story_citations.get(row['id'], [])
            row['legacy_job_context_missing'] = bool(
                row['kind'] == 'cover-letter'
                and not cover_letter_has_job_identity(row.get('generation_context'))
            )
            row['facts_used'] = [facts[(row['profile_version'], identifier)] for identifier in row['fact_ids']
                                 if (row['profile_version'], identifier) in facts]
            row['missing_fact_ids'] = [identifier for identifier in row['fact_ids']
                                       if (row['profile_version'], identifier) not in facts]
            saved_context = row.get('generation_context')
            adjustment = (saved_context.get('bullet_adjustment')
                          if isinstance(saved_context, dict) else None)
            if isinstance(adjustment,dict) and 'target_responsibilities' in adjustment:
                row['responsibility_context_valid']=False
                try:
                    from services.documents.comparison import tailored_context
                    from services.documents.tailor import eligible_rows
                    profile=store.profile(application['profile_id'],row['profile_version'])
                    tailored_context(row,eligible_rows(profile))
                    row['responsibility_context_valid']=True
                except (KeyError,TypeError,ValueError):
                    # Keep immutable metadata available for diagnostics, but the UI
                    # must not present an invalid provenance record as a reason.
                    pass
            row['avoid_list_error'] = None
            if output_dir is not None:
                try:
                    relative = row['files'].get('txt')
                    root = Path(output_dir).resolve()
                    application_root = (root / application_id).resolve()
                    path = (application_root / relative).resolve() if isinstance(relative, str) else root
                    if not application_root.is_relative_to(root) or not path.is_relative_to(application_root):
                        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'Document storage path is invalid')
                    if row['kind'] == 'application-answer-export' and os.name == 'nt':
                        try:
                            snapshot = read_private_file_bytes(
                                root / application_id / relative, expected_root=root,
                                max_bytes=MAX_ANSWER_EXPORT_HISTORY_BYTES,
                                expected_sha256=row['sha256'].get('txt'),
                            )
                            text = snapshot.decode('utf-8')
                        except (PrivateStorageError, UnicodeDecodeError):
                            row['avoid_list_error'] = ANSWER_EXPORT_STORAGE_REFUSAL
                            text = None
                        if text is not None:
                            validate_avoid_list(text, current_preferences, 'application answer')
                    elif path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == row['sha256'].get('txt'):
                        text = path.read_text(encoding='utf-8')
                        validate_avoid_list(text, current_preferences,
                                            'application answer' if row['kind'] == 'application-answer-export'
                                            else 'resume' if row['kind'] == 'resume' else 'cover letter')
                except PreparationError as error:
                    if error.code == 'AVOID_LIST_BLOCKED':
                        row['avoid_list_error'] = str(error)
            if row['kind'] == 'cover-letter' and output_dir is not None:
                try:
                    row['preview_text'] = validated_letter_preview(store, row, output_dir)
                    row['preview_error'] = None
                    row['company_claims'] = saved_letter_claim_sources(row)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    row['preview_text'] = None
                    row['preview_error'] = "Cover-letter validation failed. Revise and prepare a new version before using this file."
            if row['kind'] == 'resume' and output_dir is not None:
                try:
                    row['preview_text'] = validated_resume_preview(store, row, output_dir)
                    row['preview_error'] = None
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    row['preview_text'] = None
                    row['preview_error'] = "Resume validation failed. Revise and prepare a new version before using this file."
            if row['kind'] == 'resume':
                validated = (output_dir is not None and row.get('preview_error') is None
                             and isinstance(row.get('preview_text'), str)
                             and not row.get('avoid_list_error'))
                row['quality_audit'] = audit_saved_resume(
                    row, row.get('preview_text'),
                    validation_state='VALIDATED' if validated else 'NOT_VALIDATED',
                )
                row['regeneration_audit'] = project_regeneration_audit(
                    row, validation_state='VALIDATED' if validated else 'NOT_VALIDATED',
                    approved_fact_ids=frozenset(
                        identifier for (version, identifier), fact in facts.items()
                        if version == row['profile_version'] and _approved_fact(fact)),
                    receipts=receipts.get(row['id'], []),
                )
        return rows


def application_omitted_documents(store, application_id):
    """Documents deliberately not produced by the newest preparation, with reasons.

    Read from the persisted DOCUMENTS_PREPARED audit event so the reason survives
    reloads and is visible to any client that reads the saved application.
    """
    from packages.persistence import models as m
    from sqlalchemy import select
    with store.engine.connect() as connection:
        payload = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == "DOCUMENTS_PREPARED",
        ).order_by(m.audit.c.timestamp.desc())).scalars().first()
    omitted = payload.get("omitted_documents") if isinstance(payload, dict) else None
    if not isinstance(omitted, list):
        return []
    return [{"kind": str(item.get("kind")), "code": str(item.get("code")),
             "reason": str(item.get("reason"))} for item in omitted if isinstance(item, dict)]
