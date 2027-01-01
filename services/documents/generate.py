"""Generate factual, versioned local documents before application preparation."""
from dataclasses import asdict
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

from docx import Document
from docx.shared import Pt, RGBColor
from pypdf import PdfReader
from sqlalchemy import and_, func, or_, select

from packages.domain.safety import Fact, select_verified_facts
from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.ai.prompt_provenance import capture_document
from services.career_profile import story_selection
from services.dedupe.routes import (
    application_channel_policy, distinct_proven_channels, persist_route_choices,
    plan_application_routes, plan_preparation_application, qualify_route_authority,
    route_channel_proof, route_underlying_key, same_application_channel,
)
from services.dedupe.source_values import require_route_review
from services.applications.knowledge import application_adapter_knowledge
from services.documents import tailor
from services.documents.avoid_list import validate_content as validate_avoid_list
from services.documents.artifacts import atomic_generate, publish_directory
from services.documents.company_claim_sources import company_claim_sources
from services.documents.cover_letter import (
    COMPANY_UNVERIFIED_MESSAGE, COVER_LETTER_TEMPLATE, build_cover_letter,
    with_verified_company_identity,
)
COVER_LETTER_COMPANY_UNVERIFIED_CODE = "COVER_LETTER_COMPANY_UNVERIFIED"
from services.documents.errors import PreparationError
from services.documents.failure_status import DOCUMENT_GENERATION_FAILED, validate_generated_outputs
from services.documents.history import application_documents
from services.documents.language import (
    declared_application_language_metadata,
    document_language_metadata,
    resolve_language_metadata,
    set_docx_run_language,
    set_pdf_document_language,
)
from services.documents.jd_quality import audit_and_regenerate
from services.documents.page_fit import fit_to_page_target
from services.documents.private_storage import PrivateStorageError, create_private_directory
from services.documents.render import render_pdf
from services.documents.validation import (
    VALIDATOR,
    expected_source_fact_fingerprints,
    validate_assertions,
)
from services.documents.templates import BASE_TEMPLATE, resume_layout, template_pair, contact_header, RESPONSIBILITY_EMPHASIS_TEMPLATES
from services.applications.campaign_policy import (
    CampaignPolicyError,
    document_policy_for_campaign,
)


PREPARATION_CONFIG_KEYS = (
    "route_mode", "route_id", "tailor_resume", "tailor_fact_ids",
    "tailor_fact_rewrites", "include_resume_contact", "cover_letter_style",
    "cover_letter_length", "resume_page_target",
    "resume_page_fit_job_fingerprint", "role_lens_id",
    "expected_role_lens_version", "cover_letter_story_ids",
    "cover_letter_story_job_fingerprint", "resume_story_ids",
    "resume_story_job_fingerprint", "expected_job_fingerprint",
    "ai_evaluation_run_id", "preserve_fact_ids", "resolved_route_id", "ai_resume_review",
    "source_language", "document_language",
    "campaign_id", "campaign_configuration_version",
)
REQUIRED_PREPARATION_CONFIG_KEYS = frozenset(
    key for key in PREPARATION_CONFIG_KEYS
    if key not in {
        "resolved_route_id", "ai_resume_review", "source_language", "document_language",
        "campaign_id", "campaign_configuration_version",
    }
)


def application_preparation_config(store, application):
    """Load the exact persisted preparation inputs for the current document pin."""
    def current_pins():
        saved_ids = set(application.get("fact_ids") or [])
        if application["profile_version"] == store.profile(application["profile_id"])["version"]:
            return list(saved_ids)
        prior_profile = store.profile(application["profile_id"], application["profile_version"])
        current_profile = store.profile(application["profile_id"])
        current_by_content = {}
        for row in tailor.eligible_rows(current_profile):
            content = (row.get("kind"), row.get("text"), row.get("source"),
                       row.get("verified"), row.get("user_approved"), row.get("confidence"))
            current_by_content.setdefault(content, []).append(row["fact_id"])
        mapped = []
        for row in prior_profile.get("facts", []):
            if row.get("fact_id", row.get("id")) not in saved_ids:
                continue
            content = (row.get("kind"), row.get("text"), row.get("source"),
                       row.get("verified"), row.get("user_approved"), row.get("confidence"))
            matches = current_by_content.get(content, [])
            if len(matches) != 1:
                raise PreparationError(
                    "APPLICATION_REPREPARE_FACTS_STALE",
                    "Previously prepared facts changed or are no longer approved; review the current profile before continuing",
                )
            mapped.append(matches[0])
        if len(mapped) != len(saved_ids):
            raise PreparationError(
                "APPLICATION_REPREPARE_FACTS_STALE",
                "Previously prepared facts changed or are no longer approved; review the current profile before continuing",
            )
        return mapped

    resolved = None
    with store.engine.connect() as connection:
        events = connection.execute(select(m.audit).where(
            m.audit.c.entity_id == application["id"],
            m.audit.c.action == "DOCUMENTS_PREPARED",
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())).mappings().all()
        for event in events:
            payload = event["payload"] if isinstance(event["payload"], dict) else {}
            config = payload.get("preparation_config")
            if (isinstance(config, dict)
                    and REQUIRED_PREPARATION_CONFIG_KEYS.issubset(config)
                    and payload.get("document_version") == application["document_version"]
                    and payload.get("profile_version") == application["profile_version"]):
                resolved = {key: config[key] for key in PREPARATION_CONFIG_KEYS
                            if key in config}
                break

        # PREPARE outbox params do not identify the document revision they
        # produced. A completed same-profile/job operation may predate a later
        # page-fit or reviewed regeneration, so it cannot safely restore inputs.
        if resolved is not None:
            pinned_route_id = resolved.get("resolved_route_id") or application.get("route_id")
            route = connection.execute(select(m.routes.c.id).where(
                m.routes.c.id == pinned_route_id,
                m.routes.c.job_id == application["job_id"],
            )).scalar_one_or_none()
            if (not route or (resolved.get("resolved_route_id") is not None
                              and resolved["resolved_route_id"] != application.get("route_id"))):
                resolved = None
            else:
                # DEFAULT/EMPLOYER_SITE are discovery-time selection policies;
                # resume the route actually pinned to this application.
                resolved["route_mode"] = "THIS_ROUTE"
                resolved["route_id"] = route
                if ("source_language" not in resolved
                        or "document_language" not in resolved):
                    declared = declared_application_language_metadata(
                        connection, application["profile_id"], application["job_id"],
                        application_id=application["id"],
                    )
                    if declared is not None:
                        resolved.update(declared)
    if resolved is not None:
        resolved["preserve_fact_ids"] = current_pins()
        return resolved
    raise PreparationError(
        "APPLICATION_REPREPARE_CONFIG_REQUIRED",
        "The original preparation choices are unavailable. Review and prepare this application again.",
    )


def preparation_config(*, route_mode, route_id, tailor_resume, tailor_fact_ids,
                       tailor_fact_rewrites, include_resume_contact,
                       cover_letter_style, cover_letter_length,
                       resume_page_target, resume_page_fit_job_fingerprint,
                       role_lens_id, expected_role_lens_version,
                       cover_letter_story_ids, cover_letter_story_job_fingerprint,
                       resume_story_ids, resume_story_job_fingerprint,
                       expected_job_fingerprint, ai_evaluation_run_id,
                       preserve_fact_ids=None, resolved_route_id=None, ai_resume_review=None,
                       source_language="en", document_language=None,
                       campaign_id=None, campaign_configuration_version=None):
    values = locals()
    return {key: values[key] for key in PREPARATION_CONFIG_KEYS}


def compose_paragraphs(profile, job, resume_rows, texts, template=BASE_TEMPLATE):
    return {'resume': resume_layout(profile, resume_rows, template)[0],
            'cover-letter': [profile['name'], f"Application for {job['title']}", *texts]}


@contextmanager
def uncommitted_files():
    paths = []
    try:
        yield paths
    except BaseException:
        for path in reversed(paths):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        raise


def _generate_document_artifact(destination, writer):
    """Translate renderer and writer failures while preserving recovery controls."""
    from workers.operations import OperationCancelled, OperationTimedOut

    try:
        return atomic_generate(destination, writer)
    except (PreparationError, OperationCancelled, OperationTimedOut):
        raise
    except Exception as error:
        raise PreparationError(
            DOCUMENT_GENERATION_FAILED,
            "Document generation failed validation. Generate a new revision before using this file.",
        ) from error


