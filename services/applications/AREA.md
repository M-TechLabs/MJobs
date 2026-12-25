# Mock application adapter

Own the explicit local mock ATS headless two-page flow, upload integrity,
validation, intervention stop, dry-run and receipt-confirmed mock submission.
Interface: apply_mock(store, application_id, mock_origin, output_dir, submit=False).
Requirements: MJ-REQ-121, 124, 139, 145, 146, 148, 158, 208, 213.
Depend on domain policy, persistence and Playwright. One worker/browser at a time.
All HTTP/browser requests are restricted to configured mock origin. No real ATS
submission is implemented or enabled. Persist SUBMITTING before click; failed
receipt lookup yields SUBMISSION_UNCONFIRMED and never a blind retry. Persistent
browser sessions reside only in private output storage. Test:
python -m unittest tests.browser.test_mock_application.

Controlled local DRY_RUN preparation exposes owner-scoped cancellation and an
explicit acknowledged retry action. Admission serializes on the application and
admits at most one active controlled run, while replaying an existing request
keeps its identity. Retrying a saved input set requires the retry action, current
reviewed inputs and a fresh request ID; its immutable `retry_of` link preserves
the earlier attempt. Cancellation uses the shared durable worker fence and never
claims a receipt after cancellation. A completed receipt stays unchanged.
If a process exits after saving verification but before final operation completion,
cancellation preserves that receipt; lease recovery reuses it without reopening
the browser. The mounted UI can recover/cancel an active run even when the current route no
longer supports preview. All browser work remains on the local product fixture;
no employer interaction or submission is enabled by these controls.

The mock Playwright flow rechecks the durable operation's monotonic deadline and
cancellation after navigation and upload stages, and checks the deadline again
after the SUBMITTING reservation but before the irreversible submit click. The
worker exposes remaining seconds from that same monotonic deadline; browser
launch, navigation, every waiting locator action, Submit, and confirmation wait
are capped by the smaller of the remaining budget and their existing action cap.
Questionnaire preflight and receipt HTTP reads use the same operation check, so
an active GET can close on cancellation or deadline. If receipt verification is
cut short after a SUBMITTING reservation, persist SUBMISSION_UNCONFIRMED and
never retry submission.
The cancel API rejects cancellation after the reservation and requests
reconciliation. A missing post-click receipt remains SUBMISSION_UNCONFIRMED;
the browser does not blindly retry.

## Shared ATS knowledge (MJ-REQ-084)

`knowledge.application_adapter_knowledge(connection, route_id, operation_mode=None)`
reads existing route/company ATS identities without network requests or detection.
Exact provider/tenant matches take precedence over company-only hints; ambiguous
or weak discovery evidence requires review. Same-name companies are never joined.
Application detail and route APIs expose current metadata; document preparation
records the selected route's knowledge in its existing immutable audit event.
Hints neither rewrite application URLs nor authorize execution. Only explicit
mock routes in a bound FIXTURE workspace advertise the installed mock adapter.
For an exact saved ATS route whose provider and URL normalize through the
configured immutable adapter registry, the projection resolves that review-first
adapter's key and fail-closed capabilities; it never advertises submission, live
form interaction, document upload, or autofill. Other real providers report
UNSUPPORTED and external submission stays disabled. When a non-ATS route (for
example an aggregator route) was not labelled with its ATS provider, a unique
trusted company-discovery identity may validate an exact ATS URL through that
same registry only when the normalized provider and tenant match the discovery
record; route provider, tenant, URL, and authority are never rewritten.
Tests: `python -m unittest tests.integration.test_application_knowledge -v` and
`python -m unittest tests.integration.test_ats_knowledge_handoff_085 -v`.

## Workday fixture capability boundary (MJ-REQ-224)

The Workday adapter does not advertise fixture upload while its DOM inspection
and validation remain unavailable. Its direct upload entry point preserves the
caller's cancellation/deadline check, then returns the fixed
WORKDAY_FIXTURE_UPLOAD_UNAVAILABLE failure without reading Page, analysis or
prepared document inputs. This avoids inheriting a Greenhouse upload path whose
required Workday analysis cannot succeed.

Pure Workday markup review, dynamic-question metadata and the separately fenced
controlled rehearsal remain available under their existing contracts. They do
not prove this adapter's upload or the full seven-dimension application-adapter
requirement. Restoring live DOM inspection requires a renderer-independent
operation deadline and the preserved privacy/deadline regressions; delegating to
a parent locator timeout does not establish that bound.

## Application adapter 1.0 scope amendment (MJ-REQ-224)

