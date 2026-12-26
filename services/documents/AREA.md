# Factual documents

Cover-letter previews list each company claim with every whole captured source
sentence that quotes it and the text just before (`company_claim_sources.py`).
Generated claims are checked word for word only; a meaning (entailment) check is
deferred to after 1.0 and not met (#2159). Typed company text has no captured
sentence. Saved letters keep the context snapshot they were built from, and
application document history derives the same claims from it, so direct Prepare
and reviewed letters show them too. Tests: unit.test_company_claim_sources and
browser.test_cover_letter_claim_sources.

Own verified-fact DOCX/PDF/TXT preparation and version/provenance/hash records.
Also own profile-scoped base-resume storage. PDF, DOCX and UTF-8 TXT uploads
are bounded to 10 MiB, validated before storage, marked STORED_UNREVIEWED,
and checksum-checked on download. Uploads never create or approve CareerFacts.
Private originals live in the document volume's uploads directory, so the
offline database/document backup must preserve metadata and bytes together.
Interface: prepare(store, job_id, profile_id, output_dir) -> application_id.
Requirements: MJ-REQ-092 through 099; MJ095 remains partial.
Depend on domain safety/persistence, python-docx/reportlab. Default preparation is deterministic. Explicit AI wording proposals require
user review and immutable fact references; never invent qualifications. Private files reside under ignored outputs or the document
volume, scoped to application and immutable profile version. Test:
python -m unittest tests.integration.test_spine tests.integration.test_resume_upload.
Named base resumes retain immutable version entries in resume_revisions; repeated
uploads within a series are idempotent and version allocation locks the profile.
Repeated content keeps the first authoritative filename, media type, format, and
stored path even when a later request uses a different matching extension.
Native extraction and review belong to services/career_profile. Tailored resume
generation now also emphasizes a responsibility bullet only when that approved
fact contains an exact matched target-job skill. New tailored and selected-fact
revisions use distinct immutable template/model identifiers; older revisions
retain their prior skill-only meaning. Exact wording remains unchanged and the
match is validated in history/comparison. Broader summary adjustment, factual
rephrasing, advanced chronology and document regeneration remain incomplete.
Bounded local scanned-PDF OCR and its review gates are owned by career_profile.

Generated revisions record their actual creation timestamp and deterministic
copy method, template, immutable profile version, approved fact IDs and SHA-256
for each available format. All three formats use the same paragraph sequence.
Application history resolves fact text/source against the original profile
snapshot and reports missing IDs rather than substituting current profile facts.
The UI exposes this provenance and only links formats present in that revision.
Legacy timestamps/methods remain unknown (NULL); migration af2049e17b63 refuses
downgrade that would discard populated provenance. Existing bytes are unchanged.
Tests: tests.integration.test_document_provenance and tests.browser.test_document_history.
The unified library supports seven uploaded types; broader tailoring remains incomplete.

Document library collections (MJ-REQ-093) classify uploaded originals as base,
master or tailored resume, cover letter, application answer export, supporting
document or certification. These labels are user declarations, not validation.
All accept bounded PDF/DOCX/UTF-8 TXT through the existing validated blob store.
Kinds live on immutable resume_revisions; identical bytes share the original
profile/content-addressed blob while non-base kinds use distinct series IDs.
A collection cannot change kind. Profile row locks serialize version allocation.
Legacy IDs/labels/versions remain BASE_RESUME via migration be3105f82a74; downgrade
refuses to discard non-base kinds. Resume list/download/extract require base
membership. Library downloads require a profile-owned revision ID plus checksum.
The profile library includes uploaded versions and generated application history;
generic generated resumes remain GENERATED_RESUME, not TAILORED_RESUME. Uploads
never create or approve facts. Private backup continues to preserve relational
metadata and the same uploads directory. Tests: test_document_library and the
real browser library flow in test_document_history; hosted cli.ui_e2e covers a
PostgreSQL-backed certification upload/download with no import/fact mutation.

Explicit tailor_resume=true orders only approved kind=skill facts within existing
skill slots using normalized target skill overlap and stable ties. It preserves
all text and every non-skill position, including role/date/responsibility lines;
cover letters remain generic. The API requires a strict boolean and the durable
worker defaults absent flags to false. Model/template/context distinguish this
bounded tailored output from generic generation. Context stores original/ordered
fact IDs, matched job skills and the original target job snapshot/fingerprint.
Mode/target/profile changes create new revisions only in safe preparation states;
identical requests are idempotent and confirmed/active history stays locked.
Migration cf4216a93b85 preserves legacy unknown context and refuses to discard
recorded tailoring context. Matching is a relevance heuristic, not proof of a
qualification. Explicit approved fact selection/omission and matched skill/technology
emphasis are supported. MJ-REQ095 remains PARTIAL: broader summary adjustment and
factual rephrasing are not implemented. Tests: unit/integration/browser
.test_skill_order, plus hosted cli.ui_e2e explicit opt-in through the worker.

Factual validation (MJ-REQ096) compares generated paragraphs with the exact
approved fact IDs/text from the immutable profile, plus fixed identity/template
fields. Unknown/changed assertions fail as UNSUPPORTED_CLAIM. Serialized DOCX,
TXT and PDF are read back before any new revision is committed; PDF comparison
preserves factual word boundaries and allows physical wraps only inside exact
expected HTTP(S) URL tokens; every URL character must remain unchanged. DOCUMENTS_VALIDATED audit receipts bind the
validator, profile version, fact IDs and all file hashes. The local mock adapter
revalidates the current resume against its original profile before browser use,
including historical rows without a receipt. Rejection becomes REVIEW_REQUIRED;
explicit preparation repairs it with a new revision, retaining prior bytes.

MJ-REF-010 adds a claim-preservation ledger to each validated generated revision
and its DOCUMENTS_VALIDATED audit receipt. The ledger records typed fact IDs,
protected field categories, and date/numeric token counts; it does not copy claim
text, token values, or guessable token hashes into logs. The immutable document
profile version and fact IDs bind the result to its saved source. Experience/education/certification fields are
protected as their complete approved source sentence, so employer, institution,
degree, and credential wording cannot be independently rewritten. Novel date or
numeric claims are rejected before staging publication, while exact comparison
blocks other unapproved edits. Keep/drop authority remains deterministic template
and explicit user fact selection; no AI relevance scorer or provider is called.
Entity tokenization beyond dates/numbers is not inferred: preserving the complete
typed fact sentence is the lossless boundary. Tests: unit/integration.test_document_validation,
tests.integration.test_spine, and tests.browser.test_document_history.

MJ-REF-003 adds deterministic Unicode-normalized whole-term avoidance to profile
preferences. Resume, cover-letter and reviewed answer generation blocks matching
content before publishing a revision or export; the safe error names only the
configured term and output path, never surrounding content. Current preferences
also gate downloads, document history and local mock-adapter use of older
revisions, so adding a term cannot leave prior conflicting output usable. The
avoid list is not copied into prompt/document contexts or audit payloads.
AI resume requests also validate the projected raw selected-fact and bounded
target-job fields against current avoid terms before encoding or provider use.
A match refuses the whole request without editing or dropping selected facts;
post-generation validation still blocks prohibited wording introduced by a provider.
Tests cover possessives,
partial-word false positives, Unicode, profile isolation, history preservation,
answer exports and browser-visible block reasons. No new database migration.

PDF output embeds Windows Arial or Linux DejaVu Sans (installed in the app
image). Font registration and rendering are serialized because ReportLab font
objects cannot be shared by simultaneous documents. Missing fonts, unsupported
glyphs/bidi direction and readback mismatches fail explicitly; this is not a
universal Unicode/shaping promise. No output silently substitutes characters.
Tests: unit/integration.test_document_validation; the integration cases also run
inside the actual app image in required hosted Verification. No new migration.

Generated revision comparison reads two explicit resume IDs under one application:
a known generic base and a known skill-tailored output. It checks TXT path bounds,
size, hash and exact immutable approved-fact/profile content before projecting
summary changes, bullet/fact changes, shared-fact reordering, recorded skill
matches, omissions/additions and contact changes. Fact identity, not text matching,
anchors the diff; duplicate/Unicode text and live-profile edits do not change it.
Missing snapshots/context or corrupt/unknown outputs produce an unavailable
response. The Applications and library history UI lets users choose revisions and
see the actual stored text while keeping downloads. No records or files mutate.
Uploaded original bases are also compared using bounded native extraction/offline
OCR, exact occurrence alignment, preserved original hashes and explicit uncertainty.
See uploaded_comparison.py and its real OCR runtime acceptance. MJ099 is accepted.
Tests: unit/integration.test_resume_comparison, browser.test_skill_order and the
PostgreSQL-backed hosted cli.ui_e2e comparison flow. No migration.

Explicit include_resume_contact=true adds saved phones, city/state/country and
LinkedIn/GitHub/portfolio links to the resume only. It defaults false and is carried
through the API and durable worker with the captured profile version. Full street
addresses and postal codes are excluded. Contact base/tailored/selected template
pairs preserve historical bytes and opt-out behavior. Rendering, assertion checks,
comparison and emphasis indexing share the same versioned header helper; no contact
line is classified as a career fact. History lists the included snapshot values.
Tests: integration.test_resume_contact_header, unit.test_pdf_url_fidelity and the
connected browser/hosted cli.ui_e2e contact opt-in and prior-revision checks.


Original document-action API URLs now use the existing durable worker path
(MJ-REQ-156). POST `/profiles/{profile}/resumes/{resume}/extract` returns 202
admission; optional `request_id` JSON preserves an explicit replayable intent.
Follow `/extract/queued/{operation_id}` for persisted pending-only suggestions.
GET `/profiles/{profile}/applications/{application}/uploaded-resume-comparison`
only reads an admitted comparison: it returns the durable state envelope and a
`result` only after atomic completion. Missing work returns 404; admit via POST
`/uploaded-resume-comparison/operations` with immutable revision IDs and request ID.
Both original cancel URLs reach persisted work across API instances. Historical
inline records remain readable in operation history; no new inline extraction
or uploaded-comparison work is admitted. Native parser and OCR children are
reaped on all exits, including raised worker cancellation/deadline fences.

MJ-REQ-269 adds the explicit CLI/service in cli.ai_resume and ai_resume.py.
It uses the configured resume-tailoring provider with protected runtime credentials
and synthetic-provider verification. Bounded private drafts are sealed by append-only
metadata audit receipts; uncertain calls are never automatically replayed. Exact
user review and current profile/job fences precede generation. Saved AI wording
provenance stays separate from deterministic rendering provenance and is verified
against original fact IDs and receipts on history readback. Cover letters remain
deterministic. See docs/AI_RESUME_DRAFTS.md for credential limits and usage.

MJ-REF-041 adds a local post-generation audit to each newly prepared resume.
`generation_context.jd_quality_audit` is schema version 1 and binds the saved
job ID/fingerprint, immutable profile version, application/document revision,
and DOCX/PDF/TXT hashes. Its `before` and `after` reports contain exact JD skill
term mentions mapped to the validated approved fact IDs, terms supported by
approved but omitted facts, source-supported terms removed by reviewed wording,
unsupported terms, and the candidate fact IDs. The report contains no career-fact
text. `interpretation` is
`EXACT_TERM_PRESENCE_NOT_QUALIFICATION`: a keyword occurrence is not evidence
that the applicant holds that qualification. Existing factual validation must
pass for both candidates before the report is persisted in `DOCUMENTS_VALIDATED`.

The service allows at most one local feedback regeneration pass. Feedback names
only missing JD terms and eligible fact IDs; the existing exact fact validator
must accept the result. Explicit fact selections and page-fit, role-lens, reviewed
rewrite or story constraints disable automatic additions. This audit currently
covers saved JD skill labels with exact whole-term matching; it does not score
semantic alignment or infer qualifications. It uses no external provider and
does not change application-submission policy. Tests: unit.test_jd_quality and
integration.test_jd_quality_audit.

MJ-REF-051 adds durable, immutable, versioned ATS compatibility profile storage
(`ats_compatibility_profiles` and `ats_compatibility_profile_evidence`) and
read-only profile-scoped GET routes under
`/profiles/{profile_id}/ats-resume-compatibility/` for registered profile
readback and selected-document evaluation, plus a Documents-screen panel. Profiles
are application-owned configuration registered through
`services.documents.ats_compatibility_registry.register_ats_compatibility_profile`.
One built-in generic profile (`mjobs-builtin-local-parser-1`) is served from code,
not stored: it describes only MJobs's own local parser, its ID and version are
reserved, and it is the generic fallback when no generic profile is registered;
the pure evaluator remains fail-closed UNKNOWN for stale, not-yet-effective,
malformed, mismatched-evidence or unsupported-provider selections. Responses show
local format/parser signals with evidence references, applicability, confidence,
limitations and the unchanged original document SHA-256; they never produce a
numeric employer hiring score and never mutate resume bytes or career facts. The
optional numeric value is the share of generic local format/parse signals
observed; it is withheld when an applicable signal is UNKNOWN, and a parser
resource-limit refusal counts as NOT_OBSERVED. The profile-list readback exposes
the supported ATS provider catalog, and the Documents panel lets a user evaluate a
selected document against either an explicit compatibility profile or an ATS
provider. Provider selection uses any registered provider profile, otherwise the
generic fallback, and unknown providers remain UNKNOWN. A native parser timeout
or start failure is reported as an UNKNOWN observation (and withholds the score)
instead of NOT_OBSERVED. The prerequisite MJ-REQ-112 remains PARTIAL. By owner
decision, vendor-specific resume profiles are moved to after 1.0; 1.0 ships only
the generic score labeled as compatibility with MJobs' own parser, and states
that it does not predict how any employer or vendor system reads a resume. No
vendor-specific score or compatibility claim is emitted, the Documents panel
does not expose a vendor selector, and there is no registration route or UI for
additional profiles.
Tests: unit.test_ats_resume_compatibility_462,
integration.test_ats_resume_compatibility_462_api,
integration.test_ats_compatibility_app_mount, and
apps/web/src/ats-resume-compatibility.test.tsx.
