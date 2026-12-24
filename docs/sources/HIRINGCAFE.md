# HiringCafe source evaluation — MJ-REQ-017.S04

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No first-party documented public unauthenticated outbound HiringCafe jobs API
or feed contract for third-party collection was found. The
[HiringCafe Terms and Conditions](https://hiringcafe.com/terms-and-conditions),
displayed with an effective date of August 28, 2024, state that "You may access
this from HiringCafe for your own personal use subjected to restrictions set in
these terms and conditions" and list prohibited actions including republishing
material from HiringCafe, selling, renting, or sub-licensing material,
reproducing, duplicating, or copying material, and redistributing content from
HiringCafe. The direct fetch of the terms page returned HTTP 403 from a
Cloudflare challenge; the quoted text was confirmed from the publicly indexed
excerpt of the same page. No retry, alternate headers, browser emulation,
proxy, cookie/session state, or other access-control workaround was attempted.

[robots.txt](https://hiringcafe.com/robots.txt) returned HTTP 200. It allows
some crawler paths (`/job/`, `/jobs/`, `/recently-posted-jobs`, policy pages)
and lists sitemaps while disallowing search query URLs and several other paths.
robots.txt is crawler guidance, not a jobs API/feed contract or a grant of
collection or redistribution rights. No sitemap or job URL was fetched.

HiringCafe's [Privacy Policy](https://hiringcafe.com/private-policy) (last
updated November 13, 2026; HTTP 200) describes public job-search tools inside
the HiringCafe Job Search Claude Connector and HiringCafe Job Search app for
ChatGPT, including a HiringCafe-operated MCP endpoint, working without a
HiringCafe account for public job tools. It describes consumer assistant
integrations and does not document a public outbound developer API or feed or a
third-party collection or redistribution license. The connector documentation
URL `https://hiringcafe.com/documentation/hiringcafe-claude-connector` returned
HTTP 403 Cloudflare challenge. No connector or MCP endpoint was called.

The main site page and About page also returned HTTP 403 Cloudflare challenge.
No jobs/API endpoint was requested, no scraping or browser automation was
attempted, and no live provider calls were made by code or tests. Evaluation
rests on recorded public policy pages and indexed terms text only; synthetic
fixtures are used for the contract tests.

## Capability and scope

No `hiringcafe` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`, and
`source_adapter` rejects a HiringCafe source with `SOURCE_UNSUPPORTED`.
The `hiringcafe` and `hiring_cafe` IDs are reserved, so a deployment extension
registry that declares either one fails with `SOURCE_ADAPTER_ID_RESERVED`.
Lifting the reservation is part of any permitted re-evaluation.
Discovery, job detail, salary, remote metadata, application redirect, direct
application, and application status are all unsupported and undeclared. The
collection strategy is disabled; no collector enrollment, normalization, raw
provenance, scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/hiringcafe_source_assessment.json`; the recorded evaluation is
`docs/evidence/2026-12-23-mj-req-017-s04-hiringcafe-evaluation.json`; and
`tests/unit/test_hiringcafe_source.py` verifies the unregistered/disabled
capability contract, the absence of collection authority, and the policy
review limits. These fixtures are synthetic metadata only and never stand in
for provider data or live support.

Re-evaluate only after HiringCafe publishes first-party documentation for a
public jobs API or feed with permitted automated collection terms and
applicable request limits, or grants express written permission. Do not scrape
job pages, retry denied requests, call internal endpoints, or use browser
challenge bypasses, proxy rotation, or session state.

## Evidence

- Requirement: [MJ-REQ-017.S04 / issue #305](https://github.com/M-TechLabs/MJobs/issues/305)
- Parent: [MJ-REQ-017 / issue #18](https://github.com/M-TechLabs/MJobs/issues/18)
- Terms: [HiringCafe Terms and Conditions](https://hiringcafe.com/terms-and-conditions) (effective August 28, 2024)
- Robots: [HiringCafe robots.txt](https://hiringcafe.com/robots.txt)
- Privacy policy: [HiringCafe Privacy Policy](https://hiringcafe.com/private-policy) (last updated November 13, 2026)
- Connector documentation URL: [HiringCafe Claude connector documentation](https://hiringcafe.com/documentation/hiringcafe-claude-connector) (HTTP 403 Cloudflare challenge)
- Policy review: public policy pages reviewed read-only; no live jobs/API endpoint request, no retries, no circumvention.
- Recorded evaluation: `docs/evidence/2026-12-23-mj-req-017-s04-hiringcafe-evaluation.json`
