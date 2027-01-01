"""Exact assertion validation for deterministic, approved-fact templates."""
from collections import Counter
from collections.abc import Mapping
import re
from docx import Document
from pypdf import PdfReader

from services.documents.errors import PreparationError
from services.documents.fact_eligibility import approved_fact_row
from services.documents.templates import (CONTRACTS, REPHRASE_TEMPLATE, LEGACY_REPHRASE_TEMPLATE,
    CONTACT_PAIRS, LEGACY_CONTACT_PAIRS, contact_header, contract_role, resume_layout)
from services.documents.cover_letter import (
    COVER_LETTER_TEMPLATE, _approved_company_context, _responsibilities,
    build_cover_letter,
)


def _resume_story_context(profile, paragraphs, expected, headings, context, selected_stories):
    from services.career_profile.story_selection import (
        resume_story_paragraphs,
        story_revision_refs,
    )
    refs = story_revision_refs(selected_stories)
    story_paragraphs, story_headings = resume_story_paragraphs(selected_stories)
    if refs:
        offset = len(expected)
        expected.extend(story_paragraphs)
        headings.update(offset + index for index in story_headings)
    if (paragraphs != expected
            or context.get('story_refs', []) != refs
            or context.get('review_required', False) != bool(refs)
            or (refs and (not isinstance(context.get('story_job_id'), str)
                          or not context.get('story_job_id')
                          or not isinstance(context.get('story_job_fingerprint'), str)
                          or not context.get('story_job_fingerprint')))
            or (not refs and (context.get('story_job_id') is not None
                              or context.get('story_job_fingerprint') is not None))):
        raise PreparationError('UNSUPPORTED_CLAIM',
            'Resume differs from its approved facts or reviewed story sources')
    return len(expected) - len(story_paragraphs), headings

VALIDATOR = 'exact-approved-facts-v5-claim-preservation'
_DATE_TOKEN = re.compile(
    r"\b(?:(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\.?\s+\d{1,2},?\s+(?:19|20)\d{2}|(?:19|20)\d{2}"
    r"(?:\s*[-–—/]\s*(?:(?:19|20)?\d{2}))?)\b", re.IGNORECASE)
_NUMBER_TOKEN = re.compile(
    r"(?<![\w])(?:[$€£]\s*)?[+-]?\d+(?:[,.]\d+)*"
    r"(?:\s?%|\s*(?:percent|percentages|x|times|hours?|days?|years?|months?|"
    r"users?|employees?))?(?![\w])", re.IGNORECASE)


def _read(path, reader):
    try:
        return reader(path)
    except Exception as error:
        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'Stored document cannot be read for validation') from error


def _paragraphs(path):
    return _read(path, lambda p: [paragraph.text for paragraph in Document(p).paragraphs])


def pdf_tokens_match(actual, expected):
    """Permit physical wraps within an exact URL, never within factual words."""
    tokens=actual.split();cursor=0
    for wanted in expected.split():
        if cursor>=len(tokens):return False
        observed=tokens[cursor];cursor+=1
        if wanted.casefold().startswith(('http://','https://')):
            while observed!=wanted and wanted.startswith(observed) and cursor<len(tokens):
                observed+=tokens[cursor];cursor+=1
        if observed!=wanted:return False
    return cursor==len(tokens)


def _claim_evidence(fact_ids, eligible, profile_facts):
    by_id = {row['fact_id']: row for row in profile_facts
             if isinstance(row, dict) and isinstance(row.get('fact_id'), str)}
    claims = []
    for fact_id in fact_ids:
        text = eligible[fact_id]
        row = by_id[fact_id]
        dates = [value.casefold() for value in _DATE_TOKEN.findall(text)]
        numbers = [value.casefold() for value in _NUMBER_TOKEN.findall(text)]
        kind = row.get('kind', 'skill')
        fields = ['FACT_TEXT', 'DATE_TOKENS', 'NUMERIC_TOKENS']
        if kind == 'experience':
            fields.append('EMPLOYER_TEXT_WITHIN_EXPERIENCE_FACT')
        elif kind == 'education':
            fields.extend(('DEGREE_TEXT_WITHIN_EDUCATION_FACT',
                           'INSTITUTION_TEXT_WITHIN_EDUCATION_FACT'))
        elif kind == 'certification':
            fields.append('CREDENTIAL_TEXT_WITHIN_CERTIFICATION_FACT')
        claims.append({
            'fact_id': fact_id,
            'kind': kind,
            'decision': 'PRESERVED_EXACT',
            'protected_fields': fields,
            'protected_token_counts': {'dates': len(dates), 'numbers': len(numbers)},
        })
    return {
        'strategy': 'DETERMINISTIC_EXACT_FACT_PRESERVATION',
        'keep_drop_authority': 'TEMPLATE_AND_USER_SELECTION',
        'claims': claims,
    }