def _measure_and_fit_resume_rows(profile, job, rows, template, page_target, probe_dir,
                                 include_bullet_emphasis, explicitly_selected_ids=None,
                                 selected_stories=None):
    bullet_rows = [row for row in rows if row['kind'] in tailor.TARGET_BULLET_FACT_KINDS]
    skill_matches = tailor.matched_labels(bullet_rows, job)
    responsibility_matches = tailor.matched_responsibility_phrases(
        bullet_rows, tailor.target_responsibilities(job))
    explicitly_selected_ids = set(explicitly_selected_ids or ())
    fit_facts = []
    for row in rows:
        kind = row['kind']
        rank = (2 * len(skill_matches.get(row['fact_id'], ())) +
                len(responsibility_matches.get(row['fact_id'], ())))
        fit_facts.append({
            'fact_id': row['fact_id'],
            'kind': kind,
            'text': row['text'],
            'approved': bool(row['verified'] and row['user_approved']),
            'protected': kind in {
                'summary', 'experience', 'education', 'certification',
                'skill', 'technology_experience',
            },
            'optional_bullet': kind in {'responsibility', 'project', 'accomplishment'},
            'rank': rank,
            'explicitly_selected': row['fact_id'] in explicitly_selected_ids,
        })

    measurement_index = 0

    def measure_resume_pdf(candidate_facts):
        nonlocal measurement_index
        measurement_index += 1
        candidate_ids = {row['fact_id'] for row in candidate_facts}
        candidate_rows = [row for row in rows if row['fact_id'] in candidate_ids]
        candidate_paragraphs, candidate_headings = resume_layout(profile, candidate_rows, template)
        story_paragraphs, story_headings = story_selection.resume_story_paragraphs(selected_stories)
        story_offset = len(candidate_paragraphs)
        candidate_paragraphs.extend(story_paragraphs)
        candidate_headings.update(story_offset + index for index in story_headings)
        candidate_emphasis = tailor.emphasis(
            candidate_rows, job, include_responsibilities=include_bullet_emphasis)
        contact_count = len(contact_header(profile, template))
        candidate_fact_indices = [index for index in range(contact_count,
            len(candidate_paragraphs)) if index not in candidate_headings]
        candidate_bold_indices = {index for index, row in zip(candidate_fact_indices, candidate_rows)
            if row['fact_id'] in candidate_emphasis}
        probe_path = probe_dir / f'.resume-page-fit-attempt-{measurement_index}.pdf'
        _generate_document_artifact(probe_path, lambda path: render_pdf(
            path, candidate_paragraphs, heading_indices=candidate_headings,
            bold_indices=candidate_bold_indices))
        try:
            return len(PdfReader(str(probe_path)).pages)
        finally:
            probe_path.unlink(missing_ok=True)

    fit_result = fit_to_page_target(
        fit_facts, page_target=page_target, measure_page_count=measure_resume_pdf)
    selected_ids = {row['fact_id'] for row in fit_result.selected_facts}
    selected_rows = [row for row in rows if row['fact_id'] in selected_ids]
    return selected_rows, {
        'target_page_count': fit_result.page_target,
        'actual_page_count': fit_result.page_count,
        'unmet_target': fit_result.measurement_available and not fit_result.target_met,
        'measurement_status': 'MEASURED' if fit_result.measurement_available else 'UNAVAILABLE',
        'attempts_used': fit_result.attempts,
        'max_attempts': 8,
        'reason': fit_result.reason,
        'omitted_facts': list(fit_result.omitted_facts),
    }


def _page_fit_api_result(page_fit):
    return {
        'page_target': page_fit['target_page_count'],
        'page_count': page_fit['actual_page_count'],
        'attempts': page_fit['attempts_used'],
        'measurement_available': page_fit['measurement_status'] == 'MEASURED',
        'target_met': not page_fit['unmet_target'] and page_fit['measurement_status'] == 'MEASURED',
        'reason': page_fit['reason'],
        'omitted_facts': list(page_fit['omitted_facts']),
    }


def preview_resume_page_fit(store, profile_id, job_id, output_dir, target_pdf_pages,
                            resume_story_ids=None, resume_story_job_fingerprint=None,
                            expected_profile_version=None, source_language=None,
                            document_language=None):
    """Render a transient measured PDF preview without creating an application or revision."""
    if type(target_pdf_pages) is not int or not 1 <= target_pdf_pages <= 20:
        raise ValueError('target_pdf_pages must be an integer from 1 through 20')
    profile = store.profile(profile_id)
    job = store.job(job_id, profile_id)
    language_metadata = resolve_language_metadata(
        store, profile_id, job_id, source_language, document_language,
    )
    selected_stories = []
    if resume_story_ids is not None:
        if (expected_profile_version != profile['version']
                or resume_story_job_fingerprint != tailor.target_fingerprint(job)):
            raise PreparationError('STORY_SELECTION_CONTEXT_STALE',
                'The profile or target job changed; reload before previewing selected stories')
        from services.career_profile.story_selection import StorySelectionError, select_stories_for_job
        try:
            selected_stories = select_stories_for_job(
                store, profile_id, job_id, 'RESUME', resume_story_ids,
            )['stories']
        except StorySelectionError as error:
            raise PreparationError(error.code, str(error)) from error
        if any(story['profile_version'] != profile['version'] for story in selected_stories):
            raise PreparationError('STORY_SELECTION_CONTEXT_STALE',
                'The profile changed; reload before previewing selected stories')
    eligible = tailor.eligible_rows(profile)
    if not eligible:
        raise PreparationError('DOCUMENT_NO_APPROVED_FACTS',
            'Approve and verify at least one sourced career fact before generating documents')
    rows = tailor.select_resume_rows(eligible, True, None)
    rows, _ = tailor.select_summary_rows(rows, job)
    rows, _ = tailor.select_bullet_rows(rows, job)
    template, _model = template_pair(True, False, False)
    include_bullet_emphasis = template in RESPONSIBILITY_EMPHASIS_TEMPLATES
    rows, _context = tailor.order_skills(rows, job,
        include_responsibilities=include_bullet_emphasis)

    preview_root = Path(output_dir).resolve() / '.page-fit-previews'
    if preview_root.is_symlink():
        raise PreparationError('DOCUMENT_PREVIEW_STORAGE_UNSAFE', 'Local preview storage is unavailable')
    preview_root.mkdir(parents=True, exist_ok=True)
    preview_id = uuid4().hex
    preview_pdf_path = preview_root / f'{preview_id}.pdf'
    selected_rows, page_fit = _measure_and_fit_resume_rows(
        profile, job, rows, template, target_pdf_pages, preview_root,
        include_bullet_emphasis, selected_stories=selected_stories)
    paragraphs, headings = resume_layout(profile, selected_rows, template)
    story_paragraphs, story_headings = story_selection.resume_story_paragraphs(selected_stories)
    story_offset = len(paragraphs)
    paragraphs.extend(story_paragraphs)
    headings.update(story_offset + index for index in story_headings)
    validate_avoid_list('\n'.join(paragraphs), profile.get('preferences'), 'resume')
    emphasized = tailor.emphasis(selected_rows, job,
        include_responsibilities=include_bullet_emphasis)
    fact_indices = [index for index in range(len(contact_header(profile, template)),
        len(paragraphs)) if index not in headings]
    bold_indices = {index for index, row in zip(fact_indices, selected_rows)
        if row['fact_id'] in emphasized}
    _generate_document_artifact(preview_pdf_path, lambda path: render_pdf(
        path, paragraphs, heading_indices=headings, bold_indices=bold_indices))
    set_pdf_document_language(preview_pdf_path, language_metadata['document_language'])
    return {
        'page_fit': _page_fit_api_result(page_fit),
        'preview_pdf_path': str(preview_pdf_path),
        'profile_version': profile['version'],
        'job_fingerprint': tailor.target_fingerprint(job),
        'resume_story_ids': list(resume_story_ids) if resume_story_ids is not None else None,
        'resume_story_job_fingerprint': resume_story_job_fingerprint,
        **language_metadata,
    }


def discard_resume_page_fit_preview(output_dir, preview):
    """Remove only a PDF preview created inside this workspace's private preview directory."""
    raw_path = preview.get('preview_pdf_path') if isinstance(preview, dict) else None
    if not isinstance(raw_path, str):
        return
    preview_root = Path(output_dir).resolve() / '.page-fit-previews'
    path = Path(raw_path)
    if (preview_root.is_symlink() or path.parent != preview_root or len(path.stem) != 32 or
            any(char not in '0123456789abcdef' for char in path.stem) or path.suffix != '.pdf'):
        return
    path.unlink(missing_ok=True)
    try:
        preview_root.rmdir()
    except OSError:
        pass


