# Company Discovery Area

Owns company identity resolution, trigger policy, official career-source discovery, automatic source enrollment, and immediate employer enumeration.

## Boundaries
- API/scheduler may enqueue discovery but do not perform external discovery I/O.
- External company discovery executes only on the discovery worker.
- Company identity decisions must return confidence and evidence.
- Low-confidence/unsupported infrastructure must surface review/block state rather than guess.
- Provider-specific ATS detection/collection remains in `services/ats_detection` / source adapters as those requirements activate.
- Never bypass access controls, anti-bot protections, CAPTCHA, or authentication.
- Preserve all source/provenance history when employer infrastructure changes.

## Current slice
MJ-PR-016 establishes the durable trigger/resolver/flywheel contract and proves it against the explicit local fixture. Production official-domain/career crawling and additional ATS detectors are separate tracked requirements.

## Companies/Sources read model and controls
`list_company_source_view` projects persisted source-specific feed postings and current-profile match records without treating candidate domains as official or inferring missing scheduling. Explicit pin/enabled/watch choices remain independent. New discovery events carry `company_source_id`; unlinked historical events remain unavailable. `apps/web/src/company-sources.tsx` renders this contract with unsupported actions clearly disabled.

Every source view includes the seven-field capability declaration. Linked sources
reuse their collector's complete persisted declaration, including trusted extensions;
reads do not construct adapters. Unlinked RSS/JSON feeds use the same declaration
recorded by the feed importer. Invalid links or declarations and unsupported source
types expose `DISABLED` with no supported capabilities. Capabilities describe support,
not authorization, health, or scheduling: disabled feeds retain their declarations,
and the stricter monitoring admission checks are unchanged. Feed job lifecycle claims
do not imply application-status tracking or direct submission support.
The separate local `mock-ats` / `FIXTURE` discovery consumer declares its API data
capabilities in the same view and its discovery audit; the UI labels its fixture scope.

## Verified Greenhouse enrollment

Public discovery can enroll an unambiguous Greenhouse board linked or embedded on an independently verified official career page. It reuses the existing bounded read-only adapter, collector policy, posting snapshots, canonical deduplication, matching and saved-search scheduler. The persisted source binds collection to the original employer ID and is reauthorized before fetching and inside the import transaction. Source-host locks serialize competing owner claims; conflicting historical owners require review rather than re-parenting data.

Automatic enrollment preserves existing collector policy, source disablement and explicit saved-search source scopes. Disabling either source, revoking official-domain evidence, or introducing conflicting ownership prevents import and recurrence. A provider failure leaves the enrolled source available for bounded recovery; local authority revocation does not falsify provider failure history. Companies/Sources shows linked posting counts and the actual collector state without inventing a next-check timestamp. Unverified domains, ambiguous tenants and other ATS providers retain explicit review/unsupported boundaries. External submissions remain OFF.


## Source-quality observations

MJ-REQ-083 remains PARTIAL. `quality.py` stores source-attributed observations and exposes bounded API scores from `quality_score.py`. Configured collectors explicitly link company-source rows; their statistics retain board-wide scope. Feed refresh failures are attributed only to enrolled exact portals. Seven equal-weight components retain unknown values and coverage; collection freshness is not job age and historical uptime means observed attempt availability. Neither quality nor collection success verifies employer identity or authorizes submission. No history is fabricated on migration. Populated downgrade refuses evidence loss. Bounded public-feed link observations are now available; other provider scopes remain follow-up work. Quality evidence is scoped to the observed endpoint; legacy observations without an endpoint remain unknown for endpoint-specific comparisons. Authority-first duplicate selection is owned by services/dedupe/source_values.py.

## Public company discovery