def _reject_novel_tokens(actual_texts, source_texts):
    for pattern, claim_name in ((_DATE_TOKEN, 'date'), (_NUMBER_TOKEN, 'numeric')):
        approved = Counter(value.casefold() for text in source_texts for value in pattern.findall(text))
        generated = Counter(value.casefold() for text in actual_texts for value in pattern.findall(text))
        if generated - approved:
            raise PreparationError('UNSUPPORTED_CLAIM',
                                   f'Document adds a {claim_name} claim absent from approved facts')


def _approved_profile_facts(profile):
    """Index only strictly approved, sourced facts from one profile snapshot."""
    facts = profile.get('facts') if isinstance(profile, Mapping) else None
    if not isinstance(facts, (list, tuple)):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Profile career facts are unavailable')
    indexed = {}
    for row in facts:
        approved = approved_fact_row(row)
        if approved is None:
            continue
        identifier = approved['fact_id']
        if identifier in indexed:
            raise PreparationError('UNSUPPORTED_CLAIM', 'Profile career facts are ambiguous')
        indexed[identifier] = approved
    return indexed


def _profile_identity(profile):
    name = profile.get('name') if isinstance(profile, Mapping) else None
    email = profile.get('email') if isinstance(profile, Mapping) else None
    if not isinstance(name, str) or not isinstance(email, str):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Profile identity is unavailable')
    return name, email


def _layout_resume(profile, rows, template):
    try:
        return resume_layout(profile, rows, template)
    except (KeyError, TypeError, AttributeError) as error:
        raise PreparationError('UNSUPPORTED_CLAIM', 'Resume evidence is unsupported') from error


def _contact_header(profile, template):
    _profile_identity(profile)
    try:
        return contact_header(profile, template)
    except (KeyError, TypeError, AttributeError) as error:
        raise PreparationError('UNSUPPORTED_CLAIM', 'Profile identity is unavailable') from error


def expected_source_fact_fingerprints(profile, fact_ids):
    """Return employer-independent fact fingerprints retained by a document."""
    approved = _approved_profile_facts(profile)
    if (not isinstance(fact_ids, (list, tuple)) or not fact_ids
            or any(not isinstance(identifier, str) for identifier in fact_ids)
            or len(set(fact_ids)) != len(fact_ids)
            or any(identifier not in approved for identifier in fact_ids)):
        raise PreparationError(
            'UNSUPPORTED_CLAIM',
            'Document references unapproved or missing career facts',
        )
    from services.documents.tailor import source_fact_fingerprint
    return {
        identifier: source_fact_fingerprint(approved[identifier])
        for identifier in fact_ids
    }


