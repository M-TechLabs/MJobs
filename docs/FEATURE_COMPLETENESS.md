# Historical feature-completeness notes (not the current tracker)

> **CURRENT STATUS:** Read the [generated progress dashboard](PROGRESS_DASHBOARD.md) and its [batched-refresh policy](PROGRESS_TRACKING.md). The old numbers below are dated historical snapshots and must not be cited as current. Only the integration owner refreshes the dashboard after an accepted batch or changed session closeout, not on every turn.

## Multilingual UI and generated-material support

MJ-REF-009 / issue #379 meets its five acceptance criteria in local synthetic and headless Chromium tests on exact code candidate `3056e77b31499bd8ce502e7da84886eca36d9327` (protected main `c90cb6d0a014fa2e704ddd369671bdc349fe8265`, preserved candidate `e2c16842fdfd16995ff4be063a4af517c522e434`, and the Unicode NFC search-fold fix): the shared English/Spanish catalog and LocaleProvider/useLocale boundary localize the app shell, Documents screen and children, navigation, dashboard, automation and resume-workspace export/revision copy; source and generated-document languages are stored explicitly in document generation context, per-revision resume metadata and DOCX/PDF language tags; Unicode parsing, JSON/CSV export, NFC/NFD equivalent search and document exports preserve authoritative text; and es-MX headless Chromium tests verify Documents locale switch/reload/fallback, Spanish generated-document download readback and resume-workspace saved-revision readback/export/failed-PDF behavior. Executed local evidence: focused #379 Python 25 passed with 12 guarded PostgreSQL skips and 25 subtests; affected resume-workspace Python 54 passed with 151 subtests; Unicode/search Python 230 passed with 564 subtests; locked web Vitest 151 passed, plus typecheck, production build and targeted eslint; headless Chromium 5 passed with 6 subtests in the shared slot-3 lease. The reference matrix and this report are updated; no machine translation or translated generated prose is claimed, and additional heavy UI screens outside the documented localized paths remain English. Hosted CI / required, PR CI secret scan, fresh independent non-author review of this new head, draft publication, merge and integration-owner closure remain pending. [Acceptance evidence](evidence/2026-12-28-mj-ref-009-multilingual-acceptance.json).

## Company intelligence and advisor workspace with revision history

MJ-REF-021 / issue #391 meets its five functional acceptance criteria on tested current `origin/main` revision `ebc5f98ac282849cf04cdb13198861c9dbb7a55c` (includes merged PRs #2042/#2044): the profile-scoped company workspace read model and mounted UI panel, grounded generated company profile with `employer_statement` provenance, immutable source-snapshot/hash revisions where failed refresh preserves the approved revision, restore-as-new-pending-proposal history with relevant-job "why this fits" provenance, and the read-only advisor company milestone report. Executed evidence on that revision used a clean `npm ci` lockfile install and build (locked Vite 8.4.4): 58 Python integration tests with 12 subtests, 29 focused Vitest tests across 4 files, and 3 connected headless Chromium browser witnesses passed. A supplementary headless synthetic local throwaway loopback instance (clean-built `apps/web/dist` + uvicorn + temporary SQLite + synthetic first-party/provider fakes) served `/health` 200, `/__deployment` at the exact tested commit and the SPA, exercised the full workspace/generated-context/advisor browser journey with zero external requests, and correctly reported `/ready` 503 degraded without Redis/workers; its temporary directory was removed and port closed. This reference matrix and report update satisfies the guardrail; the matrix result stays PARTIAL because real live-deployment acceptance and a PostgreSQL/Redis connected workspace run remain NOT_RUN and require an authorized deployed exact-revision stack with healthy PostgreSQL/Redis/workers and deployment identity plus the synthetic journey against that deployment. [Evidence](evidence/2026-12-24-mj-ref-021-company-workspace-acceptance.json).

## Browser companion capture and assisted apply