PERSONAL user requests explicitly select PUBLIC_HTTPS operations. Legacy fixture operations cannot cross workspace modes. `public_client.py` owns bounded resolver work, numeric socket pinning, certificate/hostname verification, exact-origin redirects, robots checks, rate/request/byte/deadline limits and cancellation. DNS future waits poll the caller's cancellation/deadline check while retaining the absolute DNS timeout; active HTTPS requests also poll that check and close their request sockets promptly, preserving its error. No credentials, cookies, proxy or submission path is introduced. `public_resolution.py` uses qualifying stored domain evidence for existing identity; other sites receive isolated candidate IDs, without name-only or claimed-tenant binding. New generic feeds remain review-required and disabled unless identity is already verified; later explicit enable preferences remain independent and preserved. Generic feeds do not create ATS tenant records. Supported feeds can populate jobs during a one-time request. ATS-provider breadth and full source link acceptance remain open; supported reviewed feeds now have recurring monitoring.

## Durable useful-job triggers

Direct PERSONAL Add Company requests share one queued/running operation only for the same candidate, currently resolved company, profile and immutable profile version. Admission and each explicit request's receipt commit together in the existing outbox/audit ledger. Replaying either of two coalesced requests retains the original operation after failure; a new request can start a fresh terminal-failure recovery. Different profiles, candidate URLs/provenance and review/monitoring authority remain separate. Company discovery remains visible in the requesting profile's Activity and dead-letter history after reload. This covers direct Add admission, not all task-idempotency acceptance.

PERSONAL configured-source intake records unseen-company and strong-match requests in the same transaction as jobs, matches and the durable outbox. Rescoring also records strong matches. Requests coalesce per company/source; matching writes precede globally ordered request locks. A changed selected candidate cannot silently change that order. Successful verified same-origin feeds do not recursively rediscover themselves.

Without independent employer-domain evidence, the request waits for website review in Sources. The user can dismiss it or explicitly request a bounded public read. Review does not verify employer identity; unknown sites remain separate candidate companies. Shared ATS/aggregator URLs are not employer origins. Qualified unambiguous stored domain proof permits automatic queueing. Every worker fetch boundary rechecks request revision, exact source/candidate binding, source enablement and domain authorization. Enrollment revalidates identity under the same short transaction as the source write, without holding locks across network requests.

No failed operation is automatically reopened. Explicit review can retry terminal failures with a new revision. Fresh intake after a changed source can renew a non-running request while auditing previous authorization and preserving the old operation. Dismissals remain dismissed. Migration fabricates no historical requests and refuses a populated downgrade.

MJ-REQ-054/056/060 remain PARTIAL: Configured intake, rescoring, explicit preferred-company decisions, saved companies, supported broken-feed and first-party collector failure triggers and reviewed route-save `NEW_ATS_TENANT` intents are wired. Blocked application redirects expose review-only `NEW_ATS_TENANT` hints for all structurally tenant-qualified providers (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Jobvite, Recruitee and Workday) without fetching the denied destination or granting authority. Structurally qualified resolver providers beyond Greenhouse/Lever (Ashby, Workable, SmartRecruiters, Jobvite, Recruitee and Workday) persist exact route/tenant provenance and refuse unknown, ambiguous or unverified inputs. Workable is a bounded collector provider, so reviewed `NEW_ATS_TENANT` approval queues one bounded `COMPANY_DISCOVER` operation after employer-origin verification. Collector-less providers (Ashby, SmartRecruiters, Jobvite, Workday and Recruitee) keep `NEW_ATS_TENANT` intents in `NEEDS_ORIGIN_REVIEW` with no queued operation, and approval refuses with `VERIFIED_ROUTE_DISCOVERY_PROVIDER_UNSUPPORTED` until bounded collectors/enrollment exist; this remains a PARTIAL gap for MJ-REQ-056 because the trigger text says to queue discovery when an application redirect exposes a new ATS tenant without qualifying provider support. Approval and collection remain limited to the Greenhouse/Lever/Workable bounded collectors, while repeated-aggregator triggers use transitive clusters of verified alias/domain links and refuse unverified name-only links. A preferred decision from job detail binds the selected posting to the employer, commits preference and discovery intent together, and reuses coalesced requests, policy caps, verified-origin admission and website review. When an explicit preference omits job context, the service selects one deterministic source-backed job for that company: highest current-profile match score first (job-id tie-break), with stale/unmatched-profile source-backed jobs eligible as NULL-score fallbacks ordered after matched jobs; fictional fixture jobs are excluded and the candidate must belong to that job's posting and company source. Ordered rows are scanned in bounded pages (64 rows, one ownership lookup per page) without a pre-eligibility cap, or the preference keeps an explicit nonqueued outcome when no eligible job exists. Replays never create another operation; manual/source-less jobs preserve the preference with an explicit nonqueued outcome. Automatic official-domain acquisition is not implemented, so typical shared-board jobs require review. Configured first-party Greenhouse/Lever/Workable API collectors that are enabled and bound to exactly one enabled, automatically discovered company source with a verified employer origin queue one bounded, profile-scoped `KNOWN_SOURCE_BROKEN` rediscovery after a structural break or three consecutive retryable failures; the worker revalidates the exact source binding, verified employer origin, profile policy, persisted failure category, and current broken state before egress or enrollment, and only the exact running operation may pass its own backoff/cooldown, `COLLECTING`, and post-success recovered transitions. Supported company-feed scheduling revalidates authorization before egress and import. Source monitoring indicators do not certify current employer identity. Save company uses the exact active profile and selected job, posting and candidate. The saved decision and discovery intent commit together under the existing origin and policy gates. Removing a saved company leaves job tracking and preferences independent.