def validate_assertions(kind, paragraphs, profile, fact_ids, job_title=None, template='verified-facts-v1', generation_context=None, selected_stories=None):
    approved_facts = _approved_profile_facts(profile)
    eligible = {identifier: row['text'] for identifier, row in approved_facts.items()}
    if (not isinstance(fact_ids, (list, tuple))
            or any(not isinstance(identifier, str) for identifier in fact_ids)
            or len(set(fact_ids)) != len(fact_ids)
            or any(identifier not in eligible for identifier in fact_ids)):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Document references unapproved or missing career facts')
    if kind == 'resume':
        if template not in CONTRACTS:
            raise PreparationError('UNSUPPORTED_CLAIM', 'Document template has no assertion validation contract')
        context = generation_context if isinstance(generation_context, dict) else {}
        selected_stories = selected_stories or []
        legacy_rephrase_templates = (LEGACY_REPHRASE_TEMPLATE,
            LEGACY_CONTACT_PAIRS[LEGACY_REPHRASE_TEMPLATE][0])
        current_rewrite_templates = (REPHRASE_TEMPLATE, CONTACT_PAIRS[REPHRASE_TEMPLATE][0])
        if template in (*legacy_rephrase_templates, *current_rewrite_templates):
            context = generation_context if isinstance(generation_context, dict) else {}
            if (context.get('selection_mode') != 'EXPLICIT_APPROVED_FACTS' or
                    context.get('selected_fact_ids') != context.get('original_fact_ids') or
                    set(context.get('selected_fact_ids', [])) != set(fact_ids)):
                raise PreparationError('RESUME_REPHRASE_CONTEXT_INVALID', 'Rewritten resume facts lack an explicit saved selection')
            from services.documents.tailor import apply_saved_user_rephrases, apply_saved_user_rewrites
            rows = [dict(approved_facts[identifier]) for identifier in fact_ids]
            if template in current_rewrite_templates:
                rewritten = apply_saved_user_rewrites(rows, fact_ids, context.get('fact_rephrases'))
            else:
                rewritten = apply_saved_user_rephrases(rows, fact_ids, context.get('fact_rephrases'))
            expected, heading_indices = _layout_resume(profile, rewritten, template)
            base_length, heading_indices = _resume_story_context(
                profile, paragraphs, expected, heading_indices, context, selected_stories)
            header = len(_contact_header(profile, template))
            headings = {expected[index] for index in heading_indices}
            actual_facts = [value for value in paragraphs[header:base_length] if value not in headings]
            _reject_novel_tokens(actual_facts, [eligible[identifier] for identifier in fact_ids])
            if paragraphs != expected:
                raise PreparationError('UNSUPPORTED_CLAIM', 'Rewritten resume differs from its reviewed source-fact context')
            claims = _claim_evidence(fact_ids, eligible, list(approved_facts.values()))
            changed = {row['fact_id'] for row in context['fact_rephrases']}
            for claim in claims['claims']:
                if claim['fact_id'] in changed:
                    claim['decision'] = 'USER_ATTESTED_FACTUAL_PARAPHRASE'
                    claim['protected_fields'].append('USER_REVIEWED_WORDING_BOUND_TO_SOURCE_SHA256')
            claims['strategy'] = 'USER_REVIEWED_FACTUAL_PARAPHRASE_WITH_EXACT_NUMERIC_PRESERVATION'
            return claims
        if CONTRACTS[template][2]:
            expected, heading_indices = _layout_resume(
                profile, [dict(approved_facts[i]) for i in fact_ids], template)
            base_length, heading_indices = _resume_story_context(
                profile, paragraphs, expected, heading_indices, context, selected_stories)
            header = len(_contact_header(profile, template))
            headings = {expected[index] for index in heading_indices}
            actual_facts = [value for value in paragraphs[header:base_length] if value not in headings]
            _reject_novel_tokens(actual_facts, [eligible[identifier] for identifier in fact_ids])
            if paragraphs != expected:
                raise PreparationError('UNSUPPORTED_CLAIM', 'Document assertions differ from the approved factual inputs and template structure')
            return _claim_evidence(fact_ids, eligible, list(approved_facts.values()))
        name, email = _profile_identity(profile)
        header = [name, email]
    elif kind == 'cover-letter' and template == COVER_LETTER_TEMPLATE:
        context = generation_context if isinstance(generation_context, dict) else {}
        snapshot = context.get('job_snapshot')
        if context.get('mode') != 'JOB_SPECIFIC_APPROVED_FACTS' or not isinstance(snapshot, dict):
            raise PreparationError('UNSUPPORTED_CLAIM', 'Cover letter has no validated job-evidence snapshot')
        try:
            preferred_fact_ids = context.get("ai_selected_fact_ids")
            if preferred_fact_ids is not None and (
                    not isinstance(preferred_fact_ids, list)
                    or not preferred_fact_ids
                    or any(not isinstance(identifier, str)
                           or not identifier.strip()
                           for identifier in preferred_fact_ids)
                    or len(set(preferred_fact_ids)) != len(preferred_fact_ids)):
                raise PreparationError('UNSUPPORTED_CLAIM',
                    'Cover letter AI fact selection is invalid')
            expected, expected_context = build_cover_letter(
                profile, snapshot, list(approved_facts.values()),
                context.get('style'), context.get('length'),
                selected_stories=selected_stories,
                preferred_fact_ids=preferred_fact_ids)
        except PreparationError as error:
            if error.code == 'UNSUPPORTED_CLAIM':
                raise
            raise PreparationError('UNSUPPORTED_CLAIM', 'Cover letter evidence is no longer valid') from error
        except (KeyError, TypeError, AttributeError) as error:
            raise PreparationError('UNSUPPORTED_CLAIM', 'Cover letter evidence is no longer valid') from error
        fact_paragraphs = [value for value in paragraphs
                           if value.startswith('Approved career facts relevant to these details:')]
        _reject_novel_tokens(fact_paragraphs,
                             [eligible[identifier] for identifier in expected_context['fact_ids']])
        if (paragraphs != expected or fact_ids != expected_context['fact_ids']
                or context.get('fact_ids') != expected_context['fact_ids']
                or context.get('story_refs', []) != expected_context.get('story_refs', [])
                or context.get('review_required', False) != expected_context.get('review_required', False)):
            raise PreparationError('UNSUPPORTED_CLAIM', 'Cover letter differs from the approved facts or saved job evidence')
        return _claim_evidence(fact_ids, eligible, list(approved_facts.values()))
    elif kind == 'cover-letter' and template == 'verified-facts-v1':
        prefix = 'Application for '
        name, _email = _profile_identity(profile)
        if (len(paragraphs) < 2 or paragraphs[0] != name
                or not paragraphs[1].startswith(prefix) or not paragraphs[1][len(prefix):].strip()):
            raise PreparationError('UNSUPPORTED_CLAIM', 'Legacy cover-letter identity header is invalid')
        # Legacy rows have no immutable job snapshot. Validate the title embedded
        # in the hash-checked artifact, not today's mutable canonical job title.
        header = paragraphs[:2]
    elif kind == 'cover-letter' and job_title is not None:
        name, _email = _profile_identity(profile)
        header = [name, f'Application for {job_title}']
    else:
        raise PreparationError('UNSUPPORTED_CLAIM', 'Document template has no assertion validation contract')
    _reject_novel_tokens(paragraphs[2:], [eligible[identifier] for identifier in fact_ids])
    if paragraphs[:2] != header or Counter(paragraphs[2:]) != Counter(eligible[i] for i in fact_ids):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Document assertions differ from the approved factual inputs')
    return _claim_evidence(fact_ids, eligible, list(approved_facts.values()))


