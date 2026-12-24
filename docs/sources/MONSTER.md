# Monster source evaluation — MJ-REQ-017.F05

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No public unauthenticated outbound Monster jobs API or feed contract for
third-party collection was found. Monster's official
[Terms of Use](https://www.monster.com/inside/terms-of-use) (direct fetch HTTP
200 but only the page title extracted; displayed "Last Updated: July 27,
2026" and clauses taken from the publicly indexed official page) prohibit
using "any data mining, robots, spiders or other similar data gathering or
extraction methods", violating or attempting to violate the security of any
Provider Site including probing, and reverse engineering or decompiling parts
of any Provider Site. Candidate legacy terms URLs (`/terms-of-use`,
`/about/terms-of-use`, `/terms`) returned HTTP 404. No alternate headers,
browser emulation, proxy, session state, or anti-bot bypass was used to obtain
the clause text.

[Monster robots.txt](https://www.monster.com/robots.txt) (HTTP 200) is crawler
guidance only. It disallows many job-search filter/pagination paths,
`/services/`, `/resume/eb/api/`, profile paths, apply paths, and other paths;
it is not a jobs API/feed contract or third-party collection license.

Monster's official
[Job Search API documentation](https://partner.monster.com/job-search/) (HTTP
200) describes an API that authenticates through Monster-provided AppId and
AppSecret credentials exchanged for a bearer token via
`https://api.jobs.com/auth/token`. It is a partner/credentialed API, not a
public unauthenticated collection contract, and MJobs has no credentials.
[Monster API Guides](https://hiring.monster.com/solutions/api-guides/) (HTTP
200) describe developer guides for posting jobs, Easy Apply, and candidate
search with a partner contact requirement; they do not document a public
job-seeker retrieval feed.

No jobs or API endpoint was requested, no scraping or browser automation was
attempted, and no live provider calls were made by code or tests. Evaluation
rests on read-only public policy and partner documentation pages; synthetic
fixtures are used for the contract tests.

## Capability and scope

No `monster` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`, and
`source_adapter` rejects a Monster source with `SOURCE_UNSUPPORTED`. Discovery,
job detail, salary, remote metadata, application redirect, direct application,
and application status are all unsupported and undeclared. The collection
strategy is disabled; no collector enrollment, normalization, raw provenance,
scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/monster_source_assessment.json`; the recorded evaluation is
`docs/evidence/2026-12-23-mj-req-017-f05-monster-evaluation.json`; and
`tests/unit/test_monster_source.py` verifies the unregistered/disabled
capability contract, the absence of collection authority, and the policy
review limits. These fixtures are synthetic metadata only and never stand in
for provider data or live support.

Re-evaluate only after Monster publishes first-party documentation for a
public, permitted jobs API or feed with an accessible specification,
non-restrictive access terms, applicable request limits, and express written
permission for MJobs collection.