## Reviewed recurring public-feed monitoring

`monitoring.py` owns exact-source policy revisions, bounded scheduling and manual refresh, failure backoff, and durable import receipts for same-origin RSS/Atom and JSON feeds. Independently verified domain sources can acquire policy automatically; candidate origins require explicit source-version/revision review. Legacy enabled flags create no authority. Automatic refresh also requires an enabled unrestricted search profile; manual refresh selects one existing profile. The scheduler writes an outbox operation only; all public reads use the discovery worker and existing bounded robots-aware client.

Each request rechecks source, domain proof, policy revision, operation attempt/lease and cancellation. The import transaction locks domain evidence, source, monitoring policy, operation and selected search-profile rows in that order; every selected automatic profile must still authorize unrestricted reads. Jobs, profile matches, observations, source success and the completed-operation receipt commit together. The receipt prevents refetch/reimport after an import-commit/worker-acknowledgment crash. Local authorization rejection is not an employer feed-quality failure.

Structural career/feed changes queue bounded rediscovery while preserving the existing source and history. An ATS link beside a still-advertised feed or still-parseable structured HTML career page does not stop it; once the reviewed route is lost, confident ATS evidence on the fetched page records `MONITOR_ATS_IDENTITY_CHANGED` instead of the feed or parser failure code. Unreadable ATS markup never stops a working source or blocks a lost-route rediscovery. Enrolled ATS-collector (Greenhouse/Lever) board sources are revalidated periodically: monitoring rechecks the verified employer identity, career page, canonical provider/tenant board API endpoint and provider parser without importing jobs or changing the source. A changed provider, tenant, feed/API or parser records `MONITOR_ATS_PROVIDER_CHANGED`, `MONITOR_ATS_TENANT_CHANGED`, `MONITOR_FEED_CHANGED` or `MONITOR_ATS_PARSER_CHANGED` and queues bounded rediscovery while preserving the existing source and history. An endpoint change requires an audited review. The local PERSONAL workspace can approve a verified same-company, same-origin RSS-to-JSON replacement. Approval transfers monitoring to a new source, disables the old source, and retains its jobs and observations. It revalidates the receipt against current domain, source, operation, and policy state before changing any data.

Use the intended local `MJOBS_DATABASE_URL` with `python -m cli.company_source_migration list` to find current proposals. Use `inspect --source-id SOURCE --proposal-id PROPOSAL` with the same module to review one receipt. Pass the exact values it reports to `approve` using the flags shown by `approve --help`, then type the requested approval phrase. The CLI does not fetch any URLs. Wider ATS migration remains under MJ-REQ-077.