def validate_reviewed_cover_letter_edit(
    paragraphs, profile, fact_ids, company_claims, *, baseline_text,
):
    """Validate an explicitly user-edited letter against retained provenance.

    Freeform wording is user-authored, while its source fact set and every
    company claim remain bound to the checked generated preview. Applicant
    wording added or changed from that preview must quote whole words from an
    approved career fact, so it can never be grounded in employer-supplied
    job-page text. An added company statement is accepted only when it repeats
    the exact cited source sentence of a declared company claim.
    """
    if (not isinstance(paragraphs, list) or not paragraphs or len(paragraphs) > 100
            or any(not isinstance(text, str) or len(text) > 4000
                   for text in paragraphs)):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter paragraphs are invalid')
    if not any(text.strip() for text in paragraphs):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter is empty')
    if not isinstance(baseline_text, str) or not baseline_text.strip():
        raise PreparationError('UNSUPPORTED_CLAIM', 'Generated cover letter baseline is unavailable')
    profile_facts = profile.get('facts') if isinstance(profile, dict) else None
    if not isinstance(profile_facts, list):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter facts are unavailable')
    approved_facts = {}
    for row in profile_facts:
        approved = approved_fact_row(row)
        if approved is not None:
            approved_facts[approved['fact_id']] = approved
    eligible = {identifier: row['text'] for identifier, row in approved_facts.items()}
    if (not isinstance(fact_ids, list) or not fact_ids
            or any(not isinstance(identifier, str) for identifier in fact_ids)
            or len(set(fact_ids)) != len(fact_ids)
            or any(identifier not in eligible for identifier in fact_ids)):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter references unapproved or missing career facts')
    if not isinstance(company_claims, list):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter company claims are unavailable')
    from services.company_discovery.company_context_refresh import (
        _normalize_support_text,
        _quotes_whole_words,
    )
    from services.documents.company_claim_sources import _sentences
    full_text = '\n\n'.join(paragraphs)
    fact_source_texts = [eligible[identifier] for identifier in fact_ids]
    token_source_texts = list(fact_source_texts)
    claim_texts = []
    claim_source_sentences = set()
    for claim in company_claims:
        if (not isinstance(claim, dict) or not isinstance(claim.get('text'), str)
                or not claim['text'].strip() or not isinstance(claim.get('sources'), list)
                or not claim['sources'] or claim['text'] not in full_text):
            raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter removed or ungrounded a company claim')
        claim_normalized = _normalize_support_text(claim['text'])
        if not claim_normalized:
            raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter company claim is invalid')
        claim_texts.append(claim_normalized)
        for source in claim['sources']:
            if (not isinstance(source, dict) or not isinstance(source.get('sentence'), str)
                    or not source['sentence'].strip()):
                raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter company source evidence is invalid')
            preceding = source.get('preceding', [])
            if (not isinstance(preceding, list)
                    or any(not isinstance(value, str) for value in preceding)):
                raise PreparationError('UNSUPPORTED_CLAIM', 'Edited cover letter company source evidence is invalid')
            sentence_normalized = _normalize_support_text(source['sentence'])
            if (not sentence_normalized
                    or not _quotes_whole_words(claim_normalized, sentence_normalized)):
                raise PreparationError(
                    'UNSUPPORTED_CLAIM',
                    'Edited cover letter company source does not quote its claim',
                )
            claim_source_sentences.add(sentence_normalized)
            token_source_texts.append(source['sentence'])

    def sentence_texts(value):
        return [sentence for block in value.splitlines()
                for sentence in _sentences(block) if _normalize_support_text(sentence)]

    baseline_sentences = {
        _normalize_support_text(sentence) for sentence in sentence_texts(baseline_text)
    }
    normalized_fact_sources = [
        _normalize_support_text(source) for source in fact_source_texts
        if _normalize_support_text(source)
    ]
    for sentence in sentence_texts('\n'.join(paragraphs)):
        normalized = _normalize_support_text(sentence)
        if normalized in baseline_sentences:
            continue
        if any(_quotes_whole_words(normalized, source)
               for source in normalized_fact_sources):
            continue
        if (normalized in claim_source_sentences
                and any(claim_text in normalized for claim_text in claim_texts)):
            continue
        raise PreparationError(
            'UNSUPPORTED_CLAIM',
            'Edited cover letter adds applicant wording without approved fact support',
        )
    _reject_novel_tokens(paragraphs, token_source_texts)
    return {
        **_claim_evidence(fact_ids, eligible, list(approved_facts.values())),
        'strategy': 'USER_REVIEWED_TEXT_BOUND_TO_APPROVED_FACTS_AND_SOURCE_GROUNDED_COMPANY_CLAIMS',
        'company_claims_preserved': len(company_claims),
    }


