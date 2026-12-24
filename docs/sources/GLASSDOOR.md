# Glassdoor source evaluation — MJ-REQ-017.F04

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No public unauthenticated outbound Glassdoor jobs API or feed contract for
third-party collection was found. Glassdoor's site security blocked direct
fetches of its Terms of Use pages with HTTP 403 and a "Humans only" security
page; these blocks were not bypassed. The publicly indexed excerpt of the
official Glassdoor Terms of Use (revision dated February 17, 2024) prohibits
"Introduce software or automated agents to the services, or access the
services so as to produce multiple accounts, generate automated messages, or
to scrape, strip, or mine data from the services without our express written
permission", prohibits monetizing access or Content without express written
permission, and prohibits "deep-link" access without express written
permission except where Glassdoor makes functionality available via an API or
formal embedding feature. No alternate headers, browser emulation, proxy,
session state, or anti-bot bypass was used to obtain the clause text.

[Glassdoor robots.txt](https://www.glassdoor.com/robots.txt) (HTTP 200)
disallows `/about/terms/`, `/api/`, `/api-web/`, `/graph/`, `/jobview/`,
`/search/`, `/rss/*`, many query/pagination paths, and many AI/LLM crawler
agents. robots.txt is crawler guidance, not a collection contract or
permission grant; the terms page itself is disallowed to crawlers.

Glassdoor's separate API terms describe a jobs API whose content is limited to
sites Glassdoor has reviewed and approved, requiring Glassdoor-provided
specifications, adherence to call limits, and approval/credentials. MJobs has
no such approval or credentials. The prior 2026-12-06 source-breadth
evaluation recorded this classification as `ACCEPTED_SITE_APPROVAL_REQUIRED`;
the current public API-terms PDF fetch produced an unsupported content type
in the read-only fetch tool and was not parsed further.

No jobs or API endpoint was requested, no scraping or browser automation was
attempted, and no live provider calls were made by code or tests. Evaluation
rests on read-only public policy pages, the publicly indexed official terms
excerpt, and the recorded prior evaluation; synthetic fixtures are used for
the contract tests.

## Capability and scope

No `glassdoor` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`, and
`source_adapter` rejects a Glassdoor source with `SOURCE_UNSUPPORTED`.
Discovery, job detail, salary, remote metadata, application redirect, direct
application, and application status are all unsupported and undeclared. The
collection strategy is disabled; no collector enrollment, normalization, raw
provenance, scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/glassdoor_source_assessment.json`; the recorded evaluation is
`docs/evidence/2026-12-23-mj-req-017-f04-glassdoor-evaluation.json`; and
`tests/unit/test_glassdoor_source.py` verifies the unregistered/disabled
capability contract, the absence of collection authority, and the policy
review limits. These fixtures are synthetic metadata only and never stand in
for provider data or live support.

Re-evaluate only after Glassdoor publishes first-party documentation for a
public, permitted jobs API or feed with an accessible specification, approved
access path, and request limits, or grants MJobs express written permission.
