# Remote Rocketship source evaluation — MJ-REQ-017.S06

**Status:** PARTIAL; explicit fictional sandbox preview only, no live collection.

**Last checked:** 2026-12-23 UTC (published terms and API documentation review; no live provider request was made).

## Verified access boundary

Remote Rocketship publishes a documented Jobs API, but live searches require an
active paid plan and a personal API key. The provider's [Terms of Service](https://www.remoterocketship.com/terms/)
(displayed as last updated July 28, 2026) also prohibit scraping and automated
collection of the Platform:

- **API Access & Usage:** "Every API call must include a valid Remote Rocketship
  API key tied to an active paid plan. Keys are personal and cannot be shared,
  loaned, or embedded in client-side code." Usage is rate-limited and may be
  throttled, capped, or revoked.
- **API retention:** "Responses may only be cached for up to 24 hours unless the
  API documentation explicitly allows longer retention. Historical archiving,
  bulk exports, or resale of our dataset is prohibited."
- **Fair Use & Automation:** "Scraping the Platform, running automated browser
  sessions, or performing request bursts that mimic scraping is prohibited. We
  actively monitor for automated patterns and may block or throttle offending
  IPs and accounts without notice. If you need higher throughput, contact us for
  an enterprise agreement instead of bypassing our limits."
- **Scraping purchases:** "Purchasing access for scraping or reselling data voids
  any refund rights."

The [developer documentation](https://www.remoterocketship.com/developers/) and
[Jobs API docs](https://www.remoterocketship.com/openclaw/docs/) document two
distinct routes:

- **Live Jobs API:** `POST https://www.remoterocketship.com/api/openclaw/jobs/`
  requires a key from an active subscription. The documented errors are `401`
  for a missing or invalid key and `403` (`Active subscription required`). MJobs
  does not implement this paid credential path: paid features and real secrets
  are outside this integration, and the 24-hour cache/historical-archiving terms
  need review before any persistent immutable snapshot design.
- **No-key sandbox:** `POST https://www.remoterocketship.com/api/openclaw/sandbox/`
  with `{"filters":{}}` returns a fixed fictional job, ignores filter values,
  requires no key, does not access real listings, does not change an account,
  and does not consume job-search quota. This is the only implemented mode.

Without paid API credentials, the only way to obtain real Remote Rocketship
listings would be scraping or automated browser collection, which the Terms of
Service prohibit. No scraping adapter, browser automation, request-burst path,
anti-bot or access-control workaround, or credential-backed live collection was
added.

## Declared capabilities

The registered `remoterocketship` provider accepts only an explicit
`sandbox_preview: true` request. Its `api_key` parameter and the preview CLI's
`RR_API_KEY` environment variable are rejected with
`SOURCE_CREDENTIALS_UNSUPPORTED`; omitting the explicit preview opt-in fails with
`SOURCE_PREVIEW_NOT_ENABLED`.

| Capability | Support |
| --- | --- |
| Collection strategy | `MANUAL` only; explicit operator sandbox preview |
| Discovery | Supported only for the fictional documented sandbox preview |
| Complete inventory | Unsupported; one bounded page, at most 50 items, `complete_inventory=False` |
| Job detail fetch | Unsupported; `fetch()` raises `SOURCE_UNSUPPORTED` without a request |
| Normalization | Unsupported; `normalize()` raises `SOURCE_UNSUPPORTED` |
| Salary | Unsupported |
| Remote metadata | Unsupported |
| Application redirect or submission | Unsupported |
| Application status | Unsupported |
| Credentialed live API, scraping, browser automation | Unsupported; not implemented |
| Scheduled collection or persistence | Unsupported; the preview is not eligible for scheduled collection or persistence |

The typed declaration in `services.discovery.sources.remoterocketship.capabilities()`
marks only `DISCOVERY` as supported with `MANUAL` strategy. Preview requests use
the shared bounded HTTP client with the configured timeout, rate and concurrency
limits, redirect refusal, a 256,000-byte response ceiling, identity encoding
header, and a single fixed `POST` to `SANDBOX_URL`. The transport refuses every
other method or route. Provider pagination metadata is never followed. The
preview emits only title and company display fields through
`python -m tools.remoterocketship_preview --sandbox-preview`.

## Limitations and re-evaluation

- No live Remote Rocketship job data is retrieved, retained, normalized, or
  persisted. The existing issue evidence records the sandbox preview as tested
  with deterministic fixtures/mocks; live sandbox traffic and credential-backed
  search remain unverified/unrun.
- Bounded live read-only validation is **NOT_RUN** for this evaluation: live
  provider calls stayed off, no paid subscription or personal key is used, and
  scraping would violate the provider's terms.
- Deterministic assessment metadata is in
  `tests/fixtures/remoterocketship_source_assessment.json`; contract tests are in
  `tests/unit/test_remoterocketship_source_evaluation.py`. The full dated record
  is `docs/evidence/2026-12-23-mj-req-017-s06-remoterocketship-evaluation.json`.
- Re-evaluate only after an approved product decision for the documented paid
  API with a user-supplied key, user-facing gates, and a terms-compatible
  retention design (or express written permission/enterprise agreement covering
  MJobs' collection and retention). Do not add scraping, automated browser
  sessions, request bursts, or access-control circumvention.

## Evidence

- Requirement: [MJ-REQ-017.S06 / issue #307](https://github.com/M-TechLabs/MJobs/issues/307)
- Parent: [MJ-REQ-017 / issue #18](https://github.com/M-TechLabs/MJobs/issues/18)
- Prior sandbox preview: [PR #1288](https://github.com/M-TechLabs/MJobs/pull/1288) and [verified evidence](https://github.com/M-TechLabs/MJobs/blob/6d4f67db70d3273d070fad62f3115a1cee68324e/docs/evidence/2026-12-13-verified-cookie-acls-and-source-sandbox.json)
- Terms of Service: [Remote Rocketship Terms](https://www.remoterocketship.com/terms/) (last updated July 28, 2026)
- Developer/API documentation: [Developers](https://www.remoterocketship.com/developers/) and [Jobs API docs](https://www.remoterocketship.com/openclaw/docs/)
- Recorded evaluation: `docs/evidence/2026-12-23-mj-req-017-s06-remoterocketship-evaluation.json`
