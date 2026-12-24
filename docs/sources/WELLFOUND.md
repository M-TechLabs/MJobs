# Wellfound source evaluation — MJ-REQ-017.S03

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No first-party documentation for an unauthenticated outbound Wellfound jobs API
or public job feed was found. Wellfound publishes no documented public jobs API,
and rendered listing pages are not a documented collection contract. The
publicly indexed [Wellfound Talent General Terms](https://wellfound.com/terms)
prohibit using any automated system to access the Site or Services in a manner
that produces more bandwidth or load than a human could reasonably produce, and
restrict automated harvesting, copying or distribution of content except as
expressly permitted.

Two single, bounded, unauthenticated GETs were made with a 6-second timeout, no
cookies, no custom headers, and redirect following disabled:

- `https://wellfound.com/robots.txt` returned HTTP 403 with a
  `text/html; charset=UTF-8` Cloudflare "Access Restricted | Wellfound" page
  carrying `<meta name="robots" content="noindex, nofollow">`.
- `https://wellfound.com/terms` returned HTTP 403 with the same access-restricted
  page and metadata.

The robots policy itself could not be read because the request was denied. No
retry, alternate headers, browser emulation, proxy, cookie/session state, or
other access-control workaround was attempted. No listing, search, feed, or job
endpoint was probed after those denials.

## Capability and scope

No `wellfound` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`, and
`source_adapter` rejects a Wellfound source with `SOURCE_UNSUPPORTED`.
Discovery, job detail, salary, remote metadata, application redirect, direct
application, and application status are all unsupported and undeclared. The
collection strategy is disabled; no collector enrollment, normalization, raw
provenance, scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/wellfound_source_assessment.json`; the recorded evaluation is
`docs/evidence/2026-12-23-mj-req-017-s03-wellfound-evaluation.json`; and
`tests/unit/test_wellfound_source.py` verifies the unregistered/disabled
capability contract and the bounded-check limits. These fixtures are synthetic
metadata only and never stand in for provider data or live support.

Re-evaluate only after Wellfound publishes first-party documentation for an
unauthenticated public jobs API or feed, including its supported access method
and applicable request limits, or grants express written permission. Do not
retry the denied requests using session state, alternate clients, or techniques
intended to evade access controls.

## Evidence

- Requirement: [MJ-REQ-017.S03 / issue #304](https://github.com/M-TechLabs/MJobs/issues/304)
- Parent: [MJ-REQ-017 / issue #18](https://github.com/M-TechLabs/MJobs/issues/18)
- Terms: [Wellfound Talent General Terms](https://wellfound.com/terms)
- Live check: two read-only unauthenticated GETs (`robots.txt`, `terms`), both HTTP 403; no retries and no listing/feed requests.
- Recorded evaluation: `docs/evidence/2026-12-23-mj-req-017-s03-wellfound-evaluation.json`