MJ-REF-018 meets all five issue criteria for #388 in local synthetic tests on current protected main. The separately built MV3 Chrome/Edge side panel uses only `activeTab`, `scripting`, `storage` and `sidePanel`, connects only to an explicit loopback MJobs origin, captures or scans only after explicit user action, resolves one exact canonical MJobs job, shows count-only current material availability plus read-only verified saved resume draft review, and assists only reviewed blank standard contact fields without sensitive/legal prompts, application preparation or any submit action. Build/package produced the 7-file ZIP and documented local install/update path; companion Node tests passed 76/76, synthetic browser proofs passed 2/2, and the combined Python regression passed 93 tests with 103 subtests. Live branded Chrome/Edge unpacked install, real employer pages and real multi-panel IndexedDB concurrency remain NOT_RUN. [Acceptance evidence](evidence/2026-12-19-mj-ref-018-browser-companion.json). Closes #388.

## Offline-safe browser companion and shared semantic form mapper

MJ-REF-019 meets all five issue criteria for #389 in local synthetic tests on current protected main. One versioned contract (`contracts/semantic_field_taxonomy.v1.json`) is loaded by the Python Playwright form analyzer/adapters, imported by the web browser-safe mapper and embedded read-only into the companion build. Offline name fill is opt-in, profile/generation/revision-bound in IndexedDB, bounded by the contract's 24h/32-entry/64 KiB limits, limited to verified approved unedited offline-allowed standard fields, excludes sensitive fields, and rescans conditional fields after fills. The existing backend-online approved Answer Bank path supplies saved-answer suggestions only through review gates (sensitive questions refused/review-gated); this relies on the pre-existing MJobs web/API review path rather than a new companion-side online suggestion producer, and no live LLM provider call is added or claimed. Node tests passed 76/76, synthetic browser proofs 2/2, combined Python regression 93 tests/103 subtests, and web mapper/answer-bank Vitest 155/155. Live branded browsers, real IndexedDB multi-panel concurrency, real employer pages and live LLM providers remain NOT_RUN. [Acceptance evidence](evidence/2026-12-19-mj-ref-019-offline-mapper.json). Closes #389.

## Desktop watchdog and non-admin auto-start

MJ-REF-027 meets all five issue criteria for #397 in local synthetic tests. The opt-in `Set-MJobsUserStartup.ps1 -Action OptIn -IncludeWatchdog` path adds a hidden, detached, non-elevated user-session watchdog line (default off; OptOut removes it), `tools/maintenance/desktop_watchdog.py` checks loopback `/health` and `/ready`, restarts only allow-listed owned Compose application services with bounded backoff and a persisted retry cap, stores secret-free state and last restart reason, leaves Compose restart policy untouched, and prevents duplicate supervisors with an OS file lock. On protected main `2d856dc03beb047da48b42efa153df95188a8e2c` the watchdog suite passed 34/34 and the startup watchdog subset passed 6/6; real Windows sign-in/Docker runtime proof and hosted CI remain NOT_RUN. [Acceptance evidence](evidence/2026-12-19-mj-ref-027-desktop-watchdog.json). Closes #397.

## Read-only Gmail verification

MJ-REF-023 meets all five issue criteria in local synthetic tests. Gmail reads use the exact read-only scope, fetch minimal headers before selected bodies, and show candidates for the user to review without changing the mailbox or continuing an application. The scan audit retains counts. The current product revision passed 26 Python and mounted Chromium checks, including the false-positive regression. The unchanged web source passed eight focused frontend checks and the offline production build. Live Gmail and OAuth qualification remain pending. [Acceptance evidence](evidence/2026-12-13-mj-ref-023-gmail-verification-acceptance.json)

## Privacy and data-flow policy on 2026-12-14

The Activity retention panel exposes a versioned, read-only policy for six named data flows. It identifies configured storage, isolated sessions and server-managed encrypted credentials, when source requests, AI scoring and Gmail traffic can occur, their destination and data categories, and where retention is unknown. The panel distinguishes the policy from active integration settings. Scoped, synthetic mounted validation passed. [Acceptance evidence](evidence/2026-12-14-mj-ref-042-data-flow-disclosure.json)

## Preserved October 7 snapshot

# Current feature accounting — 2026-10-07

64 PASS / 76 PARTIAL / 226 NOT_RUN across 366 original requirements; no original requirement status changed. Reference requirements: 12 PASS / 1 PARTIAL / 46 NOT_RUN across 59. The bounded combined synthetic journey passes locally; full release remains NOT_RUN. See [the current dashboard](PROGRESS_DASHBOARD.md) and [local-only delivery policy](GITHUB_WORKFLOW.md).

## Local reference-scope verification — 2026-10-07