Owner decision 2026-12-25: for 1.0, review hand-off to the user is enough for
BambooHR (#2136), Dayforce (#2137), generic HTML (#2138), iCIMS (#2139), Jobvite
(#2140), Oracle Taleo (#2141), SuccessFactors (#2142), Teamtailor (#2143) and
Workday (#2144). Automatic filling (field fill, upload, validation and
confirmation) is deferred to after 1.0 and is not met for these nine adapters;
their detection and review-handoff contracts remain in place without automated
action surfaces. The full seven-stage controlled-fixture proof remains required
for Ashby, Breezy, Greenhouse, Lever, Recruitee, SmartRecruiters and Workable.
The working requirement is amended in `docs/spec/areas/test_harness.md` while
the original source text remains unchanged.

## Reviewable Application Kit manifest (MJ-REF-054)

`GET /profiles/{profile_id}/applications/{application_id}/application-kit-manifest`
is a read-only preview of selected resume/cover-letter documents, the latest
reviewed answer export, and an eligible follow-up draft. `POST` on the same path
persists an immutable versioned manifest; identical retries reuse the latest
version and concurrent preparation serializes through the profile/application
lock without duplicating rows. Persisted versions are read through
`/application-kit-manifests/latest` and `/application-kit-manifests/{version}`.
Manifests bind the exact profile version, job snapshot fingerprint, artifact
IDs/versions, source-fact fingerprints, and review states; sensitive answer
values are never stored. Preparation only reports missing, unsupported, stale,
pending-fact, or sensitive items for review and always returns
`submission_authorized: false` and `send_authorized: false`. It never generates
documents, sends, submits, or changes application state.

## Oracle Taleo review-only adapter (MJ-REQ-122.L05)

`TaleoApplicationAdapter` (`provider="oracle_taleo"`) recognizes only
`https://<tenant>.taleo.net/careersection/<section>/jobdetail.ftl?job=<id>`
routes and projects supplied static form markup through the shared value-free
analyzer. Capabilities declare route normalization, form metadata extraction,
and human review for uncertainty only; document upload, mock fixture upload,
live form interaction, and submission are false and no action entry points
exist. Required, credential, sensitive, ambiguous, challenge-protected, and
custom-prompt fields remain in review; every non-empty label, aria-label, and
placeholder must normalize to a known contact prompt. Job search pages,
`application.jss`, `careersection.ftl`, nested or custom career domains, and
network fetch, browser interaction, or external submission are not implemented.
Bounded live read-only validation was NOT_RUN because this dispatch kept live
provider calls OFF. Tests: `python -m pytest -q tests/unit/test_taleo_adapter_contract_360.py`.

## Dayforce review-only adapter (MJ-REQ-122.L06)

`DayforceApplicationAdapter` (`provider="dayforce"`) recognizes only
`https://<environment>.dayforcehcm.com/CandidatePortal/<locale>/<tenant>` with
an optional numeric `/Posting/View/<id>` requisition and projects supplied
static form markup through the shared value-free analyzer. Capabilities declare
route normalization, form metadata extraction, and human review for uncertainty
only; document upload, mock fixture upload, live form interaction, and
submission are false and no action entry points exist. Required, credential,
sensitive, ambiguous, challenge-protected, and custom-prompt fields remain in
review; every non-empty label, aria-label, and placeholder must normalize to a
known contact prompt. Shared `jobs.dayforcehcm.com` boards, root
`/CandidatePortal` or `/CandidatePortal/apply` paths, custom career domains, and
network fetch, browser interaction, or external submission are not implemented.
Tests: `python -m pytest -q tests/unit/test_dayforce_adapter_contract_361.py`.

## Jobvite review-only adapter (MJ-REQ-122.L03)

`JobviteApplicationAdapter` (`provider="jobvite"`) recognizes only
`https://jobs.jobvite.com/<tenant>/job/<requisition>` (optional `/apply` and
tracking query, canonicalized to the job URL) and projects supplied static form
markup through the shared value-free analyzer. Capabilities declare route
normalization, form metadata extraction, and human review for uncertainty only;
document upload, mock fixture upload, live form interaction, and submission are
false and no action entry points exist. Required, credential, sensitive,
ambiguous, challenge-protected, and custom-prompt fields remain in review; every
non-empty label, aria-label, and placeholder must normalize to a known contact
prompt. Free-form textareas and non-contact or unsupported input controls remain
in review even with known contact prompts, and markup with unsupported raw-text
containers fails closed. No network fetch, browser interaction, or external
submission is implemented. Bounded live read-only validation was NOT_PERFORMED_SITE_RULES:
the merged terms/robots review
(`docs/evidence/2026-12-24-mj-req-122-l03-jobvite-live-read.json`) refused any
automated read because Jobvite's terms bar scraping and robots.txt was
unavailable (HTTP 404). Tests:
`python -m pytest -q tests/unit/test_jobvite_adapter_contract_358.py`.

## SuccessFactors review-only adapter (MJ-REQ-122.L04)

`SuccessFactorsApplicationAdapter` (`provider="successfactors"`) recognizes only
`https://<label>.successfactors.<com|eu|de>/career?company=<company>` (optional
`career_job_req_id` becomes the canonical requisition) and projects supplied
static form markup through the shared value-free analyzer. Capabilities declare
route normalization, form metadata extraction, and human review for uncertainty
only; document upload, mock fixture upload, live form interaction, and
submission are false and no action entry points exist. Required, credential,
sensitive, ambiguous, challenge-protected, and custom-prompt fields remain in
review; every non-empty label, aria-label, and placeholder must normalize to a
known contact prompt. Free-form textareas and non-contact or unsupported input
controls remain in review even with known contact prompts, and markup with
unsupported raw-text containers fails closed. Legacy `/careersection/` paths,
custom career domains, and
network fetch, browser interaction, or external submission are not implemented.
Bounded live read-only validation was NOT_PERFORMED_SITE_RULES: the merged
robots review
(`docs/evidence/2026-12-24-mj-req-122-l04-successfactors-live-read.json`)
refused any automated read because sap.com robots.txt disallows all paths for
generic clients and no visitor terms were found, so no tenant host was
contacted. Tests:
`python -m pytest -q tests/unit/test_successfactors_adapter_contract_359.py`.