def generate_resume_page_fit_preview(store, profile_id, job_id, output_dir, preview):
    """Persist a transient preview only after the API has collected explicit review."""
    if not isinstance(preview, dict) or not isinstance(preview.get('page_fit'), dict):
        raise ValueError('resume page-fit preview is invalid')
    page_fit = preview['page_fit']
    try:
        if not page_fit.get('measurement_available'):
            raise ValueError('resume page-fit preview has no measured PDF page count')
        if type(page_fit.get('page_target')) is not int or not 1 <= page_fit['page_target'] <= 20:
            raise ValueError('resume page-fit preview target is invalid')
        profile_version = preview.get('profile_version')
        job_fingerprint = preview.get('job_fingerprint')
        if not isinstance(profile_version, str) or not profile_version or not isinstance(job_fingerprint, str):
            raise ValueError('resume page-fit preview provenance is invalid')
        current_job = store.job(job_id, profile_id)
        if tailor.target_fingerprint(current_job) != job_fingerprint:
            raise ValueError('resume page-fit preview target changed')
        language_metadata = resolve_language_metadata(
            store, profile_id, job_id,
            preview.get('source_language'), preview.get('document_language'),
        )
        application_id = prepare(
            store, job_id, profile_id, output_dir, profile_version=profile_version,
            tailor_resume=True, resume_page_target=page_fit['page_target'],
            resume_page_fit_job_fingerprint=job_fingerprint,
            resume_story_ids=preview.get('resume_story_ids'),
            resume_story_job_fingerprint=preview.get('resume_story_job_fingerprint'),
            source_language=language_metadata['source_language'],
            document_language=language_metadata['document_language'])
        rows = application_documents(store, application_id)
        resume = next(row for row in rows if row['kind'] == 'resume' and
                      row['version'] == store.application(application_id)['document_version'])
        persisted = resume['generation_context'].get('page_fit')
        if _page_fit_api_result(persisted) != page_fit:
            raise ValueError('resume page-fit output no longer matches its preview')
        return {'application_id': application_id}
    finally:
        discard_resume_page_fit_preview(output_dir, preview)


def _resolved_role_lens(store, profile, job, profile_id, role_lens_id,
                        expected_role_lens_version, eligible):
    if role_lens_id is None and expected_role_lens_version is None:
        return None
    if role_lens_id is None or expected_role_lens_version is None:
        raise PreparationError(
            "ROLE_LENS_VERSION_INVALID",
            "Select a supported role lens and its current version together",
        )
    from services.career_profile.role_lenses import RoleLensError, select_role_lens
    try:
        selection = select_role_lens(
            store, profile_id, job.get("title"), role_lens_id=role_lens_id,
            expected_role_lens_version=expected_role_lens_version,
        )
    except RoleLensError as error:
        raise PreparationError(error.code, str(error)) from error

    eligible_ids = {row["fact_id"] for row in eligible}
    fact_ids = selection.get("fact_ids")
    emphasized_fact_ids = selection.get("emphasized_fact_ids")
    story_ids = selection.get("story_ids")
    emphasized_story_ids = selection.get("emphasized_story_ids")
    stories = selection.get("stories")
    source_refs = selection.get("source_refs")
    if (selection.get("profile_id") != profile_id
            or selection.get("profile_version") != profile.get("version")
            or not isinstance(fact_ids, list)
            or len(set(fact_ids)) != len(fact_ids)
            or not set(fact_ids).issubset(eligible_ids)
            or not isinstance(emphasized_fact_ids, list)
            or not set(emphasized_fact_ids).issubset(set(fact_ids))
            or not isinstance(story_ids, list)
            or len(set(story_ids)) != len(story_ids)
            or not isinstance(emphasized_story_ids, list)
            or not set(emphasized_story_ids).issubset(set(story_ids))
            or not isinstance(stories, list)
            or [row.get("story_id") for row in stories if isinstance(row, dict)] != story_ids
            or not isinstance(source_refs, dict)
            or [row.get("fact_id") for row in source_refs.get("facts", [])
                if isinstance(row, dict)] != fact_ids
            or [row.get("story_id") for row in source_refs.get("stories", [])
                if isinstance(row, dict)] != story_ids):
        raise PreparationError(
            "ROLE_LENS_CONTEXT_STALE",
            "Role-lens evidence changed; reload the profile and job before preparing documents",
        )
    lens = selection.get("lens")
    if (not isinstance(lens, dict) or lens.get("id") != role_lens_id
            or lens.get("version") != expected_role_lens_version
            or not isinstance(lens.get("display_name"), str)
            or not lens["display_name"].strip()):
        raise PreparationError(
            "ROLE_LENS_CONTEXT_STALE",
            "Role-lens evidence changed; reload the profile and job before preparing documents",
        )

    return {
        "schema_version": selection["schema_version"],
        "id": lens["id"],
        "version": lens["version"],
        "display_name": lens["display_name"],
        "description": lens.get("description"),
        "selection_reason": selection.get("selection_reason"),
        "profile_id": profile_id,
        "profile_version": profile["version"],
        "job_id": job["id"],
        "job_fingerprint": tailor.target_fingerprint(job),
        "fact_ids": list(fact_ids),
        "emphasized_fact_ids": list(emphasized_fact_ids),
        "story_ids": list(story_ids),
        "emphasized_story_ids": list(emphasized_story_ids),
        "source_refs": {
            "facts": [dict(row) for row in source_refs["facts"]],
            "stories": [dict(row) for row in source_refs["stories"]],
        },
    }