MJ-REF-004 / issue #374 passes locally: the explicit fictional mock ATS publishes bounded structured question metadata; required questions map to approved facts/answers, minimal profile paths, prepared documents, or the deterministic application ID; unsupported or unmapped questions return UNKNOWN; missing required values return FAIL with the exact question and missing IDs. The adapter persists timestamped value-free evidence, re-reads metadata before browser launch, blocks on missing/stale data, and displays unresolved questions in the application detail UI. The local full suite passed 628 tests, the exact-candidate focused browser/API suite passed 18 tests, the frontend production build passed, and repository validators passed. Only the mock fixture supports automation; real ATS integrations and hosted verification remain NOT_RUN, external submission remains OFF, and no original requirement or release status was promoted. Evidence: `docs/evidence/2026-10-06-ats-question-preflight.json`.

MJ-REF-037 / issue #407 passes local governance acceptance: seven reference repositories are pinned to exact commits and commit dates; each license file is bound to its Git blob SHA and immutable source URL, including AutoApply's PolyForm Noncommercial terms and AIHawk/invisible_playwright_mcp's historical AGPL-3.0-to-MIT lineage. A clean-room policy prohibits source copying without exact-ref compatibility/attribution review and bans CAPTCHA, stealth, anti-bot, fingerprint, MFA, credential, access-control, proxy/block, and rate-limit circumvention independent of license. Material inspirations are mapped to MJobs issues and evidence; the PR template, local checklist, third-party notices, and deterministic registry validator are checked in. Six focused unit tests, the combined skill/provenance tests (19 total), catalogue/progress validators, and diff whitespace checks passed. No third-party code/assets were intentionally incorporated. This is process/provenance evidence, not legal approval; hosted checks/reviews and release acceptance remain NOT_RUN. Evidence: `docs/evidence/2026-10-06-reference-provenance.json`.

MJ-REF-005 / issue #375 passes locally: all seven AI tasks expose an explicit per-task no-provider mode and explanation through the profile-scoped settings API and connected UI. Deterministic matching and factual resume/cover-letter preparation remain available with every configured AI task disabled; a provider-call trap rejects accidental inference, and document provenance retains approved fact IDs and the current profile version. Free-form answer generation and company summaries are explicitly UNAVAILABLE without a provider. The complete local Python suite passed 889 tests with one optional PostgreSQL test skipped; the frontend build, 63 frontend tests, two connected browser tests, and repository validators passed. Hosted Actions/review and live PostgreSQL were NOT_RUN under local-only policy; external submission remains OFF. No original requirement status or denominator changed. Evidence: `docs/evidence/2026-10-07-no-ai-fallback.json`.

## Historical implementation snapshots

# MJobs Feature Completeness


## Current reconciliation: 2026-10-04

The current merged source of truth is `planning/CAPABILITY_MATRIX.json` on `main` at `5c5bb565b949746117c3cacb017bdb98f7de171a`.

- Original requirements: **60 PASS / 67 PARTIAL / 239 NOT_RUN** (366 total).
- Reference requirements: **1 PASS / 0 PARTIAL / 58 NOT_RUN** (59 total).
- PR queue: **26 integrated/accepted / 4 partial-or-draft / 120 queued** (150 total).
- Full-spec release readiness: **NOT_RUN**.
- Open GitHub PRs at reconciliation time: **0**.
- Local/uncommitted Codex work is tracked separately and is **not counted as merged progress**.

For the colored domain-by-domain and priority-by-priority view, PR-queue progress, active local work, and known defects/limitations, see [PROGRESS_DASHBOARD.md](PROGRESS_DASHBOARD.md).

Historical observations below retain their original counts and pending-publication statements as evidence snapshots; they are not present-day status.

Updated: 2026-10-04

## How to read this
This report intentionally separates the original MJobs product specification from later reference-project inspiration.
A percentage is a navigation aid, never a release claim. Only evidence-backed PASS counts as complete.

## Original specification
- Catalogue items: **366**
- PASS: **60** (16.39%)
- PARTIAL: **67** (18.31%)
- NOT_RUN: **239** (65.30%)
- Full-spec state: **PARTIAL**
- Release readiness: **NOT_RUN**
PASS counts complete requirement items, not the fraction of source code implemented. Many requirements span multiple product capabilities; the repository does not turn partial evidence into completed requirements.