def validate_formats(paths, paragraphs):
    if not {'docx', 'pdf'}.issubset(paths):
        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'Required document formats are missing')
    actual = _paragraphs(paths['docx'])
    if actual != paragraphs:
        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'DOCX content differs from validated assertions')
    if 'txt' in paths and _read(paths['txt'], lambda p:p.read_text(encoding='utf-8')) != '\n'.join(paragraphs)+'\n':
        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'Plain text differs from validated assertions')
    pdf_text = _read(paths['pdf'], lambda p:' '.join(page.extract_text() for page in PdfReader(p).pages))
    # Long URLs can wrap mid-token. Their characters must still match exactly;
    # ordinary factual tokens retain strict word boundaries and ordering.
    if not pdf_tokens_match(pdf_text,' '.join(paragraphs)):
        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'PDF content differs from validated assertions')


def validate_stored_resume(paths, profile, fact_ids, template='verified-facts-v1', model=None,
                           generation_context=None, selected_stories=None):
    if not contract_role(template, model, allow_legacy_unrecorded=True):
        raise PreparationError('UNSUPPORTED_CLAIM', 'Document template and generation model have no validation contract')
    if 'docx' not in paths:
        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'DOCX is required for assertion validation')
    paragraphs = _paragraphs(paths['docx'])
    validate_assertions('resume', paragraphs, profile, fact_ids, template=template,
                        generation_context=generation_context,
                        selected_stories=selected_stories)
    validate_formats(paths, paragraphs)


def _cover_letter_job_identity(context):
    context = context if isinstance(context, dict) else {}
    recorded = []
    if context.get("job_id") is not None:
        recorded.append(context.get("job_id"))
    lens = context.get("role_lens")
    if isinstance(lens, dict) and lens.get("job_id") is not None:
        recorded.append(lens.get("job_id"))
    snapshot = context.get("job_snapshot")
    if isinstance(snapshot, dict) and snapshot.get("id") is not None:
        recorded.append(snapshot.get("id"))
    return recorded


