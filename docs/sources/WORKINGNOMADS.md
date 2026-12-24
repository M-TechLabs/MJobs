# Working Nomads source evaluation — MJ-REQ-017.S05

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No first-party documented public unauthenticated jobs API or feed contract was
found. The [Working Nomads Terms of Service](https://www.workingnomads.com/terms-and-conditions),
displayed as last updated 11 March 2025, grant only a limited right to access
and use the Platform and its functionalities for their intended purpose
(section 2.2) and prohibit accessing or using the Service to build a
competitive product or service (section 3.1(d)). The site footer links the
label "API" directly to `https://www.workingnomads.com/api/exposed_jobs/`
without any accompanying documentation, request limits, or grant of collection
rights. The [FAQ](https://www.workingnomads.com/faq) does not describe an API or
developer terms. The 2026-11-05 issue #306 read-only feasibility checkpoint
reached the same unresolved permission boundary.

Four single, bounded, unauthenticated GETs were made with a 6-second timeout,
no cookies, no custom headers, and redirect following disabled:

- `https://www.workingnomads.com/terms-and-conditions` returned HTTP 200
  `text/html; charset=utf-8` with the Terms of Service text above.
- `https://www.workingnomads.com/robots.txt` returned HTTP 200 `text/plain`
  with `User-agent: *`, an empty `Disallow`, and a sitemap URL. Generic crawler
  allowance is not provider authorization for API/feed collection and does not
  override the Terms.
- `https://www.workingnomads.com/faq` returned HTTP 200 `text/html; charset=utf-8`
  with no API or developer contract.
- `https://www.workingnomads.com/about-us` returned HTTP 200
  `text/html; charset=utf-8` with no API or developer contract.

No retry, alternate headers, browser emulation, proxy, cookie/session state, or
other access-control workaround was attempted. No jobs/API endpoint was
requested; the undocumented footer endpoint was not probed because the
permission boundary is unresolved.

## Capability and scope

No `workingnomads` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`,
and `source_adapter` rejects a Working Nomads source with `SOURCE_UNSUPPORTED`.
Discovery, job detail, salary, remote metadata, application redirect, direct
application, and application status are all unsupported and undeclared. The
collection strategy is disabled; no collector enrollment, normalization, raw
provenance, scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/workingnomads_source_assessment.json`; the recorded evaluation
is `docs/evidence/2026-12-23-mj-req-017-s05-workingnomads-evaluation.json`; and
`tests/unit/test_workingnomads_source.py` verifies the unregistered/disabled
capability contract, the absence of collection authority, and the
bounded-check limits. These fixtures are synthetic metadata only and never
stand in for provider data or live support.

Re-evaluate only after Working Nomads publishes first-party documentation for
an unauthenticated public jobs API or feed with permitted automated collection
terms and applicable request limits, or grants express written permission. Do
not request the undocumented API route or retry with session state, alternate
clients, or techniques intended to evade access controls.

## Evidence

- Requirement: [MJ-REQ-017.S05 / issue #306](https://github.com/M-TechLabs/MJobs/issues/306)
- Parent: [MJ-REQ-017 / issue #18](https://github.com/M-TechLabs/MJobs/issues/18)
- Terms: [Working Nomads Terms of Service](https://www.workingnomads.com/terms-and-conditions) (sections 2.2 and 3.1(d))
- Robots: [Working Nomads robots.txt](https://www.workingnomads.com/robots.txt)
- Live check: four read-only unauthenticated GETs to public policy pages, all HTTP 200; no retries and no jobs/API endpoint requests.
- Recorded evaluation: `docs/evidence/2026-12-23-mj-req-017-s05-workingnomads-evaluation.json`