## Current verified implementation spine
- MJ-REQ-055/056/071/076 remain PARTIAL after reviewed periodic employer-feed monitoring, atomic multi-profile matches/receipts, authorization and cancellation guards, broken-feed rediscovery, and Sources controls. 419 Python tests,33 frontend tests/build and isolated PostgreSQL17 validation pass. MJ-REQ-077 remains NOT_RUN; provider migration is not implemented. Exact-head hosted CI is pending publication (`docs/evidence/2026-10-04-company-source-monitoring.json`).
- MJ-REQ-083 is PARTIAL: durable source-quality observations and bounded, explainable API scores pass309 Python tests,17 frontend tests/build and isolated PostgreSQL17 migration/restart proof. Application-link accuracy and quality-backed duplicate selection remain incomplete (`docs/evidence/2026-10-03-source-quality-observations.json`).
- Reviewed PDF/DOCX/TXT resume suggestions, grouped contact/preferences and named base-resume history passed local browser/API and PostgreSQL fixture acceptance. Imported facts remain pending; OCR, LinkedIn import, automatic preference filtering and full structured career chronology remain incomplete (docs/evidence/2026-10-03-resume-driven-profile.json).
- Durable PostgreSQL/Redis worker architecture and migrations
- Local mock discovery -> company/ATS -> job -> match -> factual document -> application -> confirmation path
- Connected local UI and persistent tracker
- Public read-only Greenhouse discovery with provenance
- Factual PDF/DOCX generation and revisions
- Restart/outage recovery and duplicate-submission protection
- Evidence-linked, atomic implementation milestone journal with reload, failed-write preservation, and remote CI evidence (MJ-REQ-008 PARTIAL; `docs/evidence/2026-09-30-ci-428.json`)
- Separate personal operation mode blocks fictional actions at the API and worker; fixture verification remains available. Direct Compose defaults to PERSONAL without the fictional mock service. Both exact-head CI runs passed actual fixture mock and personal no-mock service checks, isolated personal Chromium, and live public read/browser proof of 21 jobs; an earlier optional provider read timed out. MJ-REQ-009 remains PARTIAL (`docs/evidence/2026-09-30-ci-428-compose-isolation.json`).
- A database identity slice binds each empty database to FIXTURE or PERSONAL and refuses startup or worker claims against a conflicting or nonempty unbound database. Legacy data is preserved for explicit snapshot-matched owner adoption. Local 91-test and temporary SQLite migration checks passed; both exact-head CI runs passed explicit PostgreSQL revision and stored-mode assertions, fixture recovery and separate personal Chromium/public-read proof (`docs/evidence/2026-09-30-ci-428-workspace-identity.json`). MJ-REQ-009 remains PARTIAL.
- The preferred technology stack is PASS for MJ-REQ-011 after both deployed CI runs exercised the pinned Python/FastAPI/SQLAlchemy/Alembic, TypeScript React/Vite, PostgreSQL, Redis/RQ, Playwright Chromium and Compose paths. The broader product architecture MJ-REQ-010 is PARTIAL pending global/company discovery, fuller resolution/deduplication, AI and supported real ATS services (`docs/evidence/2026-09-30-architecture-stack-reconciliation.json`).
- A first-class source adapter interface and provider-independent collection path are PASS for MJ-REQ-016. Greenhouse remains the only production adapter. A synthetic two-company batch verifies distinct employers can reuse a requisition without overwriting posting provenance. The documented API-first collection strategy is PARTIAL for MJ-REQ-018 pending broader production source coverage. Both exact-head CI runs deployed the source worker and personal browser, read 21 public Greenhouse jobs and made zero external application requests (`docs/evidence/2026-09-30-ci-429.json`).
- Three independent RQ consumers for application browser, document, and discovery work, plus matching Compose configuration and live readiness, establish MJ-REQ-012 PASS. A Docker Desktop relaunch exposed missing PostgreSQL/Redis restart policies; the existing local stack was repaired in place and a fresh isolated PERSONAL deployment passed first-run, Chromium, restart-policy and stored-profile relaunch checks (`docs/evidence/2026-09-30-pr004-local-restart.json`). Both earlier implementation-head CI runs passed fixture/personal Compose, Python/frontend, Chromium, recovery and public source checks, with twelve retained artifacts (`docs/evidence/2026-09-30-ci-430.json`).
- Offline PostgreSQL and document backup with SHA-256 manifest verification and fresh-project restore passed local FIXTURE and PERSONAL Docker exercises. A queued fixture operation recovered with fresh Redis; a personal prepared real-job tracker entry and public posting provenance survived. Restores refused occupied targets, checked exact document inventory, reached readiness and kept external submission disabled (`docs/evidence/2026-09-30-pr004-backup-restore-local.json`).
- Fresh direct PERSONAL Compose startup migrated PostgreSQL and passed connected Chromium upload of a synthetic PDF. Profile-scoped PDF/DOCX/UTF-8 TXT originals are stored unreviewed, bounded and checksum verified; uploading does not approve CareerFacts. A fresh-project restore retained the original bytes and metadata, and a pre-upload PERSONAL archive migrated without losing one profile or 21 jobs. MJ-REQ-013/014/090/167/168/173 remain PARTIAL: native extraction/review, protected host configuration, physical host restart and complete acceptance are open (`docs/evidence/2026-09-30-pr004-upload-restore-local.json`).
- Typed source capabilities/policy, persistent scheduled search profiles, and a database-only scheduler are PASS for MJ-REQ-019..021; MJ-REQ-022 remains PARTIAL for broader search-profile lifecycle coverage. A fresh isolated Compose deployment, previous-schema PostgreSQL upgrade, headless UI flow and three durable public Greenhouse scheduler operations passed; 21 jobs remained healthy and no external application request occurred (docs/evidence/2026-10-01-source-policy-scheduler.json).
- Deterministic structured query semantics, location/work-arrangement filtering, remote restriction classification and employment-type normalization are PASS for MJ-REQ-023..026. Search profiles persist include/exclude title, required/optional/excluded keyword, exact phrase, technology alias, company, location, remote-region and coordinate-backed radius criteria; radius filtering refuses to invent geocodes. Focused, affected and 120-test full Python suites passed with catalogue/progress validation (docs/evidence/2026-10-01-search-semantics.json).
- Experience-level normalization, salary parse/filter semantics and date filtering are PASS for MJ-REQ-027..030. Original seniority phrases are preserved, compensation provenance stays distinct, unknown periods/dates remain unknown, and canonical jobs persist true provider-reported posted times separately from MJobs first/last-seen timestamps. The focused 29-test slice and 126-test full Python suite passed (docs/evidence/2026-10-01-experience-salary-date.json).
- Normalized skill filtering/taxonomy, conservative title normalization and education-requirement parsing are PASS for MJ-REQ-031..034. Alias matches retain original wording, no technology is globally required, short aliases avoid common-word false positives, title families avoid unrelated administrator over-collapse, and required/preferred/equivalent education language remains distinct. The focused 41-test slice and 133-test full Python suite passed (docs/evidence/2026-10-01-skill-title-education.json).
- Experience-year requirements, certification strength, clearance level and work-authorization statements are PASS for MJ-REQ-035..038. Parsers preserve matched wording and local clauses; search profiles can explicitly exclude clearance/work-authorization requirements without inferring the user's own status. The focused 40-test slice and 145-test full Python suite passed (docs/evidence/2026-10-01-requirement-parsing.json).
- Explicit user negative filters are PASS for MJ-REQ-039. Jobs retain evidence for on-call, night shift, 1099, commission, door-to-door, clearance, mandatory relocation and stated travel percentage; profiles exclude only conditions the user selects, and unknown travel is never guessed. The focused 45-test slice and 150-test full Python suite passed (docs/evidence/2026-10-01-negative-filters.json).
- Canonical job normalization, raw-source provenance, canonical-job versus posting separation, and application-route separation are PASS for MJ-REQ-040..043. Each raw posting now stores source URL, application URL, source job ID, fetch timestamp and untouched provider payload separately from the canonical view; multiple postings can reference one canonical job while a single underlying route remains singular. A previous-head database with existing posting data migrated/backfilled without raw-data loss, and the focused 24-test plus 154-test full suite passed (docs/evidence/2026-10-01-canonical-job-provenance.json).
- Strong dedupe identifiers, corroborated company identity, normalized-title comparison and cheap normalized-hash/trigram description similarity are PASS for MJ-REQ-044..047. Company-name similarity alone never establishes identity, ambiguous candidates are not auto-merged, and exact normalized descriptions avoid expensive fuzzy work. The focused 10-test slice and 161-test full Python suite passed with catalogue/progress validation (docs/evidence/2026-10-01-dedupe-strong-signals.json).
- Boilerplate-resistant similarity, explainable configurable dedupe confidence, persistent ambiguous-review decisions, and first-party value precedence are PASS for MJ-REQ-048..051. MERGE is stored as approval rather than an immediate destructive collapse, NEVER_MERGE is sticky, verified employer/ATS values outrank aggregator disagreements while all provenance remains visible, and populated downgrade refuses to discard review decisions. The focused 16-test slice, 167-test full suite, and Alembic migration/refusal proof passed (docs/evidence/2026-10-01-dedupe-review-precedence.json).
- Every duplicate source posting remains inspectable and genuinely distinct application destinations are planned without repeated submission to the same underlying requisition, establishing PASS for MJ-REQ-052..053. A durable route-choice ledger supports this route, employer site, default, and all-distinct modes while retaining one canonical application history; redirect aliases for one requisition collapse to one planned destination. The focused 19-test slice, 173-test full suite, and Alembic migration/refusal proof passed (docs/evidence/2026-10-01-multi-route-provenance.json).
- MJ-REQ-057 company identity resolution and MJ-REQ-058..059 verified alias/domain data are PASS; MJ-REQ-054..056 and MJ-REQ-060..061 remain PARTIAL. The PR-016 fixture flywheel, verified-only identity matching, evidence-ranked domain candidates and corroborated fixture career-page discovery passed 16 focused and 189 full Python tests, PostgreSQL migration and isolated Compose operation acceptance. Production ATS/domain-source acquisition, automatic trigger wiring and sitemap fetching remain open; discovery fetch targets are allowlist-, same-origin- and redirect-checked (`docs/evidence/2026-10-01-company-alias-domain-career-discovery.json`).
- Real external submission remains disabled
- GitHub Actions passed the final #367-#370 PR heads and the connected UI, mock application, and restart recovery workflow; see `docs/evidence/2026-09-30-ci-370.json`
- Optional provider-neutral company search and evidence-based ATS detection now cover all 22 named host families and synthetic custom-domain ATS embeds. MJ-REQ-062, 063 and 065 are PASS; MJ-REQ-064 is PARTIAL because HTML-signature and network-observed public-endpoint detection remain open. Search stays disabled unless a provider is injected; no production search or ATS site was contacted (`docs/evidence/2026-10-01-ats-detection-search.json`).

