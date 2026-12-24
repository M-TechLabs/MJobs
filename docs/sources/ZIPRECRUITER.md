# ZipRecruiter source evaluation — MJ-REQ-017.F03

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No permitted scraped collection path exists for ZipRecruiter, and direct use of
its documented MCP endpoint was previously denied. The official Terms of Use
([ziprecruiter.com/terms](https://www.ziprecruiter.com/terms) redirects to
[ziprecruiter.global/en/terms](https://www.ziprecruiter.global/en/terms); the
.com fetch returned HTTP 403 Cloudflare challenge and the global page returned
an HTTP 200 shell) prohibit “crawling” or “scraping”, whether automated,
manual, or non-automated, and using any automated system or means, including
“bots,” that sends more requests than a human could reasonably produce in the
same period. The publicly indexed official excerpt shows an effective date of
August 11, 2026 and also restricts ingesting Services content into a
machine-learning or AI model. No block was bypassed.

[ZipRecruiter robots.txt](https://www.ziprecruiter.com/robots.txt) (HTTP 200)
is deny-by-default for unspecified crawlers except `/llms.txt`; named search
bots receive limited allowances: Bingbot/MSNbot disallow `/jobs/` and
`/jobs-search`, while Googlebot may access `/jobs/` but disallows
`/jobs-search` and several job-related paths; AI training bots are restricted
to an allowlist with `Disallow: /`. robots.txt is crawler guidance, not a jobs
API/feed contract or bulk collection permission.

The official [ZipRecruiter llms.txt](https://www.ziprecruiter.com/llms.txt)
(HTTP 200) documents URL patterns and a read-only, no-auth Job Search MCP
endpoint at `https://api.ziprecruiter.com/mcp` with a `search_jobs` tool, and
states that bot access and training permissions are governed by robots.txt.
The separate Partner Jobs API is for creating, updating, retrieving, and
closing a partner's own employer listings, not public job-seeker discovery.
The prior 2026-12-06 bounded evaluation sent one metadata-only MCP initialize
request to that endpoint and received HTTP 403, so direct MJobs access is not
established. This evaluation made zero API calls and did not retry the MCP
endpoint. Partner documentation pages returned HTTP 403 Cloudflare challenge
and were not bypassed.

No jobs or API endpoint was requested by this evaluation, no scraping or
browser automation was attempted, and no live provider calls were made by code
or tests. Evaluation rests on read-only public policy/manifest pages and the
recorded prior bounded probe; synthetic fixtures are used for the contract
tests.

## Capability and scope

No `ziprecruiter` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`,
and `source_adapter` rejects a ZipRecruiter source with `SOURCE_UNSUPPORTED`.
Discovery, job detail, salary, remote metadata, application redirect, direct
application, and application status are all unsupported and undeclared. The
collection strategy is disabled; no collector enrollment, normalization, raw
provenance, scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/ziprecruiter_source_assessment.json`; the recorded evaluation
is `docs/evidence/2026-12-23-mj-req-017-f03-ziprecruiter-evaluation.json`; and
`tests/unit/test_ziprecruiter_source.py` verifies the unregistered/disabled
capability contract, the absence of collection authority, and the policy
review limits. These fixtures are synthetic metadata only and never stand in
for provider data or live support.

Re-evaluate only after ZipRecruiter publishes an accessible, permitted public
jobs API or feed contract with explicit collection terms and request limits,
or the documented MCP endpoint becomes reachable and explicitly permits MJobs
use, or ZipRecruiter grants express written permission.