def cover_letter_has_job_identity(context):
    """Report whether a stored cover letter records any target-job identity."""
    return any(
        isinstance(value, str) and value.strip()
        for value in _cover_letter_job_identity(context)
    )


def _resume_job_identity(context):
    context = context if isinstance(context, dict) else {}
    recorded = []
    if context.get("job_id") is not None:
        recorded.append(context.get("job_id"))
    audit = context.get("jd_quality_audit")
    if isinstance(audit, dict) and audit.get("job_id") is not None:
        recorded.append(audit.get("job_id"))
    lens = context.get("role_lens")
    if isinstance(lens, dict) and lens.get("job_id") is not None:
        recorded.append(lens.get("job_id"))
    if context.get("story_job_id") is not None:
        recorded.append(context.get("story_job_id"))
    return recorded


def _resume_job_fingerprints(context):
    context = context if isinstance(context, dict) else {}
    recorded = []
    for key in ("target_fingerprint", "job_fingerprint"):
        if context.get(key) is not None:
            recorded.append(context.get(key))
    for nested_key in ("jd_quality_audit", "role_lens", "page_fit"):
        nested = context.get(nested_key)
        if isinstance(nested, dict) and nested.get("job_fingerprint") is not None:
            recorded.append(nested.get("job_fingerprint"))
    if context.get("story_job_fingerprint") is not None:
        recorded.append(context.get("story_job_fingerprint"))
    return recorded


def _job_identity_is_valid(values, job_id):
    return bool(values) and all(
        isinstance(value, str) and value.strip() and value == job_id
        for value in values
    )


def _canonical_cover_letter_snapshot(job_like, profile_id):
    if not isinstance(job_like, Mapping):
        raise PreparationError('DOCUMENT_JOB_MISMATCH', 'The cover-letter job snapshot is unavailable')
    job_like = dict(job_like)
    title = " ".join(str(job_like.get("title") or "").split())
    company = " ".join(str(job_like.get("company") or "").split())
    skills = list(dict.fromkeys(
        " ".join(str(value).split()) for value in (job_like.get("skills") or [])
        if isinstance(value, str) and value.strip()
    ))
    attributes = job_like.get("attributes")
    attributes = attributes if isinstance(attributes, dict) else {}
    required = list(dict.fromkeys(
        " ".join(str(value).split()) for value in (
            attributes.get("required_skills")
            or (skills if attributes.get("skill_evidence") == "structured_required_skills" else [])
        )
        if isinstance(value, str) and value.strip()
    ))
    preferred = list(dict.fromkeys(
        " ".join(str(value).split()) for value in (attributes.get("preferred_skills") or [])
        if isinstance(value, str) and value.strip()
    ))
    responsibilities = job_like.get("responsibility_evidence") or _responsibilities(
        job_like.get("description"))
    responsibilities = list(dict.fromkeys(
        " ".join(str(value).split()) for value in responsibilities
        if isinstance(value, str) and value.strip()
    ))
    company_context = _approved_company_context(job_like, profile_id)
    return {
        "title": title,
        "company": company,
        "skills": skills,
        "responsibility_evidence": responsibilities,
        "company_context": company_context,
        "attributes": {
            "skill_evidence": attributes.get("skill_evidence"),
            "company_identity": attributes.get("company_identity", "SOURCE_LISTED"),
            "required_skills": required,
            "preferred_skills": preferred,
            "approved_company_context": company_context,
        },
    }


