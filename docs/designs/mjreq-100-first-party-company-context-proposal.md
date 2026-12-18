# MJ-REQ-100: first-party company statement proposal

**Status:** non-executable proposal for Coordination; no implementation or schema is authorized here.

## Proposal in brief

On the existing `VERIFIED_DOMAIN` branch of `refresh_company_source`, consider one bounded, structured `Organization.description` statement from the already fetched career-page response. Treat it only as attributed text from the employer's page, never as independently established truth. Persist it as a separate immutable company/source evidence snapshot, then let the cover-letter preview use it only when the exact current source, company, job, profile version, and content hash still bind. Missing, conflicting, ambiguous, or stale evidence is omitted while ordinary job collection continues.

This proposal does not change source authority, broaden network access, fetch another URL, retain a raw page, or promote user notes. `USER_REVIEWED`-only and candidate-homepage paths remain ineligible.

## Existing contract and gap

`services/company_discovery/monitoring.py::refresh_company_source` already fetches the approved `career_url` with the bounded client and checks the response URL. For the verified-domain path, `_lock_import_authority` locks and rechecks domain evidence, source, monitoring state, and operation before the import receipt. These are suitable existing fetch and transaction boundaries.

The durable data does not currently contain a company statement:

- `company_domains.evidence` stores identity proof and response hashes, not the employer response text.
- `posting_snapshots` stores immutable job-posting JSON and a hash; its typed job values are not a company profile statement.
- `company_contexts` is expressly constrained to `USER_PROVIDED` and `UNVERIFIED`. It must remain separate and unchanged.
- `source_version` fingerprints source configuration, while `_authority` checks verified-domain evidence. Neither is a fetched-content version.

The structured statement would be newly extracted from the in-memory career-page response already used by the verified refresh. There is no qualifying stored statement artifact to wire directly into preview today.

## Eligibility and extraction

Only attempt extraction when all existing refresh checks pass under `VERIFIED_DOMAIN`. Use only a structured `Organization` entity embedded in that exact response; do not crawl, resolve another URL, or use arbitrary page prose. Require an unambiguous organization name matching the current company name or a uniquely verified company alias, and require any structured `url`/`@id` supplied for the statement to be same-origin with the exact final response URL and within the current verified-domain proof.

Extract at most one `description` field, with a fixed size limit. Normalize deterministically: decode structured text, normalize Unicode to NFC, normalize line endings to LF, trim, and collapse runs of horizontal whitespace. Reject empty, oversized, malformed, or control-character content. Hash the normalized statement and separately record the response-byte hash. Do not retain response bytes, unrelated JSON-LD, scripts, or page markup.

If multiple eligible `Organization` entities produce different normalized descriptions, the organization identity is unclear, or the structured origin conflicts with the response origin, extract nothing. Identical duplicate entities may collapse to one statement by normalized hash. A later successful refresh with one different statement is a new historical version, not an in-place edit; two different statements claiming the same source version and fetch receipt are ambiguous and neither is selected.

