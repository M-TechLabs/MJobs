# First-party job-source adapters

Own provider collection, parsing, capabilities and bounded public GET requests.
Greenhouse currently supports explicitly configured employer boards; global
search and application submission are not supported. Requirements: MJ-REQ-016,
018-020, 063.D01, 066-068 and 228 (scoped evidence only).

Interfaces: SourceAdapter.search/fetch/normalize/health/capabilities;
SearchBatch contains per-posting SourceCompany attribution so a future global
feed can persist multiple employers in one collection. `source_adapter` is a
closed provider registry supporting Greenhouse and Lever (employer boards), Remotive
(global JSON), We Work Remotely (global RSS feed), Remote OK (global JSON), and
Arbeitnow (one latest public European feed page), and USAJOBS (recent federal IT
announcements through two public data endpoints). Both have incomplete inventory.
The legacy Greenhouse.collect method delegates to search for compatibility.
configure_source and collect_source own policy and provider-neutral persistence.
Persist job_sources, company sources, canonical jobs/routes, raw postings and
immutable snapshots, profile-version matches and audits. API/worker code calls
this boundary without containing provider parsing. No credentials, browser
evasion, user application POSTs or arbitrary URL fetching belong here.

Stable Greenhouse company/job/route IDs and immutable posting snapshots must be
preserved across adapter changes. An adapter supplies validated company identity,
source endpoint and raw postings; the collector never parses provider payloads.
For multi-company feeds, raw posting identity also includes company identity so
two employers can reuse the same requisition without overwriting provenance.

Production request-rate waits across all source adapters (Greenhouse, Remotive,
We Work Remotely, Remote OK) poll the operation cancellation callback in bounded intervals
before issuing requests. A local operation cancellation or deadline restores the source's
previous health and failure/backoff metadata; it is not recorded as evidence that the provider
is unavailable. The worker's remaining monotonic budget caps both the HTTP client's connect/read
timeout and the response-body streaming deadline (with strict 5MB payload ceilings and elapsed
transfer deadlines); the configured per-source request timeout remains the upper bound.
Active streams run with dedicated background cancellation watchers that close in-flight
responses/clients immediately when a stop is requested. This provides coherent bounded coverage
for MJ-REQ-004 across discovery collectors and application adapter form verification.

The Greenhouse adapter issues its independent board-metadata and job-inventory
GETs under a bounded per-source worker cap. Parallel requests reserve starts on
one shared rate schedule. If one request fails while its sibling observes a
local cancellation/deadline, the cancellation/deadline remains authoritative
and does not create provider-failure history. Each in-flight HTTP request polls
the worker cancellation/deadline callback; when it stops, the adapter closes
that response and client, preserves the original stop error, and leaves source
health, failure history and uncommitted jobs unchanged.

Tests: `python -m unittest tests.integration.test_greenhouse tests.integration.test_remotive tests.integration.test_wwr tests.integration.test_remoteok -v`. Live validation
is separately invoked, bounded, public and read-only; fixtures never stand in
for live evidence. Adding a provider requires official collection policy,
contract fixtures, native provenance and explicit unsupported capabilities.

## Arbeitnow niche source — MJ-REQ-017.F07

The `arbeitnow` provider uses the fixed public HTTPS JSON endpoint and the existing
collector, health, cancellation, identity and immutable-provenance path. It does
not follow pagination URLs or infer job closure from absence. Provider-native
company URL identity is scoped by the validated regional host; a display label
is not an employer-domain assertion. Source links stay aggregator routes and do
not acquire verified employer/ATS authority. API source credit, supported fields,
unsupported capabilities and validation instructions are in
`docs/sources/ARBEITNOW.md`.

## USAJOBS public federal IT source — MJ-REQ-017.F06

The default-only usajobs provider reads one recent series2210 metadata page and
at most one announcement-text page using the same documented series/opening-date
filters. Each response is bounded to 1,000 rows and 5MB; only the newest 25
selected metadata records can become postings. Validate selection keys, known
collection structure and duplicate consistency across each response, then join
every native identity field for selected controls before yielding any posting.
Unselected text cannot create companies or fill missing selected slots.
Keep raw records together, preserve calendar-date uncertainty, and never infer
inventory closure or fully remote work.
Native agency/department codes identify companies; the shared USAJOBS platform
host does not establish employer or ATS authority. The exact public-access scope,
two-request limits, manual routes and qualification state are documented in
docs/sources/USAJOBS.md.

## Wellfound blocked evaluation — MJ-REQ-017.S03

No `wellfound` source is registered. Wellfound publishes no documented public
unauthenticated jobs API or feed, and the publicly indexed Talent General Terms
restrict automated access and content harvesting. Two bounded unauthenticated
reads of `https://wellfound.com/robots.txt` and `https://wellfound.com/terms`
returned HTTP 403 Access Restricted; no retries, alternate headers, browser
emulation, proxies, session state, or listing/feed requests were attempted.
All capabilities remain unsupported and undeclared. Deterministic contract
fixtures live in `tests/fixtures/wellfound_source_assessment.json` and
`tests/unit/test_wellfound_source.py`; the full blocker and re-evaluation
condition are documented in `docs/sources/WELLFOUND.md` and
`docs/evidence/2026-12-23-mj-req-017-s03-wellfound-evaluation.json`.