def validate_document_job_binding(document, job, *, profile_id=None):
    """Reject a stored prepared document whose recorded job identity differs."""
    if (not isinstance(job, Mapping) or not isinstance(job.get("id"), str)
            or not job["id"].strip()):
        raise PreparationError('DOCUMENT_JOB_MISMATCH', 'The target job identity is unavailable')
    if not isinstance(document, Mapping):
        raise PreparationError('DOCUMENT_JOB_MISMATCH', 'The prepared document identity is invalid')
    kind = document.get("kind")
    context = document.get("generation_context")
    context = context if isinstance(context, dict) else {}
    job_id = job["id"]
    if kind == "resume":
        recorded = _resume_job_identity(context)
        if not any(isinstance(value, str) and value.strip() for value in recorded):
            raise PreparationError(
                'DOCUMENT_JOB_IDENTITY_MISSING',
                'Resume has no recorded job identity',
            )
        if not _job_identity_is_valid(recorded, job_id):
            raise PreparationError('DOCUMENT_JOB_MISMATCH', 'Prepared document belongs to a different job')
        try:
            from services.documents import tailor
            expected_fingerprint = tailor.target_fingerprint(dict(job))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise PreparationError(
                'DOCUMENT_JOB_MISMATCH',
                'The target job fingerprint is unavailable',
            ) from None
        fingerprints = _resume_job_fingerprints(context)
        if not fingerprints:
            raise PreparationError(
                'DOCUMENT_JOB_MISMATCH',
                'Resume has no recorded job fingerprint',
            )
        if any(
            not isinstance(value, str) or not value.strip()
            or value != expected_fingerprint
            for value in fingerprints
        ):
            raise PreparationError(
                'DOCUMENT_JOB_MISMATCH',
                'Resume job fingerprint differs from the target job',
            )
        recorded_title = context.get("job_title")
        if recorded_title is not None:
            normalized_title = (
                " ".join(recorded_title.split())
                if isinstance(recorded_title, str) else ""
            )
            expected_title = " ".join(str(job.get("title") or "").split())
            if not normalized_title or normalized_title != expected_title:
                raise PreparationError(
                    'DOCUMENT_JOB_MISMATCH',
                    'Resume job title differs from the target job',
                )
        recorded_skills = context.get("job_skills")
        if recorded_skills is not None:
            def normalized_skills(values):
                if not isinstance(values, list):
                    return None
                return list(dict.fromkeys(
                    " ".join(value.split()) for value in values
                    if isinstance(value, str) and value.strip()
                ))
            if (normalized_skills(recorded_skills) is None
                    or normalized_skills(recorded_skills) != normalized_skills(
                        job.get("skills") or [])):
                raise PreparationError(
                    'DOCUMENT_JOB_MISMATCH',
                    'Resume job skills differ from the target job',
                )
    elif kind == "cover-letter":
        recorded = _cover_letter_job_identity(context)
        if not any(isinstance(value, str) and value.strip() for value in recorded):
            raise PreparationError(
                'DOCUMENT_JOB_IDENTITY_MISSING',
                'Cover letter has no recorded job identity',
            )
        if not _job_identity_is_valid(recorded, job_id):
            raise PreparationError('DOCUMENT_JOB_MISMATCH', 'Prepared document belongs to a different job')
        snapshot = context.get("job_snapshot")
        if not isinstance(snapshot, Mapping):
            raise PreparationError(
                'UNSUPPORTED_CLAIM',
                'Cover letter has no validated job-evidence snapshot',
            )
        try:
            expected = _canonical_cover_letter_snapshot(job, profile_id)
            actual = _canonical_cover_letter_snapshot(snapshot, profile_id)
        except (PreparationError, AttributeError, TypeError, ValueError):
            raise PreparationError(
                'DOCUMENT_JOB_MISMATCH',
                'Cover letter job snapshot cannot be validated',
            ) from None
        # VERIFIED records that the letter passed the server-side company
        # confirmation gate; it is not a property of the stored job. Every job
        # value, including the exact company name, must still match.
        if actual["attributes"]["company_identity"] == "VERIFIED":
            expected["attributes"]["company_identity"] = "VERIFIED"
        if actual != expected:
            raise PreparationError(
                'DOCUMENT_JOB_MISMATCH',
                'Cover letter job snapshot differs from the target job',
            )
    else:
        raise PreparationError('DOCUMENT_JOB_MISMATCH', 'The prepared document kind is unsupported')


def validate_stored_cover_letter(paths, profile, fact_ids, template=COVER_LETTER_TEMPLATE,
                                 model=None, generation_context=None, selected_stories=None,
                                 job_title=None, job=None):
    if job is not None:
        validate_document_job_binding(
            {"kind": "cover-letter", "generation_context": generation_context}, job,
            profile_id=profile.get("id") if isinstance(profile, Mapping) else None,
        )
    if 'docx' not in paths:
        raise PreparationError('DOCUMENT_CONTENT_MISMATCH', 'DOCX is required for assertion validation')
    paragraphs = _paragraphs(paths['docx'])
    validate_assertions('cover-letter', paragraphs, profile, fact_ids, job_title, template,
                        generation_context=generation_context,
                        selected_stories=selected_stories)
    validate_formats(paths, paragraphs)