- MJ-REQ-066..069 are PASS: ATS tenant identifiers/evidence, independently persisted company job sources, canonical distinct multi-portal identity, and explicit parent/subsidiary links with cycle prevention. The 41-test focused slice and 210-test full suite passed; SQLite legacy-row preservation/downgrade refusal and isolated PostgreSQL upgrade from cb72f9041d6a to e14ac893620f passed. Browser acceptance is not applicable; no live employer or application submission was performed (`docs/evidence/2026-10-02-ats-tenant-source-hierarchy.json`) PR #446 passed both required workflows on its exact final head and merged to main as `b096b868`.

- MJ-REQ-070..073 remain PARTIAL after same-origin RSS/Atom/JSON Feed detection, bounded validation, automatic CompanyJobSource enrollment, and immediate normalization/persistence of feed jobs with routes, raw snapshots, and profile skill-mention matches. The 49-test focused slice and 218-test full Python suite passed. Provider-specific ATS endpoint precedence/scheduling and the complete aggregator-trigger-to-feed-only-job acceptance path remain open (`docs/evidence/2026-10-02-company-machine-readable-feeds.json`).

## Reference-project gap catalogue
Canonical issues: **MJ-REF-001 through MJ-REF-059**.
These are additive ideas discovered by comparing JobSpy, CareerWeaver, Resume Matcher, AutoApply,
Personal JobPilot, ResuMorph and AIHawk.