## HiringCafe blocked evaluation — MJ-REQ-017.S04

No `hiringcafe` source is registered. HiringCafe publishes no documented public
unauthenticated jobs API or feed for third-party collection; its Terms and
Conditions (effective August 28, 2024) restrict material to personal use and
prohibit republishing, reproducing/duplicating/copying, selling, or
redistributing it. Its Privacy Policy describes public job-search tools inside
HiringCafe's own Claude Connector and ChatGPT app, but the connector
documentation page returned HTTP 403 Cloudflare challenge and no third-party
collection grant was found. `https://hiringcafe.com/robots.txt` returned HTTP
200 crawler guidance (not a collection contract); the terms page returned HTTP
403 Cloudflare challenge. No retries, alternate headers, browser emulation,
proxies, session state, or jobs/API endpoint requests were attempted, and code,
fixtures, and tests make no network calls. All capabilities remain unsupported
and undeclared. Deterministic contract fixtures live in
`tests/fixtures/hiringcafe_source_assessment.json` and
`tests/unit/test_hiringcafe_source.py`; the full blocker and re-evaluation
condition are documented in `docs/sources/HIRINGCAFE.md` and
`docs/evidence/2026-12-23-mj-req-017-s04-hiringcafe-evaluation.json`.

## Built In blocked evaluation — MJ-REQ-017.S09

No `builtin` source is registered. No first-party documented public
unauthenticated outbound jobs API or feed contract was found. Built In's
Community Terms of Use (May 23, 2025), section 3 clause (f), prohibit accessing,
using, or copying any portion of the Site or Services through bots, spiders,
scrapers, web crawlers, indexing agents, or other automated devices or
mechanisms. The Business Terms of Use (updated April 15, 2026) are a Premium
Employer contract with no public jobs API/feed grant, and the standard job-sync
instructions describe an inbound employer/ATS feed TO Built In. The 2026-12-06
check recorded robots.txt HTTP 403; on 2026-12-23 ten bounded unauthenticated
GETs across four public policy URLs returned HTTP 200, but robots.txt is
crawler guidance only and does not grant collection rights. No jobs/API
endpoint was requested and no failure retries, alternate headers, browser
emulation, proxies, session state, or circumvention were attempted. All
capabilities remain unsupported and undeclared. Deterministic fixtures live in
`tests/fixtures/builtin_source_assessment.json` and
`tests/unit/test_builtin_source.py`; the full blocker and re-evaluation condition
are documented in `docs/sources/BUILTIN.md` and
`docs/evidence/2026-12-23-mj-req-017-s09-builtin-evaluation.json`.

## Working Nomads blocked evaluation — MJ-REQ-017.S05

No `workingnomads` source is registered. No first-party documented public
unauthenticated jobs API or feed contract was found, and the Terms of Service
(last updated 11 March 2025) limit access to the intended purpose (section 2.2)
and prohibit accessing or using the Service to build a competitive product or
service (section 3.1(d)). The footer API link points to an undocumented route.
Four bounded unauthenticated reads of `terms-and-conditions`, `robots.txt`,
`faq`, and `about-us` returned HTTP 200; no retries, alternate headers, browser
emulation, proxies, session state, or jobs/API endpoint requests were
attempted. All capabilities remain unsupported and undeclared. Deterministic
contract fixtures live in `tests/fixtures/workingnomads_source_assessment.json`
and `tests/unit/test_workingnomads_source.py`; the full blocker and
re-evaluation condition are documented in `docs/sources/WORKINGNOMADS.md` and
`docs/evidence/2026-12-23-mj-req-017-s05-workingnomads-evaluation.json`.

## Remote Rocketship sandbox preview and terms boundary — MJ-REQ-017.S06

The `remoterocketship` provider is registered only for the provider's documented
no-key fictional sandbox preview (`sandbox_preview: true`), with MANUAL strategy
and DISCOVERY only; credentials are rejected and `fetch()`/`normalize()` are
unsupported. Live searches require the provider's documented Jobs API with a
personal key tied to an active paid subscription. The provider's Terms of
Service prohibit scraping the Platform, automated browser sessions, and request
bursts that mimic scraping, limit response caching to 24 hours, and prohibit
historical archiving, bulk exports, or resale of its dataset. No scraping,
browser automation, paid credential path, or live collection is implemented.
Live validation is NOT_RUN under the scoped evaluation because live provider
calls stay off. Deterministic fixture/tests live in
`tests/fixtures/remoterocketship_source_assessment.json` and
`tests/unit/test_remoterocketship_source_evaluation.py`; full limits and the
re-evaluation condition are in `docs/sources/REMOTEROCKETSHIP.md` and
`docs/evidence/2026-12-23-mj-req-017-s06-remoterocketship-evaluation.json`.

