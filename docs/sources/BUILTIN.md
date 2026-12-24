# Built In source evaluation — MJ-REQ-017.S09

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No first-party documented public unauthenticated outbound Built In jobs API or
feed contract was found. The [Built In Community Terms of Use](https://builtin.com/legal/community-terms-of-use),
displayed as dated May 23, 2025, prohibit in section 3, clause (f):
"access, use or copy any portion of the Site or Services through the use of
bots, spiders, scrapers, web crawlers, indexing agents, or other automated
devices or mechanisms." The [Built In Business Terms of Use](https://builtin.com/terms-use)
(updated April 15, 2026) are a Premium Employer contract and contain no public
jobs API or consumer collection feed grant. The [standard job-sync feed
instructions](https://knowledgebase.builtin.com/s/article/Setting-up-your-job-sync-with-Built-In-s-standard-feed-options)
describe an employer or ATS supplying XML/JSON job data **to** Built In for the
employer's Built In profile; they do not document a feed for consumers to
retrieve Built In's listings. The [public jobs page](https://builtin.com/jobs)
renders job listings, but a rendered page is not a documented collection
contract and does not establish permission or a stable schema for an adapter.

The prior 2026-12-06 check recorded one unauthenticated GET to
`https://builtin.com/robots.txt` returning HTTP 403. On 2026-12-23, ten
single-connection, bounded, unauthenticated GETs across four public policy URLs
(four URLs for a status/header pass, four for policy text extraction, and two
for clause confirmation) were made with a 6-second timeout, no cookies, no
custom headers, and redirect following disabled:

- `https://builtin.com/robots.txt` returned HTTP 200 `text/plain` (7,802
  bytes). It lists sitemaps and disallows several paths such as keyword search,
  trending, `/apply/`, `/job/sitemap.xml`, and `/search/`, while allowing
  `/jobs*?page=` and separate narrow allowances for named LLM bots. robots.txt
  is crawler guidance, not a jobs API/feed contract, and does not override the
  Community Terms.
- `https://builtin.com/legal/community-terms-of-use` returned HTTP 200
  `text/html; charset=utf-8` with the May 23, 2025 Community Terms including
  the section 3(f) prohibition above.
- `https://builtin.com/terms-use` returned HTTP 200 `text/html; charset=UTF-8`
  with the Business Terms of Use updated April 15, 2026 and no outbound public
  jobs API/feed documentation.
- `https://knowledgebase.builtin.com/s/article/Setting-up-your-job-sync-with-Built-In-s-standard-feed-options`
  returned HTTP 200 `text/html;charset=UTF-8`; the page is a script-rendered
  knowledge-base shell and the previously recorded inbound employer/ATS feed
  direction is unchanged.

No failure retry, alternate headers, browser emulation, proxy, cookie/session
state, or other access-control workaround was attempted. No jobs/API endpoint
was requested; the public listing page was not fetched.

## Capability and scope

No `builtin` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`, and
`source_adapter` rejects a Built In source with `SOURCE_UNSUPPORTED`. Discovery,
job detail, salary, remote metadata, application redirect, direct application,
and application status are all unsupported and undeclared. The collection
strategy is disabled; no collector enrollment, normalization, raw provenance,
scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/builtin_source_assessment.json`; the recorded evaluation is
`docs/evidence/2026-12-23-mj-req-017-s09-builtin-evaluation.json`; and
`tests/unit/test_builtin_source.py` verifies the unregistered/disabled
capability contract, the absence of collection authority, and the bounded-check
limits. These fixtures are synthetic metadata only and never stand in for
provider data or live support.

Re-evaluate only after Built In publishes first-party documentation for an
unauthenticated public jobs API or feed with permitted automated collection
terms and applicable request limits, or grants express written permission. Do
not retry or request job/API endpoints with session state, alternate clients,
scraping, or techniques intended to evade access controls.

## Evidence

- Requirement: [MJ-REQ-017.S09 / issue #310](https://github.com/M-TechLabs/MJobs/issues/310)
- Parent: [MJ-REQ-017 / issue #18](https://github.com/M-TechLabs/MJobs/issues/18)
- Business Terms: [Built In Terms of Use](https://builtin.com/terms-use) (updated April 15, 2026)
- Community Terms: [Built In Community Terms of Use](https://builtin.com/legal/community-terms-of-use) (May 23, 2025; section 3(f))
- Robots: [Built In robots.txt](https://builtin.com/robots.txt)
- Job-sync documentation: [Built In standard job-sync feed options](https://knowledgebase.builtin.com/s/article/Setting-up-your-job-sync-with-Built-In-s-standard-feed-options)
- Live check: ten bounded read-only unauthenticated GETs across four public policy URLs, all HTTP 200; no failure retries, no jobs/API endpoint requests, no circumvention.
- Recorded evaluation: `docs/evidence/2026-12-23-mj-req-017-s09-builtin-evaluation.json`