def prepare(store, job_id, profile_id, output_dir, check=None, profile_version=None, route_mode="DEFAULT", route_id=None, tailor_resume=False, tailor_fact_ids=None, tailor_fact_rewrites=None, include_resume_contact=False, cover_letter_style="professional", cover_letter_length="normal", resume_page_target=None, resume_page_fit_job_fingerprint=None, role_lens_id=None, expected_role_lens_version=None, cover_letter_story_ids=None, cover_letter_story_job_fingerprint=None, resume_story_ids=None, resume_story_job_fingerprint=None, expected_job_fingerprint=None, ai_evaluation_run_id=None, reprepare_expected=None, preserve_fact_ids=None, resolved_route_id=None, reviewed_cover_letter_document_id=None, reviewed_cover_letter_sha256=None, ai_resume_review=None, source_language="en", document_language=None, campaign_id=None, campaign_configuration_version=None, application_registry=None, kit_job_fingerprint=None):
    language_metadata = document_language_metadata(source_language, document_language)
    if ((reviewed_cover_letter_document_id is None)
            != (reviewed_cover_letter_sha256 is None)):
        raise ValueError('reviewed cover-letter ID and hash must be selected together')
    if reviewed_cover_letter_document_id is not None and reprepare_expected is None:
        raise PreparationError(
            "COVER_LETTER_REVIEW_SELECTION_INVALID",
            "A reviewed cover letter can only be selected while preparing its saved application",
        )
    if type(tailor_resume) is not bool:
        raise ValueError('tailor_resume must be a boolean')
    if type(include_resume_contact) is not bool:
        raise ValueError('include_resume_contact must be a boolean')
    if resume_page_target is not None and (type(resume_page_target) is not int or
            not 1 <= resume_page_target <= 20):
        raise ValueError('resume_page_target must be an integer from 1 through 20')
    if resume_page_target is not None and not tailor_resume:
        raise ValueError('resume_page_target requires tailor_resume=true')
    if (resume_page_fit_job_fingerprint is not None and
            (not isinstance(resume_page_fit_job_fingerprint, str) or
             not resume_page_fit_job_fingerprint)):
        raise ValueError('resume_page_fit_job_fingerprint must be a nonempty string')
    resume_template,resume_model=template_pair(tailor_resume,tailor_fact_ids is not None,include_resume_contact,
        user_rephrase=tailor_fact_rewrites is not None)
    saved_preparation_config = preparation_config(
        route_mode=route_mode, route_id=route_id, tailor_resume=tailor_resume,
        tailor_fact_ids=tailor_fact_ids, tailor_fact_rewrites=tailor_fact_rewrites,
        include_resume_contact=include_resume_contact,
        cover_letter_style=cover_letter_style, cover_letter_length=cover_letter_length,
        resume_page_target=resume_page_target,
        resume_page_fit_job_fingerprint=resume_page_fit_job_fingerprint,
        role_lens_id=role_lens_id,
        expected_role_lens_version=expected_role_lens_version,
        cover_letter_story_ids=cover_letter_story_ids,
        cover_letter_story_job_fingerprint=cover_letter_story_job_fingerprint,
        resume_story_ids=resume_story_ids,
        resume_story_job_fingerprint=resume_story_job_fingerprint,
        expected_job_fingerprint=expected_job_fingerprint,
        ai_evaluation_run_id=ai_evaluation_run_id,
        preserve_fact_ids=preserve_fact_ids,
        resolved_route_id=None,
        ai_resume_review=ai_resume_review,
        source_language=language_metadata["source_language"],
        document_language=language_metadata["document_language"],
        campaign_id=campaign_id,
        campaign_configuration_version=campaign_configuration_version,
    )
    check = check or (lambda: None)
    effective_campaign_version = None
    with uncommitted_files() as staged, store.engine.begin() as connection:
        # A profile row serializes preparation and submission reservations.
        # SQLite has no row locks; use its explicit write transaction in tests.
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = connection.execute(select(m.profiles).where(m.profiles.c.id == profile_id).with_for_update()).mappings().one()
        if profile_version and profile_version != current["version"]:
            raise PreparationError("DOCUMENT_PROFILE_CHANGED", "Profile changed; prepare documents using its current version")
        profile = store.profile(profile_id, profile_version)
        if campaign_id is not None:
            try:
                campaign_policy = document_policy_for_campaign(
                    connection, campaign_id, profile_id, user_requested=True,
                )
            except CampaignPolicyError as error:
                raise PreparationError(
                    str(error), "Campaign document policy is unavailable for this profile; reload the campaign and try again",
                ) from None
            if (campaign_configuration_version is not None
                    and campaign_configuration_version != campaign_policy["configuration_version"]):
                raise PreparationError(
                    "APPLICATION_CAMPAIGN_POLICY_CHANGED",
                    "Campaign policy changed; reload the campaign before preparing documents",
                )
            saved_preparation_config["campaign_configuration_version"] = campaign_policy[
                "configuration_version"]
            effective_campaign_version = campaign_policy["configuration_version"]
        elif campaign_configuration_version is not None:
            raise PreparationError(
                "APPLICATION_CAMPAIGN_POLICY_INVALID",
                "Campaign policy identity is incomplete; reload the campaign before preparing documents",
            )
        eligible = tailor.eligible_rows(profile)
        if preserve_fact_ids is not None:
            if (not isinstance(preserve_fact_ids, list)
                    or len(set(preserve_fact_ids)) != len(preserve_fact_ids)
                    or any(not isinstance(value, str) for value in preserve_fact_ids)):
                raise PreparationError("APPLICATION_REPREPARE_FACTS_STALE",
                    "Reload and review the approved facts before preparing this application again")
            eligible_by_id = {row["fact_id"]: row for row in eligible}
            if not set(preserve_fact_ids).issubset(eligible_by_id):
                raise PreparationError("APPLICATION_REPREPARE_FACTS_STALE",
                    "Previously prepared facts are no longer approved; review the current profile before continuing")
            eligible = [eligible_by_id[fact_id] for fact_id in preserve_fact_ids]
        if not eligible:
            raise PreparationError("DOCUMENT_NO_APPROVED_FACTS", "Approve and verify at least one sourced career fact before generating documents")
        resume_rows = tailor.select_resume_rows(eligible, tailor_resume, tailor_fact_ids)
        selection_ids = [row['fact_id'] for row in resume_rows] if tailor_fact_ids is not None else None
        selection_hash = tailor.selection_fingerprint(selection_ids) if selection_ids is not None else None
        rewritten_rows, rephrase_context = (tailor.validate_user_rewrites(
            resume_rows, selection_ids, tailor_fact_rewrites) if tailor_fact_rewrites is not None
            else (resume_rows, []))
        rephrase_hash = hashlib.sha256(json.dumps(tailor_fact_rewrites,
            ensure_ascii=False, sort_keys=True, separators=(',',':')).encode()).hexdigest() if tailor_fact_rewrites is not None else None
        check()
        job = dict(connection.execute(select(m.jobs, m.companies.c.name.label("company")).join(
            m.companies, m.companies.c.id == m.jobs.c.company_id).where(m.jobs.c.id == job_id)
            .with_for_update(of=m.jobs)).mappings().one())
        if kit_job_fingerprint is not None:
            from services.applications.kit_manifest import _job_fingerprint
            from services.automation.global_switches import require_global_switch

            require_global_switch(profile, "application_prep_enabled")
            require_global_switch(profile, "document_generation_enabled")
            if _job_fingerprint(store, connection, job, profile_id) != kit_job_fingerprint:
                raise PreparationError("APPLICATION_KIT_INPUTS_CHANGED", "Reload the application kit")
        from services.discovery.lifecycle import CLOSED_STATES
        if job["attributes"].get("status") in CLOSED_STATES:
            raise PreparationError("JOB_CLOSED", "This job is closed; refresh its status before preparing documents")
        ai_proposal = None
        if ai_resume_review is not None:
            from services.documents.ai_resume import resolve_trace
            ai_proposal = resolve_trace(connection, profile, job, output_dir,
                ai_resume_review, selection_ids, tailor_fact_rewrites)
        selected_resume_stories = []
        if ai_evaluation_run_id is not None:
            try:
                store.require_reviewed_ai_document_candidate(
                    profile_id, ai_evaluation_run_id, job_id, connection=connection)
            except ValueError as error:
                raise PreparationError(str(error), 'AI evaluation inputs changed; evaluate and review again') from None
        if expected_job_fingerprint is not None and tailor.target_fingerprint(job) != expected_job_fingerprint:
            raise PreparationError("DOCUMENT_JOB_CHANGED", "Job changed; review it before preparing again")
        if resume_story_ids is not None:
            if (not isinstance(resume_story_ids, list) or not resume_story_ids
                    or len(set(resume_story_ids)) != len(resume_story_ids)):
                raise PreparationError(
                    "STORY_SELECTION_INVALID",
                    "Choose one or more distinct reviewed stories or omit resume story selection",
                )
            if (not isinstance(resume_story_job_fingerprint, str)
                    or not resume_story_job_fingerprint
                    or tailor.target_fingerprint(job) != resume_story_job_fingerprint):
                raise PreparationError(
                    "STORY_SELECTION_CONTEXT_STALE",
                    "The target job changed; reload it and review story selection again",
                )
            from services.career_profile.story_selection import StorySelectionError, select_stories_for_job
            try:
                selected_resume_stories = select_stories_for_job(
                    store, profile_id, job_id, "RESUME", resume_story_ids,
                    connection=connection,
                )["stories"]
            except StorySelectionError as error:
                raise PreparationError(error.code, str(error)) from error
            if any(story["profile_version"] != profile["version"]
                   for story in selected_resume_stories):
                raise PreparationError(
                    "STORY_SELECTION_CONTEXT_STALE",
                    "Career facts changed; reload the profile and review story selection again",
                )
        resume_story_refs = story_selection.story_revision_refs(selected_resume_stories)
        selected_stories = []
        if cover_letter_story_ids is not None:
            if (not isinstance(cover_letter_story_ids, list)
                    or not cover_letter_story_ids
                    or len(set(cover_letter_story_ids)) != len(cover_letter_story_ids)):
                raise PreparationError(
                    "STORY_SELECTION_INVALID",
                    "Choose one or more distinct reviewed stories or omit story selection",
                )
            if (not isinstance(cover_letter_story_job_fingerprint, str)
                    or not cover_letter_story_job_fingerprint
                    or tailor.target_fingerprint(job) != cover_letter_story_job_fingerprint):
                raise PreparationError(
                    "STORY_SELECTION_CONTEXT_STALE",
                    "The target job changed; reload it and review story selection again",
                )
            from services.career_profile.story_selection import (
                StorySelectionError,
                select_stories_for_job,
            )
            try:
                selection = select_stories_for_job(
                    store, profile_id, job_id, "COVER_LETTER",
                    cover_letter_story_ids, connection=connection,
                )
            except StorySelectionError as error:
                raise PreparationError(error.code, str(error)) from error
            selected_stories = selection["stories"]
            if any(story["profile_version"] != profile["version"]
                   for story in selected_stories):
                raise PreparationError(
                    "STORY_SELECTION_CONTEXT_STALE",
                    "Career facts changed; reload the profile and review story selection again",
                )
        if (resume_page_fit_job_fingerprint is not None and
                tailor.target_fingerprint(job) != resume_page_fit_job_fingerprint):
            raise PreparationError('RESUME_PAGE_FIT_PREVIEW_STALE_JOB',
                'The target job changed; preview page fit again before generating documents')
        from services.company_discovery.company_context import approved_company_context_for_job
        job_attributes = dict(job.get("attributes") or {})
        job_attributes["approved_company_context"] = approved_company_context_for_job(
            connection, job_id, job["company_id"], profile_id, store=store)
        job["attributes"] = job_attributes
        role_lens = _resolved_role_lens(
            store, profile, job, profile_id, role_lens_id,
            expected_role_lens_version, eligible,
        )
        try:
            require_route_review(connection, job_id, route_mode, route_id, profile_id=profile_id)
        except ValueError as error:
            raise PreparationError(str(error), 'The selected source link differs from a preserved application route; review and select the route explicitly') from error
        routes = qualify_route_authority(connection, [dict(row) for row in connection.execute(
            select(m.routes).where(m.routes.c.job_id == job_id)
            .order_by(m.routes.c.id)).mappings()])
        route_preference = (profile.get("preferences") or {}).get(
            "application_route_preference", "PREFER_VERIFIED")
        try:
            route_plan = plan_application_routes(
                routes, route_mode, route_id, route_preference)
        except ValueError as error:
            raise PreparationError(str(error), "Choose an application route before preparing documents") from error
        route = route_plan["selected"][0]["preferred_route"]
        if resolved_route_id is not None and resolved_route_id != route["id"]:
            raise PreparationError(
                "APPLICATION_REPREPARE_ROUTE_STALE",
                "The selected application route changed; review the route before preparing again",
            )
        saved_preparation_config["resolved_route_id"] = route["id"]
        try:
            channel_policy = application_channel_policy(profile)
        except ValueError as error:
            raise PreparationError(str(error), "Review the application channel policy") from None
        routes_by_id = {item["id"]: item for item in routes}
        existing_applications = [
            dict(row) for row in connection.execute(select(m.applications).where(
                m.applications.c.job_id == job_id,
                m.applications.c.profile_id == profile_id,
            ).order_by(m.applications.c.created_at, m.applications.c.id)
                .with_for_update()).mappings()
        ]
        from services.company_discovery.company_context import company_identity_verified
        # Cover letters are blocked for unverified companies; the resume and
        # other non-letter artifacts are still prepared, without a letter.
        letter_blocked = not company_identity_verified(
            connection, job_id, job["company_id"], profile_id, job["company"])
        if letter_blocked and reviewed_cover_letter_document_id is not None:
            raise PreparationError(COVER_LETTER_COMPANY_UNVERIFIED_CODE, COMPANY_UNVERIFIED_MESSAGE)
        if letter_blocked:
            cover_letter_paragraphs, cover_letter_context = None, None
        else:
            cover_letter_paragraphs, cover_letter_context = build_cover_letter(
                profile, with_verified_company_identity(job), profile["facts"],
                cover_letter_style, cover_letter_length, selected_stories=selected_stories)
            cover_letter_context["source_fact_fingerprints"] = (
                expected_source_fact_fingerprints(
                    profile, cover_letter_context["fact_ids"],
                )
            )
            company_context = cover_letter_context.get("company_context")
            cover_letter_claims = (
                company_claim_sources(company_context)
                if company_context else []
            )
            if (company_context
                    and company_context.get("content_origin") == "GENERATED"
                    and not all(claim["sources"] for claim in cover_letter_claims)):
                raise PreparationError(
                    "COVER_LETTER_PREVIEW_EVIDENCE_INVALID",
                    "A company claim has no source sentence to review",
                )
            cover_letter_context["company_claims"] = cover_letter_claims
            cover_letter_context["provenance_schema"] = 1
            cover_letter_context["job_id"] = job["id"]
            cover_letter_context.update(language_metadata)
        if role_lens and cover_letter_context is not None:
            cover_letter_context["role_lens"] = role_lens
            cover_letter_context["job_snapshot"]["role_lens"] = role_lens
        planned_channel_mode = "REPREPARE"
        if reprepare_expected is not None:
            expected_application_id = (
                reprepare_expected.get("application_id")
                if isinstance(reprepare_expected, dict) else None
            )
            matched = [
                application for application in existing_applications
                if application["id"] == expected_application_id
            ]
            prior = matched[0] if len(matched) == 1 else None
            if prior is not None:
                prior_route = routes_by_id.get(prior["route_id"])
                if (prior_route is None
                        or not same_application_channel(prior_route, route)):
                    if (channel_policy == "SEPARATE_APPLICATIONS"
                            and prior_route is not None
                            and distinct_proven_channels(prior_route, route)):
                        raise PreparationError(
                            "APPLICATION_CHANNEL_SCOPE_CONFLICT",
                            "Prepare this distinct channel as its own application",
                        )
                for application in existing_applications:
                    if application["id"] == prior["id"]:
                        continue
                    other_route = routes_by_id.get(application["route_id"])
                    if (application["route_id"] == route["id"]
                            or (other_route is not None
                                and same_application_channel(other_route, route))):
                        raise PreparationError(
                            "APPLICATION_CHANNEL_SCOPE_CONFLICT",
                            "The selected route belongs to another saved application channel",
                        )
        else:
            try:
                planned = plan_preparation_application(
                    job_id, profile_id, route, existing_applications,
                    routes_by_id, channel_policy,
                )
            except ValueError as error:
                code = str(error)
                if code not in {
                    "APPLICATION_CHANNEL_EVIDENCE_REQUIRED",
                    "APPLICATION_CHANNEL_AMBIGUOUS",
                    "APPLICATION_CHANNEL_POLICY_INVALID",
                }:
                    raise
                raise PreparationError(
                    code,
                    "Evidence does not prove a distinct submission channel for a separate application"
                    if code == "APPLICATION_CHANNEL_EVIDENCE_REQUIRED" else
                    "The saved application channel cannot be resolved unambiguously",
                ) from error
            prior = planned["existing"]
            planned_channel_mode = planned["mode"]
        if prior is not None:
            prior_route = routes_by_id.get(prior.get("route_id"))
            if (prior_route is not None and prior_route["id"] != route["id"]
                    and same_application_channel(prior_route, route)
                    and (str(route_mode).upper() != "THIS_ROUTE"
                         or prior.get("state") not in (
                             "PREPARED", "DRY_RUN_COMPLETE", "REVIEW_REQUIRED"))):
                # The selected destination resolves to the same submission
                # channel already bound to this application. Reuse the
                # persisted route alias so ALL_DISTINCT/admission retries stay
                # idempotent instead of rebinding aliases or regenerating.
                requested_route_id = route["id"]
                route_plan = {
                    **route_plan,
                    "selected": [
                        ({**option, "preferred_route": prior_route}
                         if option["preferred_route"]["id"] == requested_route_id
                         else option)
                        for option in route_plan["selected"]
                    ],
                }
                route = prior_route
                saved_preparation_config["resolved_route_id"] = route["id"]
        reprepare_audit = None
        reviewed_cover_letter = None
        if reprepare_expected is not None:
            if not isinstance(reprepare_expected, dict) or prior is None:
                raise PreparationError("APPLICATION_REPREPARE_STALE", "Reload the saved application before preparing it again")
            expected = reprepare_expected
            if (prior["id"] != expected.get("application_id")
                    or prior["document_version"] != expected.get("document_version")
                    or prior["profile_version"] != expected.get("application_profile_version")
                    or prior["state"] != expected.get("state")
                    or profile["version"] != expected.get("profile_version")):
                raise PreparationError("APPLICATION_REPREPARE_STALE", "Application or approved profile changed; reload before preparing it again")
            if prior["state"] not in ("PREPARED", "DRY_RUN_COMPLETE", "REVIEW_REQUIRED"):
                raise PreparationError("APPLICATION_REPREPARE_STATE_BLOCKED", "This application state cannot be safely prepared again")
            active_attempt = connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == prior["id"], m.attempts.c.state == "RUNNING"
            ).limit(1)).first()
            if active_attempt:
                raise PreparationError("APPLICATION_REPREPARE_IN_PROGRESS", "An application attempt is still in progress; reconcile it before preparing again")
            active_operation = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind.in_(("PREPARE", "APPLY_MOCK", "MANUAL_AUTH")),
                m.operations.c.state.in_(("QUEUED", "RUNNING")),
                or_(
                    and_(m.operations.c.kind == "PREPARE",
                         m.operations.c.entity_id == profile_id,
                         m.operations.c.params["job_id"].as_string() == job_id),
                    and_(m.operations.c.kind.in_(("APPLY_MOCK", "MANUAL_AUTH")),
                         m.operations.c.entity_id == prior["id"]),
                ),
            ).limit(1)).first()
            if active_operation:
                raise PreparationError("APPLICATION_REPREPARE_IN_PROGRESS", "An application action is still in progress; reconcile it before preparing again")
            reprepare_audit = {
                "prior": {"application_id": prior["id"], "job_id": prior["job_id"],
                          "profile_id": prior["profile_id"],
                          "profile_version": prior["profile_version"],
                          "document_version": prior["document_version"],
                          "route_id": prior["route_id"], "state": prior["state"]},
            }
            if reviewed_cover_letter_document_id is not None:
                from services.documents.reviewed_cover_letter import (
                    ReviewedCoverLetterError,
                    resolve_reviewed_cover_letter,
                )
                try:
                    reviewed_cover_letter = resolve_reviewed_cover_letter(
                        connection, output_dir,
                        application=dict(prior), profile=profile, job=job,
                        document_id=reviewed_cover_letter_document_id,
                        preview_sha256=reviewed_cover_letter_sha256,
                    )
                    reviewed_language = (
                        reviewed_cover_letter.get("generation_context") or {}
                    )
                    if ("source_language" in reviewed_language
                            or "document_language" in reviewed_language):
                        if (reviewed_language.get("source_language")
                                != language_metadata["source_language"]
                                or reviewed_language.get("document_language")
                                != language_metadata["document_language"]):
                            raise PreparationError(
                                "COVER_LETTER_REVIEW_SELECTION_STALE",
                                "The reviewed cover letter language changed; review and approve it again",
                            )
                except ReviewedCoverLetterError as error:
                    raise PreparationError(
                        error.code,
                        "The reviewed cover letter changed; review and approve it again",
                    ) from None
        if prior:
            same_route = prior["route_id"] == route["id"]
            prior_resume=connection.execute(select(m.documents).where(m.documents.c.application_id==prior['id'],
                m.documents.c.version==prior['document_version'],m.documents.c.kind=='resume')).mappings().one_or_none()
            expected_template=resume_template
            same_mode=prior_resume and prior_resume['template']==expected_template
            same_target=not tailor_resume or (prior_resume and (prior_resume['generation_context'] or {}).get('target_fingerprint')==tailor.target_fingerprint(job))
            same_selection=selection_ids is None or (prior_resume and (prior_resume['generation_context'] or {}).get('selection_fingerprint')==selection_hash)
            same_rephrases=(rephrase_hash is None or (prior_resume and
                (prior_resume['generation_context'] or {}).get('rephrase_fingerprint')==rephrase_hash))
            prior_page_fit=(prior_resume['generation_context'] or {}).get('page_fit') if prior_resume else None
            same_page_fit=((resume_page_target is None and prior_page_fit is None) or
                (resume_page_target is not None and prior_page_fit is not None and
                 prior_page_fit.get('target_page_count') == resume_page_target))
            prior_resume_context = (prior_resume['generation_context'] or {}) if prior_resume else {}
            same_language = all(prior_resume_context.get(key) == value
                                for key, value in language_metadata.items())
            same_ai_proposal = prior_resume_context.get('ai_proposal') == ai_proposal
            same_resume_stories = bool(prior_resume and
                prior_resume_context.get('story_refs', []) == resume_story_refs and
                prior_resume_context.get('story_job_id') == (job_id if resume_story_refs else None) and
                prior_resume_context.get('story_job_fingerprint') ==
                    (resume_story_job_fingerprint if resume_story_refs else None))
            prior_letter=connection.execute(select(m.documents).where(m.documents.c.application_id==prior['id'],
                m.documents.c.version==prior['document_version'],m.documents.c.kind=='cover-letter')).mappings().one_or_none()
            prior_letter_context = (prior_letter['generation_context'] or {}) if prior_letter else {}
            if letter_blocked:
                # A blocked preparation writes no letter; reuse only if none existed.
                same_letter = prior_letter is None
            else:
                same_letter=bool(prior_letter and prior_letter['template']==COVER_LETTER_TEMPLATE
                    and {key:value for key,value in prior_letter_context.items()
                         if key not in {'claim_validation', 'prompt_provenance', 'job_fingerprint'}} == cover_letter_context)
            prior_campaign_id = None
            prior_campaign_version = None
            prior_receipts = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == prior["id"],
                m.audit.c.action == "DOCUMENTS_PREPARED",
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(101)).scalars().all()
            for payload in prior_receipts:
                if (isinstance(payload, dict)
                        and payload.get("document_version") == prior["document_version"]
                        and payload.get("profile_version") == prior["profile_version"]):
                    config = payload.get("preparation_config")
                    if isinstance(config, dict):
                        prior_campaign_id = config.get("campaign_id")
                        prior_campaign_version = config.get("campaign_configuration_version")
                    break
            # A new campaign link needs a fresh receipt, while an unchanged
            # campaign link remains idempotent like an unlinked preparation.
            same_campaign = (
                campaign_id is None
                or (prior_campaign_id == campaign_id
                    and prior_campaign_version == effective_campaign_version)
            )
            if same_campaign and same_route and reviewed_cover_letter is None and prior["profile_version"] == profile["version"] and same_mode and same_target and same_selection and same_rephrases and same_ai_proposal and same_page_fit and same_resume_stories and same_language and same_letter and prior['state'] != 'REVIEW_REQUIRED':
                persist_route_choices(connection, prior["id"], route_plan)
                return prior["id"]
            if prior["state"] not in ("PREPARED", "DRY_RUN_COMPLETE", "REVIEW_REQUIRED"):
                raise PreparationError("DOCUMENT_HISTORY_LOCKED", "Historical or active application cannot be regenerated")
            if not same_route:
                active_attempt = connection.execute(select(m.attempts.c.id).where(
                    m.attempts.c.application_id == prior["id"],
                    m.attempts.c.state == "RUNNING",
                ).limit(1)).first()
                active_operation = connection.execute(select(m.operations.c.id).where(
                    m.operations.c.entity_id == prior["id"],
                    or_(
                        and_(m.operations.c.kind.in_(("APPLY_MOCK", "MANUAL_AUTH")),
                             m.operations.c.state.in_(("QUEUED", "RUNNING"))),
                        and_(m.operations.c.kind == "MANUAL_AUTH",
                             m.operations.c.state == "BLOCKED",
                             m.operations.c.error == "BROWSER_RELEASE_UNCONFIRMED"),
                        and_(m.operations.c.kind.in_((
                            "APPLICATION_FORM_REVIEW", "APPLICATION_DRY_RUN")),
                             m.operations.c.state == "RUNNING"),
                    ),
                ).limit(1)).first()
                if active_attempt or active_operation:
                    raise PreparationError(
                        "APPLICATION_REPREPARE_IN_PROGRESS",
                        "Application work is still in progress; reconcile it before changing its route",
                    )
        selected = select_verified_facts([Fact(id=row["fact_id"], **{key: row[key] for key in ("text", "source", "verified", "user_approved", "confidence")})
                                          for row in eligible], [row["fact_id"] for row in eligible])
        application_id = prior["id"] if prior else identity(job_id, profile_id)
        if (reprepare_expected is None and prior is None
                and planned_channel_mode == "NEW_SEPARATE_CHANNEL"):
            application_id = planned["application_id"]
        revision = prior["document_version"] + 1 if prior else 1
        if prior and reviewed_cover_letter is None:
            existing_revision = connection.execute(select(
                func.max(m.documents.c.version),
            ).where(
                m.documents.c.application_id == application_id,
                m.documents.c.kind.in_(("resume", "cover-letter")),
            )).scalar_one_or_none()
            if (isinstance(existing_revision, int)
                    and existing_revision >= revision):
                # A future reviewed row may already occupy the next revision
                # (for example a reviewed letter approved under an older
                # profile pin). Never overwrite that immutable snapshot or
                # collide with it; advance past existing generated revisions.
                revision = existing_revision + 1
        relative = profile["version"] + "/" + str(revision)
        # A hashed name does not prevent an existing parent junction/symlink
        # from redirecting generation outside the configured artifact root.
        # Resolve and validate before staging creates directories or files.
        try:
            approved_root = Path(output_dir).resolve()
            application_root = approved_root / application_id
            root = (approved_root / application_id / relative).resolve()
            if approved_root.exists() and not approved_root.is_dir():
                raise ValueError('artifact root is not a directory')
            if root == approved_root or not root.is_relative_to(approved_root):
                raise ValueError('destination escapes artifact root')
        except (OSError, RuntimeError, ValueError):
            raise PreparationError(
                'DOCUMENT_DESTINATION_UNSAFE',
                'Generated document destination is outside the approved artifact root',
            ) from None
        if os.name == "nt" and not application_root.exists():
            try:
                # The application-id directory owns every generated revision.
                # Create its private DACL before the ordinary nested staging
                # mkdir can place any sensitive bytes below it. Existing broad
                # roots retain historical preparation behavior and are never
                # repaired; the answer-export admission guard still refuses
                # them. If another writer wins this create race, the helper
                # validates the encountered root before staging proceeds.
                create_private_directory(application_root, create_parents=True)
            except PrivateStorageError:
                raise PreparationError(
                    'DOCUMENT_DESTINATION_UNSAFE',
                    'Generated document destination is outside the approved artifact root',
                ) from None
        staging = root.with_name(f".{root.name}.staging-{uuid4().hex}")
        staging.mkdir(parents=True, exist_ok=False)
        staged.append(staging)
        fact_ids = [fact.id for fact in selected]
        texts = [fact.text for fact in selected]
        summary_adjustment=None
        bullet_adjustment=None
        if tailor_resume and tailor_fact_ids is None:
            resume_rows,summary_adjustment=tailor.select_summary_rows(resume_rows,job)
            resume_rows,bullet_adjustment=tailor.select_bullet_rows(resume_rows,job)
        include_bullet_emphasis=resume_template in RESPONSIBILITY_EMPHASIS_TEMPLATES
        ordered_rows,context=tailor.order_skills(resume_rows,job,
            include_responsibilities=include_bullet_emphasis) if tailor_resume else (resume_rows,None)
        emphasized=tailor.emphasis(ordered_rows,job,
            include_responsibilities=include_bullet_emphasis) if tailor_resume else []
        if context is not None:
            context['emphasized_fact_ids']=emphasized
            if summary_adjustment is not None:
                context['summary_adjustment']=summary_adjustment
            if bullet_adjustment is not None:
                context['bullet_adjustment']=bullet_adjustment
        if selection_ids is not None:
            context.update(selection_mode='EXPLICIT_APPROVED_FACTS',selected_fact_ids=selection_ids,
                available_fact_ids=fact_ids,omitted_fact_ids=[value for value in fact_ids if value not in set(selection_ids)],
                selection_fingerprint=selection_hash)
        if rephrase_context:
            ordered_by_id={row['fact_id']:row for row in rewritten_rows}
            ordered_rows=[dict(row, text=ordered_by_id[row['fact_id']]['text']) for row in ordered_rows]
            context['fact_rephrases']=rephrase_context
            context['rephrase_fingerprint']=rephrase_hash
        if resume_page_target is not None:
            ordered_rows, page_fit = _measure_and_fit_resume_rows(
                profile, job, ordered_rows, resume_template, resume_page_target,
                staging, include_bullet_emphasis, selection_ids,
                selected_stories=selected_resume_stories)
            selected_fit_ids = {row['fact_id'] for row in ordered_rows}
            if context and 'emphasized_fact_ids' in context:
                context['emphasized_fact_ids'] = [
                    fact_id for fact_id in context['emphasized_fact_ids'] if fact_id in selected_fit_ids]
            context = context or {'mode': 'APPROVED_FACT_PAGE_FIT'}
            context['page_fit'] = page_fit
        if role_lens:
            rows_by_id = {row['fact_id']: row for row in ordered_rows}
            lens_order = [fact_id for fact_id in role_lens['fact_ids'] if fact_id in rows_by_id]
            ordered_rows = ([rows_by_id[fact_id] for fact_id in lens_order]
                            + [row for row in ordered_rows if row['fact_id'] not in set(lens_order)])
            included_ids = {row['fact_id'] for row in ordered_rows}
            emphasized = list(dict.fromkeys([
                *(fact_id for fact_id in emphasized if fact_id in included_ids),
                *(fact_id for fact_id in role_lens['emphasized_fact_ids']
                  if fact_id in included_ids),
            ]))
            role_lens['document_fact_ids'] = [row['fact_id'] for row in ordered_rows]
            role_lens['document_emphasized_fact_ids'] = list(emphasized)
            context = context or {'mode': 'ROLE_LENS_PRESENTATION'}
            context['ordered_fact_ids'] = [row['fact_id'] for row in ordered_rows]
            context['emphasized_fact_ids'] = emphasized
            context['role_lens'] = role_lens
        resume_ids=[row['fact_id'] for row in ordered_rows]
        if resume_story_refs:
            context = context or {'mode': 'APPROVED_FACTS'}
            context['story_refs'] = resume_story_refs
            context['review_required'] = True
            context['story_job_id'] = job_id
            context['story_job_fingerprint'] = resume_story_job_fingerprint
        if include_resume_contact:
            context=context or {'mode':'APPROVED_CONTACT_HEADER'}
            context['contact_header']=contact_header(profile,resume_template)
        if ai_proposal is not None:
            if resume_ids != ai_proposal['source_fact_ids']:
                raise PreparationError('AI_RESUME_REVIEW_CHANGED', 'AI_RESUME_REVIEW_CHANGED')
            context = context or {'mode': 'APPROVED_FACTS'}
            context['ai_proposal'] = ai_proposal
        resume_provenance = capture_document('resume', resume_template, resume_model)
        letter_provenance = None if letter_blocked else capture_document(
            'cover_letter', COVER_LETTER_TEMPLATE, 'deterministic-job-evidence-v1')
        kinds = compose_paragraphs(profile, job, ordered_rows, texts, resume_template)
        resume_story_paragraphs, resume_story_headings = story_selection.resume_story_paragraphs(
            selected_resume_stories)
        resume_story_offset = len(kinds['resume'])
        kinds['resume'].extend(resume_story_paragraphs)
        if cover_letter_paragraphs is not None:
            kinds['cover-letter'] = cover_letter_paragraphs
        else:
            kinds.pop('cover-letter', None)
        if reviewed_cover_letter is not None:
            kinds.pop('cover-letter', None)
        expected_kinds = ({'resume'} if reviewed_cover_letter is not None or letter_blocked
                          else {'resume', 'cover-letter'})
        if set(kinds) != expected_kinds:
            raise PreparationError('UNSUPPORTED_CLAIM', 'The generated document set has no complete validation contract')

        def resume_fact_paragraphs(paragraphs, rows):
            _, heading_indices = resume_layout(profile, rows, resume_template)
            first_fact = len(contact_header(profile, resume_template))
            fact_indices = [index for index in range(first_fact, len(paragraphs))
                            if index not in heading_indices]
            if len(fact_indices) < len(rows):
                validate_quality_candidate({
                    'paragraphs': paragraphs,
                    'fact_ids': [row['fact_id'] for row in rows],
                })
                raise PreparationError('UNSUPPORTED_CLAIM', 'Generated resume fact paragraphs are incomplete')
            return {row['fact_id']: paragraphs[index]
                    for row, index in zip(rows, fact_indices)}

        def validate_quality_candidate(candidate):
            return validate_assertions(
                'resume', candidate['paragraphs'], profile, candidate['fact_ids'],
                job['title'], resume_template, generation_context=context,
                selected_stories=selected_resume_stories)

        can_regenerate_for_quality = (
            selection_ids is None and resume_page_target is None and role_lens is None
            and resume_story_ids is None and tailor_fact_rewrites is None
            and ai_proposal is None and not selected_resume_stories
        )

        def regenerate_for_quality(current_fact_ids, feedback):
            nonlocal ordered_rows, emphasized, resume_ids, context
            rows_by_id = {row['fact_id']: row for row in eligible}
            additions = [identifier for identifier in feedback['supported_fact_ids']
                         if identifier not in current_fact_ids]
            regenerated_rows = [*ordered_rows, *(rows_by_id[value] for value in additions)]
            if tailor_resume:
                regenerated_rows, order_context = tailor.order_skills(
                    regenerated_rows, job,
                    include_responsibilities=include_bullet_emphasis)
                emphasized = tailor.emphasis(
                    regenerated_rows, job,
                    include_responsibilities=include_bullet_emphasis)
                context = dict(context or {})
                context.update(
                    job_skills=order_context['job_skills'],
                    target_fingerprint=order_context['target_fingerprint'],
                    ordered_fact_ids=order_context['ordered_fact_ids'],
                    matched_skills=order_context['matched_skills'],
                    emphasized_fact_ids=emphasized,
                    regenerated_fact_ids=additions,
                )
                summary_adjustment = context.get('summary_adjustment')
                if isinstance(summary_adjustment, dict):
                    selected = set(summary_adjustment['selected_summary_fact_ids'])
                    selected.update(identifier for identifier in additions
                                    if rows_by_id[identifier]['kind'] == 'summary')
                    original = summary_adjustment['original_summary_fact_ids']
                    summary_adjustment['selected_summary_fact_ids'] = [
                        identifier for identifier in original if identifier in selected]
                    summary_adjustment['omitted_summary_fact_ids'] = [
                        identifier for identifier in original if identifier not in selected]
                    summary_adjustment['adjusted'] = (
                        summary_adjustment['selected_summary_fact_ids'] != original)
                bullet_adjustment = context.get('bullet_adjustment')
                if isinstance(bullet_adjustment, dict):
                    selected = set(bullet_adjustment['selected_bullet_fact_ids'])
                    selected.update(identifier for identifier in additions
                                    if rows_by_id[identifier]['kind'] in tailor.TARGET_BULLET_FACT_KINDS)
                    original = bullet_adjustment['original_bullet_fact_ids']
                    bullet_adjustment['selected_bullet_fact_ids'] = [
                        identifier for identifier in original if identifier in selected]
                    bullet_adjustment['omitted_bullet_fact_ids'] = [
                        identifier for identifier in original if identifier not in selected]
                    bullet_adjustment['adjusted'] = (
                        bullet_adjustment['selected_bullet_fact_ids'] != original)
            ordered_rows = regenerated_rows
            resume_ids = [row['fact_id'] for row in ordered_rows]
            paragraphs = compose_paragraphs(
                profile, job, ordered_rows, texts, resume_template)['resume']
            kinds['resume'] = paragraphs
            return {'paragraphs': paragraphs, 'fact_ids': resume_ids,
                    'fact_paragraphs': resume_fact_paragraphs(paragraphs, ordered_rows)}

        quality_audit = audit_and_regenerate(
            job_id=job['id'],
            profile_version=profile['version'],
            expected_profile_version=profile['version'],
            job_fingerprint=tailor.target_fingerprint(job),
            expected_job_fingerprint=(expected_job_fingerprint
                                      or tailor.target_fingerprint(job)),
            job_skills=job.get('skills'),
            candidate={
                'paragraphs': kinds['resume'], 'fact_ids': resume_ids,
                'fact_paragraphs': resume_fact_paragraphs(kinds['resume'], ordered_rows),
            },
            approved_facts=eligible,
            validate_candidate=validate_quality_candidate,
            regenerate_candidate=(regenerate_for_quality
                                 if can_regenerate_for_quality else None),
        )
        context = dict(context or {})
        context.update(language_metadata)
        context['jd_quality_audit'] = quality_audit
        context["source_fact_fingerprints"] = expected_source_fact_fingerprints(
            profile, resume_ids,
        )
        context["provenance_schema"] = 1
        for kind, paragraphs in kinds.items():
            output_path = 'resume' if kind == 'resume' else 'cover letter'
            validate_avoid_list('\n'.join(paragraphs), profile.get('preferences'), output_path)
        records = []
        generated_at = now()
        for kind, paragraphs in kinds.items():
            check()
            template = resume_template if kind=='resume' else COVER_LETTER_TEMPLATE
            current_fact_ids = resume_ids if kind=='resume' else cover_letter_context['fact_ids']
            generation_context = context if kind=='resume' else cover_letter_context
            claim_validation = validate_assertions(
                kind, paragraphs, profile, current_fact_ids, job['title'], template,
                generation_context=generation_context,
                selected_stories=(selected_stories if kind == 'cover-letter'
                                  else selected_resume_stories if kind == 'resume' else None))
            generation_context = {**(generation_context or {}),
                                 'claim_validation': claim_validation,
                                 'prompt_provenance': (resume_provenance if kind == 'resume'
                                                       else letter_provenance)}
            if kit_job_fingerprint is not None:
                generation_context["job_fingerprint"] = kit_job_fingerprint
            headings = resume_layout(profile, ordered_rows, template)[1] if kind=='resume' else set()
            if kind == 'resume':
                headings.update(resume_story_offset + index for index in resume_story_headings)
            fact_indices=[index for index in range(len(contact_header(profile,template)),len(paragraphs)) if index not in headings] if kind=='resume' else []
            bold_indices={index for index,row in zip(fact_indices,ordered_rows) if row['fact_id'] in emphasized}
            document = Document()
            document.styles['Normal'].font.name = 'Arial'
            document.styles['Normal'].font.size = Pt(11)
            document.styles['Heading 1'].font.name = 'Arial'
            document.styles['Heading 1'].font.size = Pt(13)
            document.styles['Heading 1'].font.color.rgb = RGBColor(0,0,0)
            for index,text in enumerate(paragraphs):
                paragraph=document.add_paragraph(style='Heading 1' if index in headings else 'Normal')
                run=paragraph.add_run(text)
                set_docx_run_language(run, language_metadata['document_language'])
                if index in bold_indices:run.bold=True
            docx_path = staging / f"{kind}.docx"
            pdf_path = staging / f"{kind}.pdf"
            txt_path = staging / f"{kind}.txt"
            _generate_document_artifact(docx_path, document.save)
            _generate_document_artifact(txt_path, lambda path: path.write_text(
                '\n'.join(paragraphs) + '\n', encoding='utf-8', newline='\n'))
            _generate_document_artifact(pdf_path, lambda path: render_pdf(
                path, paragraphs, heading_indices=headings, bold_indices=bold_indices))
            set_pdf_document_language(pdf_path, language_metadata['document_language'])
            validate_generated_outputs({'docx': docx_path, 'pdf': pdf_path, 'txt': txt_path})
            artifact_sha256 = {path.suffix[1:]: hashlib.sha256(path.read_bytes()).hexdigest()
                               for path in (docx_path, pdf_path, txt_path)}
            if kind == 'resume':
                quality_audit = {
                    **quality_audit,
                    'application_id': application_id,
                    'document_id': identity(application_id, kind, revision),
                    'document_version': revision,
                    'artifact_sha256': artifact_sha256,
                }
                generation_context = {
                    **generation_context, 'jd_quality_audit': quality_audit,
                }
            records.append({"id": identity(application_id, kind, revision), "application_id": application_id,
                "kind": kind, "version": revision, "profile_version": profile["version"],
                "files": {path.suffix[1:]: relative + '/' + path.name for path in (docx_path, pdf_path, txt_path)},
                "fact_ids": current_fact_ids, "sha256": artifact_sha256,
                "template": template, "created_at": generated_at,
                "generation_model": resume_model if kind=='resume' else "deterministic-job-evidence-v1",
                "generation_context": generation_context})
        check()
        publish_directory(staging, root)
        staged.append(root)
        current_records = [*records]
        omitted_documents = ([{"kind": "cover-letter", "code": COVER_LETTER_COMPANY_UNVERIFIED_CODE,
                               "reason": COMPANY_UNVERIFIED_MESSAGE}] if letter_blocked else [])
        if reviewed_cover_letter is not None:
            current_records.append(reviewed_cover_letter)
        if reprepare_audit is not None:
            reprepare_audit["current"] = {
                "application_id": application_id, "job_id": job_id,
                "profile_id": profile_id, "profile_version": profile["version"],
                "document_version": revision, "route_id": route["id"],
                "document_ids": sorted(record["id"] for record in current_records),
                "state": "PREPARED",
            }
            # Record the exact old pin set before changing the mutable application
            # row. Both this event and the new pins commit atomically.
            store._audit(connection, application_id, "DOCUMENTS_PREPARED", {
                "fact_ids": fact_ids, "profile_version": profile["version"],
                "omitted_documents": omitted_documents,
                "document_version": revision,
                "route_ids": [option["preferred_route"]["id"]
                              for option in route_plan["selected"]],
                "route_mode": route_plan["mode"],
                "route_channel_proof": route_channel_proof(route),
                "application_channel_policy": channel_policy,
                "application_channel_mode": planned_channel_mode,
                "preparation_config": saved_preparation_config,
                "document_kinds": sorted({record["kind"] for record in current_records}),
                "adapter_knowledge": application_adapter_knowledge(
                    connection, route["id"], registry=application_registry),
                "reprepare": reprepare_audit,
            })
        upsert(connection, m.applications, {"id": application_id, "job_id": job_id, "route_id": route["id"], "profile_id": profile_id,
            "profile_version": profile["version"], "document_version": revision, "state": "PREPARED", "target": "MOCK" if route["provider"] == "mock-ats" else "REAL", "fact_ids": fact_ids,
            "trace": [*(prior["trace"] if prior else []), "GENERATE_DOCUMENTS", "PREPARE_APPLICATION"], "confirmation": None, "created_at": prior["created_at"] if prior else now()}, replace=bool(prior))
        selected_route_ids = persist_route_choices(connection, application_id, route_plan)
        for record in records:
            upsert(connection, m.documents, record)
        store._audit(connection, application_id, 'DOCUMENTS_VALIDATED', {'validator': VALIDATOR,
            'profile_version': profile['version'], 'documents': [
                {'id': r['id'], 'fact_ids': r['fact_ids'], 'sha256': r['sha256'],
                 'claim_validation': r['generation_context']['claim_validation'],
                 **({'jd_quality_audit': r['generation_context']['jd_quality_audit']}
                    if r['kind'] == 'resume' else {})}
                for r in current_records]})
        prepared_payload = {"fact_ids": fact_ids, "profile_version": profile["version"],
            "omitted_documents": omitted_documents,
            "document_version": revision, "route_ids": selected_route_ids,
            "route_mode": route_plan["mode"],
            "route_channel_proof": route_channel_proof(route),
            "application_channel_policy": channel_policy,
            "application_channel_mode": planned_channel_mode,
            "channel_identity": route_channel_proof(route) or route_underlying_key(route),
            "preparation_config": saved_preparation_config,
            "document_kinds": sorted({record["kind"] for record in current_records}),
            "adapter_knowledge": application_adapter_knowledge(
                connection, route["id"], registry=application_registry)}
        if reprepare_audit is None:
            store._audit(connection, application_id, "DOCUMENTS_PREPARED", prepared_payload)
        return application_id