Reference gaps must be reported separately from the original 366 requirements:
- PASS: 1
- PARTIAL: 0
- NOT_RUN: 58

When implementation overlaps existing MJobs behavior, the reference issue still requires its own acceptance evidence
before it becomes PASS. Closing a reference issue must never auto-close an original MJ-REQ issue or vice versa.
## Completion surfaces that should appear in the repository/UI
1. **Original Spec** — PASS / PARTIAL / NOT_RUN / blockers across 366 MJ-REQ items.
2. **Reference Gaps** — PASS / PARTIAL / NOT_RUN across 59 MJ-REF items.
3. **Current Milestone** — evidence-backed vertical slice currently usable.
4. **Release Readiness** — independent acceptance gate, never inferred from a percentage.
5. **External/Environment Blockers** — visible separately so a blocked integration cannot masquerade as product failure.

## Update rule
Whenever a PR changes requirement evidence, update the relevant matrix and this summary from machine-readable state.
Do not hand-edit percentages without reconciling evidence.

- Company-source watch origin and API are persisted; automatic refresh preserves USER_WATCHED and priority. This source-level slice is PARTIAL for MJ-REQ-075; outcome-based ranking (074) and periodic source/ATS migration revalidation (076–077) remain open (`docs/evidence/2026-10-02-company-source-watch-and-priority.json`).