## Explicit source controls during collection

Configured Greenhouse/Lever collectors reject disabled linked company sources before
fetching and again before import under the existing source lock order. Collection
refreshes update source facts while preserving enabled, priority, origin and automatic
discovery choices from the locked source row. They do not replay a caller's older
control snapshot. Explicit source upserts retain their existing choice-setting behavior.
When an enabled Greenhouse/Lever/Workable API collector is bound to exactly one enabled,
automatically discovered, verified employer source and fails structurally or reaches
three consecutive retryable failures, the collector submits one bounded profile-scoped
`KNOWN_SOURCE_BROKEN` rediscovery trigger for that source; the discovery worker
revalidates its source binding, verified origin, profile policy, persisted failure
category, and current broken state before any egress or enrollment, and only that
running operation may bypass its own source backoff/cooldown or pass its own
`COLLECTING` and post-success recovered transitions.

## LinkedIn blocked evaluation — MJ-REQ-017.F01

No `linkedin` adapter is registered and all capabilities remain disabled. LinkedIn
prohibits unauthorized automated access and scraping; the User Agreement (effective
November 3, 2025), robots.txt, Crawling Terms (last revised May 25, 2017), and
Prohibited software help page were reviewed read-only with no jobs/API requests or
circumvention. Its official Job Posting API is partner-restricted, posting-only, and
not accepting new partnerships. Evidence and re-evaluation limits are in
`docs/sources/LINKEDIN.md` and
`docs/evidence/2026-12-23-mj-req-017-f01-linkedin-evaluation.json`; the synthetic
contract fixture is `tests/fixtures/linkedin_source_assessment.json`, verified by
`tests/unit/test_linkedin_source.py`.

## Indeed blocked evaluation — MJ-REQ-017.F02

No `indeed` adapter is registered and all capabilities remain disabled. Indeed's
Terms of Service prohibit automated access, data mining, scraping, and copying
without express written permission, with conditional crawl permission limited to
robots.txt; public policy pages were reviewed read-only, docs URLs returned HTTP 403
Security Check without bypass, and zero live jobs/API requests were made. MCP is
recorded as beta/client-restricted and partner access provisioned. Evidence and
limits are in `docs/sources/INDEED.md` and
`docs/evidence/2026-12-23-mj-req-017-f02-indeed-evaluation.json`; the synthetic
contract fixture is `tests/fixtures/indeed_source_assessment.json`, verified by
`tests/unit/test_indeed_source.py`.

## ZipRecruiter blocked evaluation — MJ-REQ-017.F03

No `ziprecruiter` adapter is registered and all capabilities remain disabled.
ZipRecruiter's Terms prohibit crawling/scraping by automated, manual, or
non-automated means and AI/ML ingestion; robots.txt is deny-by-default except
`/llms.txt`. The official llms.txt documents a read-only no-auth MCP endpoint, but
the prior bounded initialize probe returned HTTP 403 and this evaluation made zero
jobs/API calls and did not retry it. Evidence and limits are in
`docs/sources/ZIPRECRUITER.md` and
`docs/evidence/2026-12-23-mj-req-017-f03-ziprecruiter-evaluation.json`; the synthetic
contract fixture is `tests/fixtures/ziprecruiter_source_assessment.json`, verified by
`tests/unit/test_ziprecruiter_source.py`.

## Glassdoor blocked evaluation — MJ-REQ-017.F04

No `glassdoor` adapter is registered and all capabilities remain disabled.
Glassdoor's Terms prohibit software or automated agents that scrape, strip, or mine
data without express written permission; direct policy pages returned HTTP 403
Humans only blocks without bypass, and robots.txt disallows API, search, job, and
terms paths. Its separate jobs API requires approved sites, specifications, and
credentials MJobs does not have. Evidence and limits are in
`docs/sources/GLASSDOOR.md` and
`docs/evidence/2026-12-23-mj-req-017-f04-glassdoor-evaluation.json`; the synthetic
contract fixture is `tests/fixtures/glassdoor_source_assessment.json`, verified by
`tests/unit/test_glassdoor_source.py`.

## Monster blocked evaluation — MJ-REQ-017.F05

No `monster` adapter is registered and all capabilities remain disabled. Monster's
Terms prohibit data mining, robots, spiders, or similar data gathering/extraction
methods; the official terms and robots pages were reviewed read-only without
circumvention. Its documented Job Search API requires Monster-provided partner
credentials, and no public unauthenticated retrieval feed was found. Evidence and
limits are in `docs/sources/MONSTER.md` and
`docs/evidence/2026-12-23-mj-req-017-f05-monster-evaluation.json`; the synthetic
contract fixture is `tests/fixtures/monster_source_assessment.json`, verified by
`tests/unit/test_monster_source.py`.
