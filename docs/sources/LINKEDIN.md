# LinkedIn source evaluation — MJ-REQ-017.F01

**Status:** blocked; no adapter or capabilities declared.

**Last checked:** 2026-12-23 UTC.

## Verified blocker

No public unauthenticated outbound LinkedIn jobs retrieval API or feed contract
for third-party collection was found. The
[LinkedIn User Agreement](https://www.linkedin.com/legal/user-agreement)
(effective November 3, 2025; HTTP 200) prohibits scraping or copying the
Services and unauthorized automated access. LinkedIn's
[Prohibited software and extensions](https://www.linkedin.com/help/linkedin/answer/a1341387/prohibited-software-and-extensions?lang=en)
help page (HTTP 200) quotes User Agreement Section 8.2, including the
prohibition on "software, devices, scripts, robots or any other means or
processes (such as crawlers, browser plugins and add-ons or any other
technology) to scrape or copy the Services, including profiles and other data
from the Services", and directs integrations to "LinkedIn's official APIs,
approved partner workflows, and authorized paths" such as OAuth-based
workflows.

[LinkedIn robots.txt](https://www.linkedin.com/robots.txt) (HTTP 200) states:
"The use of robots or other automated means to access LinkedIn without the
express permission of LinkedIn is strictly prohibited." It points crawlers to
the [LinkedIn Crawling Terms and Conditions](https://www.linkedin.com/legal/crawling-terms)
(last revised May 25, 2017; HTTP 200), which require express permission for
automated crawling and indexing, confine approved crawling data to search
indexing for display in a publicly available search engine unless separately
approved, and prohibit transferring collected data in bulk or using it in a
competitive service. robots.txt is crawler guidance, not a jobs API/feed
contract or third-party collection license.

LinkedIn's official
[Job Posting API](https://learn.microsoft.com/en-us/linkedin/talent/job-postings/api/overview)
documentation (HTTP 200; last updated 2026-12-04) describes an approved-partner
API for posting jobs to LinkedIn on behalf of customers, requiring a signed API
agreement and OAuth. It states that LinkedIn is currently not accepting new
partnerships for the Job Posting API. It is not an open job-search or retrieval
feed.

No jobs or API endpoint was requested, no scraping or browser automation was
attempted, and no live provider calls were made by code or tests. No retries,
alternate headers, proxy, session state, or anti-bot/access-control
circumvention was used. Evaluation rests on read-only public policy and
documentation pages; synthetic fixtures are used for the contract tests.

## Capability and scope

No `linkedin` source is registered in `DEFAULT_SOURCE_ADAPTER_REGISTRY`, and
`source_adapter` rejects a LinkedIn source with `SOURCE_UNSUPPORTED`. Discovery,
job detail, salary, remote metadata, application redirect, direct application,
and application status are all unsupported and undeclared. The collection
strategy is disabled; no collector enrollment, normalization, raw provenance,
scheduling, or external application submission path exists.

The deterministic contract fixture is
`tests/fixtures/linkedin_source_assessment.json`; the recorded evaluation is
`docs/evidence/2026-12-23-mj-req-017-f01-linkedin-evaluation.json`; and
`tests/unit/test_linkedin_source.py` verifies the unregistered/disabled
capability contract, the absence of collection authority, and the policy
review limits. These fixtures are synthetic metadata only and never stand in
for provider data or live support.

Re-evaluate only after LinkedIn publishes first-party documentation for an
unauthenticated public jobs API or feed with permitted automated collection
terms and applicable request limits, or grants express written permission.