Any displayed content must be attributed (for example, “The employer's official career page states: …”). A verified source establishes where the statement came from, not whether the statement is objectively true. Do not emit it as an unqualified MJobs fact.

## Evidence record and retention

Use a distinct append-only evidence snapshot, not `company_contexts`. A schema proposal should include:

- snapshot ID/version, `company_id`, and `company_source_id`;
- existing `source_version` plus a fingerprint of the exact verified-domain evidence used by `_authority`;
- requested career URL, canonical final response URL, and fetch timestamp;
- response-byte SHA-256, normalized statement text and SHA-256, a fixed statement kind, and extractor version/field path;
- source-authority marker fixed to `VERIFIED_DOMAIN`.

Do not add a mutable “current good” text column that overwrites history. Append only after a successful source refresh; identical content may be idempotent by snapshot identity. A failed refresh leaves prior snapshots intact. Readback omits an old snapshot when its source configuration version or domain-proof fingerprint no longer matches, the source is disabled, the job-to-source/company relation is not unique, a newer same-version record conflicts, or the snapshot exceeds the owner-defined freshness horizon. The prior record remains available as historical evidence even when omitted from a current preview.

## Producer and transactional placement

The producer belongs at the existing verified refresh boundary in `services/company_discovery/monitoring.py`: parse the already fetched `careers` response in memory after exact response-URL validation; do not add a fetch. Carry the candidate statement and response hash to the existing import transaction. Persist it only after `import_guard` has called `_lock_import_authority`, and alongside the successful import receipt, so the saved source version and domain-proof lineage are the same authority that admitted the job refresh.

Absence, parse rejection, or candidate ambiguity is an optional-evidence omission, not a source-refresh error and not a reason to skip otherwise valid job imports. Isolate optional evidence insertion from ordinary collection with a savepoint; only evidence-specific uniqueness/validation conflicts are converted to omission. Do not suppress a failed parent transaction or a lost source-authority check. Never publish a snapshot when the import guard detects stale source, domain, or operation authority.

The producer/storage scope belongs to the #391 / MJ-REF-021 company-intelligence work, with a dedicated backward-compatible append-only migration and separate evidence tests. Keep the already planned #456 then #454 schema sequence intact; neither contacts nor imported user career facts should own or be repurposed for employer evidence. The integration owner should sequence the #391 schema after those first schemas and establish its lock order before implementation.

## Preview and approval binding

Add a read-only source selector separate from `approved_company_context_for_job`. It may return a statement only when there is exactly one current eligible snapshot for the exact job's single `company-feed:<source_id>`, the source belongs to that job's `company_id`, and the source version plus verified-domain proof fingerprint still match. It must not fall back to cached job attributes or user-provided context when the statement is absent or invalid.

The returned preview and immutable reviewed-document generation context should bind the tuple:

`profile_id + profile_version + job_id + job_fingerprint + company_id + company_source_id + source_version + domain_proof_fingerprint + snapshot_id/version + statement_sha256`.

Keep `job_fingerprint`'s existing meaning as the job and its source-context fingerprint; include the selected statement reference/hash in that source-context portion, and bind `profile_id`/`profile_version` through the existing preview fields and approval checks. The text-only `preview_sha256` must not be treated as a provenance hash. Re-read the full tuple before returning the preview and persist it in the reviewed document generation context. In the approval transaction, preserve the existing lock order: profile, source/domain authority, job/postings, current evidence version, then application. Reselect/lock the selected evidence snapshot before comparing the preview fingerprint. A changed source, domain proof, snapshot version/hash, job-company binding, or profile version makes the preview stale and approval fails closed; missing or ambiguous current evidence merely omits the employer statement from a new preview. Keep the #1425 user-context behavior and labels separate.

## Focused synthetic acceptance oracles

1. A synthetic verified-domain refresh response with one matching same-origin `Organization.description` produces one normalized, hashed snapshot tied to the exact source version and domain-proof fingerprint; no raw response is stored.
2. Identical duplicate organization entities collapse deterministically; distinct descriptions, mismatched organization names, malformed/oversized structured data, and cross-origin metadata produce no statement and do not prevent the ordinary synthetic job import.
3. A changed source version, changed verified-domain evidence, disabled source, mismatched company/source/job, duplicate current candidates, or stale snapshot omits context on readback; the latest prior good snapshot remains byte-for-byte unchanged.
4. A preview includes only the uniquely bound statement, with exact source, snapshot, and statement hashes; another profile or job cannot reuse the result. A changed profile/source/job/snapshot between preview and approval rejects approval as stale.
5. User-provided reviewed context still reports `USER_PROVIDED` / `CONTENT UNVERIFIED`; it can never satisfy the first-party evidence selector.

## Reservations for Coordination

No executable changes were made. Once the #391 evidence schema and producer contract are accepted, the #101 consumer work should be assigned explicitly across `services/company_discovery/company_context.py`, `services/documents/cover_letter_preview.py`, `apps/api/cover_letter_preview.py`, and `services/documents/reviewed_cover_letter.py`, with focused unit tests and API/approval integration tests. Keep `tests/unit/test_cover_letter_preview.py` limited to deterministic selection, attribution, hash binding, and omission cases; do not claim implementation or runtime acceptance from this proposal.