## MJ-PR-022 local checkpoint
The Companies/Sources view now exposes source-specific counts, confidence/review status, verified-domain-only identity, bounded provenance, and persistent pin/watch/enable controls. Automated refresh preserves pins and disabled state. An isolated real-browser test exercised the controls and reload at desktop/mobile sizes. REQ-078..081 remain PARTIAL: historic unlinked provenance, confidence review resolution, production company discovery, Run Now/Rediscover/Verify/Edit and scheduling are still incomplete. Evidence: `docs/evidence/2026-10-02-company-source-confidence-and-view.json`. Local Docker deployment is BLOCKED_ENVIRONMENT; the Linux engine named pipe is unavailable.

## MJ-PR-023 activity slice
Recent source-linked discovery/import activity is now readable without opening raw diagnostics. Missing counts and timestamps remain unknown, inconsistent counts need review, and imported counts are not presented as verified active/eligible openings. The browser proof starts with the real feed import service, persists its audit event, and displays the resulting history through the API. MJ-REQ-082 remains PARTIAL; source quality scoring and ATS knowledge reuse remain NOT_RUN. Evidence: `docs/evidence/2026-10-02-company-discovery-activity.json`. Parent PR #449 exact-head hosted CI is recorded in `docs/evidence/2026-10-02-ci-449.json`; local Docker availability remains separate.

## Live delivery reconciliation — 2026-10-03

Original requirements: 48 PASS, 72 PARTIAL, 246 NOT_RUN (366 total). Reference requirements: 0 PASS, 0 PARTIAL, 59 NOT_RUN. Release readiness remains NOT_RUN. The 17 approved commercial additions are issues #454–#470 and do not change original requirement completion.

PR #453 merged as `de9b058031d6db3aace9c56eebf7e5fd4aff695d` after exact-head CI and a fresh 256-test regression run. Its career-profile scope remains PARTIAL. PR #452 is being integrated with that mainline. Docker availability was rechecked successfully (29.8.1); older unavailable-pipe notes above are historical observations, not the current environment state.

## Resume upload integrity continuation

Identical bytes uploaded under different valid PDF/TXT names now retain one authoritative original and version, including concurrent calls. API metadata and download checksums agree. SQLite/API regression and isolated PostgreSQL concurrency/reopen proof passed; MJ-REQ-090/094 remain PARTIAL. Historical orphan files are preserved, and general crash/rollback reconciliation remains open. Evidence: `docs/evidence/2026-10-03-resume-upload-integrity.json`.

## Authoritative source values — 2026-10-03

PR473 source-quality observations merged after exact-head CI. Duplicate postings now retain immutable normalized candidates and their observed origins; verified authority precedes measured quality when choosing the canonical job details. Matching uses the selected coherent bundle. The UI explains source disagreements and requires explicit preserved-route review when a changed source URL conflicts with an existing application target. Actual browser,322-test regression and PostgreSQL concurrency/restart evidence passed. MJ-REQ-083 remains PARTIAL because application-link accuracy still lacks a bounded verification workflow. Evidence: `docs/evidence/2026-10-03-authoritative-source-values.json`.

Current original accounting:48 PASS,73 PARTIAL,245 NOT_RUN (366 total). Reference accounting:59 NOT_RUN. Release readiness:NOT_RUN. PR452/453/471/472/473 are integrated; earlier active-PR and Docker-unavailable statements are historical snapshots.