Migration backfills no monitoring grants and refuses a populated downgrade. Sources exposes review, interval, run-now, status, last attempt and effective next check. The explicit Verify action uses the selected profile, source version and monitor revision to queue a bounded endpoint check. Its durable, profile-scoped result can report an available, changed or unavailable endpoint. Verification leaves job imports, source authority and monitoring health unchanged.

A cross-origin career redirect denied by the bounded public client records review-only `COMPANY_ATS_DETECTION_REVIEW` evidence when the denied Location is a canonical public ATS URL. Detection uses only the supplied redirect evidence; the destination is never fetched, raw Location, query and body data are not persisted, and the prior source, jobs and history remain unchanged. Replacement enrollment stays review-gated; unsupported Workday replacement still requires a separately approved collector.

## Sampled application-link observations

PUBLIC_HTTPS feed refreshes use the same robots-aware, origin-bound client for up to five distinct accepted posting identities. A UTC-day/hash ordering rotates samples without new clients, retry or submission. Exactly one bounded JSON-LD JobPosting must agree with the imported external identifier, title and full requested/final URL before declaring a match. HTTP 404/410 are observed negative link results; blocked, missing, conflicting and unsupported identity remains UNKNOWN. This proves declared identity only, not employer authority, a usable application form or current job availability.

Reports are revalidated against the raw SHA-256, exact URL, endpoint and time before insertion beside their immutable candidate and source-quality batch. Successful import, source last-success and observations commit together; failures retain their own collection observation. No backfill or route replacement is performed. The API/UI shows sampled/conclusive/unknown counts and accepted feed rows (which can repeat identities). Quality uses only conclusive checks; UNKNOWN is never zero accuracy. Other ATS origins need independently authorized provider scope; periodic collection is supported for reviewed same-origin feeds, while full MJ-REQ-083 acceptance remains open.

## Exact company-name confirmation and non-English limitation

Cover letters require a profile-scoped exact company-name confirmation in
`company_name_confirmations`: the active profile confirmed the exact current
displayed name of the company currently attached to the job. The comparison applies
no Unicode compatibility folding, case folding, whitespace collapsing or punctuation
removal; punctuation/emoji-only names are rejected. Confirmation is bound to the
profile, company identity and current job employer: another profile or company is
never authorized, and a renamed company or reassigned job invalidates it until the
user confirms the new exact current name. A confirmation writes only that profile's
row: it never records a company alias or domain, so company resolution and other
profiles are unaffected, and global aliases never count as a confirmation. Profile
backups carry current confirmations in `confirmed_company_names` (the export
sanitizer drops keys containing "confirmation"); restore recreates them for the new
profile only, for recovered companies whose name matches exactly.

The gate applies to new generation, preview and approval. Letters saved before it
existed are not re-gated, and job evidence quoted from a posting is not scanned for
other organization names.

`POST /profiles/{profile_id}/jobs/{job_id}/company-name-confirmation` is the
production path for every job source, including Greenhouse/Lever collector postings
and manual jobs without verified domain evidence. It authorizes the active profile
and a job that is a current match or owned application, requires the exact current
company name, records only the profile/company confirmation, and verifies the same
cover-letter identity gate inside the transaction before reporting success; it never
creates or upgrades domain evidence. A confirmation for the same profile and company
counts for all of that company's jobs regardless of posting source. The job and
application cover-letter review surfaces show a small explicit confirmation prompt
when a letter is blocked with `COVER_LETTER_COMPANY_UNVERIFIED`; failed confirmations
keep the prompt visible and retryable. The separate fixture identity route remains
FIXTURE-only and also records the profile-scoped confirmation.

Known limitation: generated company-context refresh still uses the ASCII
`normalize_company_name` helper for employer-statement extraction/attribution and
generated-context binding. Wholly non-Latin names (and mixed names whose Latin
portion normalizes to empty) therefore still cannot refresh company details. Full
non-English normalization support is not implemented; those names instead always
require exact explicit user confirmation before cover-letter use, and the profile
confirmation route/prompt lets the user confirm so letters are not permanently
blocked.
