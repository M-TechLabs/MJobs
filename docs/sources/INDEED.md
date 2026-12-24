# Indeed source evaluation — MJ-REQ-017.F02

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No public unauthenticated outbound Indeed jobs API or feed contract for
third-party collection was found. Indeed's official Terms of Service
([indeed.com/legal](https://www.indeed.com/legal); direct fetch HTTP 200 but
the page body did not extract beyond the shell) prohibit using automated
systems against the site without Indeed's express written permission. The
publicly indexed excerpt of the same official legal page states:

> Use any automated system (bots, scrapers, spiders, AI or Agentic AI) to
> access, data-mine, or submit content to the Site, in bulk or otherwise,
> without Indeed's express written permission (we conditionally grant
> permission to crawl the Site solely as outlined in our robots.txt file).

The same excerpt prohibits crawling, scraping, extracting, reproducing,
duplicating, copying, trading, or reselling parts of the Site, or using it to
develop, fine-tune, or improve a third-party machine-learning model. No
alternate headers, browser emulation, proxy, session state, or anti-bot bypass
was used to obtain the clause text.

[Indeed robots.txt](https://www.indeed.com/robots.txt) (HTTP 200) is crawler
guidance only. It disallows many job-detail, search-query, API
(`/api/getrecjobs`), RPC, GraphQL, and country job paths, and does not grant a
jobs API/feed contract, bulk collection permission, or redistribution rights.
The Terms' conditional crawl permission is limited to robots.txt and is not a
public jobs API.

The official Indeed documentation endpoints
[docs.indeed.com/mcp](https://docs.indeed.com/mcp) and
[docs.indeed.com](https://docs.indeed.com/) returned HTTP 403 "Security Check
- Indeed.com" and were not bypassed. The prior 2026-12-06 source-breadth
evaluation recorded that Indeed's MCP server is beta and limited to Claude
connectors with an Indeed account requirement, and that partner API access is
provisioned while the publisher search surface is a JavaScript plugin rather
than a backend collection feed.

No jobs or API endpoint was requested, no scraping or browser automation was
attempted, and no live provider calls were made by code or tests. Evaluation
rests on read-only public policy pages and the recorded prior evaluation;
synthetic fixtures are used for the contract tests.

## Capability and scope

No `indeed` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`, and
`source_adapter` rejects an Indeed source with `SOURCE_UNSUPPORTED`. Discovery,
job detail, salary, remote metadata, application redirect, direct application,
and application status are all unsupported and undeclared. The collection
strategy is disabled; no collector enrollment, normalization, raw provenance,
scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/indeed_source_assessment.json`; the recorded evaluation is
`docs/evidence/2026-12-23-mj-req-017-f02-indeed-evaluation.json`; and
`tests/unit/test_indeed_source.py` verifies the unregistered/disabled
capability contract, the absence of collection authority, and the policy
review limits. These fixtures are synthetic metadata only and never stand in
for provider data or live support.

Re-evaluate only after Indeed publishes first-party documentation for a
public, permitted backend jobs API or feed that does not require restricted
connector/account access, with applicable request limits, or grants express
written permission.