## Public company discovery prerequisite — 2026-10-03

The PERSONAL Companies/Sources screen now accepts a company and HTTPS website, queues a durable worker, and imports supported same-site feeds with source identity visibly unverified unless qualifying domain evidence already exists. The production client uses bounded public HTTPS; unsupported redirects, robots denial, unsafe destinations and response limits fail closed. Browser/API/worker feed proof uses controlled responses; a separate unmocked documentation-page GET proves real transport only. MJ-REQ-054/060/070..073 remain PARTIAL; no completion counts change. Application-link accuracy, automatic useful-job discovery triggers, broader ATS enumeration and scheduling remain required. Evidence: `docs/evidence/2026-10-03-public-company-discovery.json`.

## Sampled public-feed link evidence - 2026-10-03

PR475 is merged at `5a082f26a34765be32cd6c0c726c957b242b72a7`; its exact-head PR and push CI passed. Public-feed refreshes now sample up to five accepted posting identities through the existing bounded client and retain candidate/snapshot-bound observations. The Companies/Sources view distinguishes declared identity matches, HTTP not-found/gone observations, UNKNOWN results and unsampled rows. This is evidence of page-declared identity, not proof of a working application form, employer identity or every job link. MJ-REQ-083 stays PARTIAL pending broader provider/link acceptance. Original accounting remains 48 PASS, 73 PARTIAL, 245 NOT_RUN; reference accounting remains 59 NOT_RUN; release readiness remains NOT_RUN. Evidence: `docs/evidence/2026-10-03-application-link-evidence.json`.

## Durable company-discovery requests

PR476 is merged at `8240e471260ebeb60bde9932368651da410f3148` after exact-head PR and push CI. Configured-source intake and rescoring now persist coalesced unseen-company/high-match requests atomically with jobs, matches and the outbox. Qualified employer-domain evidence permits automatic bounded discovery; other origins require website review in Sources and do not establish identity. Request revisions, source enablement and domain proof are rechecked before worker reads. Fresh source changes preserve previous operations; verified direct feeds do not recursively rediscover themselves. MJ-REQ-054/056/060 remain PARTIAL pending remaining triggers, domain acquisition, provider breadth and monitoring. Original counts remain 48 PASS,73 PARTIAL,245 NOT_RUN; reference59 NOT_RUN; release NOT_RUN. Evidence: `docs/evidence/2026-10-03-company-discovery-requests.json`.


## Project-scoped agent skills - 2026-10-04

MJ-REF-029 is PASS locally: MJobs now versions a project-scoped `mjobs-delivery` router with six lazily loaded playbooks covering database migrations, source adapters, application adapters, privacy/security, LLM prompt/provider work, and release verification. `tools.verification.agent_skills` fails when required playbooks, repository paths, or referenced Python command modules disappear. Reference accounting is now 1 PASS, 0 PARTIAL, 58 NOT_RUN. Evidence: `docs/evidence/2026-10-04-project-agent-skills.json`.

## Reference-slice evidence — 2026-12-06

MJ-REF-026 / issue #396 remains **PARTIAL**. On tested source revision `b72322c8794905aa4ae47892faa2b37247184aff`, the deterministic heatmap presents evidence-gap frequency, user-reported application gaps, and user-reported interview gaps as accessible meters on a common scored-job scale. Counts remain raw and separate; the existing transparent lexicographic priority order is preserved. The deterministic view works independently of AI availability.

Executed local checks on that source revision: frontend heatmap/recovery tests **10 passed**; Python heatmap aggregation/API regressions **15 passed**; frontend lint **PASS** (315 files); TypeScript and production build **PASS**; commit provenance **PASS**; reference provenance **PASS**. The build emitted an advisory for a JavaScript chunk above 500 kB. On PR #1147 head `9fa7125c0f31cfd79b3e138c87c80fd4efa3f4cd`, all **20 hosted checks passed**, including the PostgreSQL/Redis aggregate, and independent reviewer `mjobs-133` returned **APPROVE** on that exact head. The full browser journey and full repository test suite were **NOT_RUN**. AI learning-theme clustering is not implemented, and full-reference acceptance remains PARTIAL. Evidence: [`2026-12-06-ref026-heatmap-visualization.json`](evidence/2026-12-06-ref026-heatmap-visualization.json).
