# MJ-REQ-070 public employer endpoint scope

MJ-REQ-070 requires machine-readable endpoints to precede RSS/Atom, structured
HTML, and browser collection when a career site is identified. Issue #71 records
this preference order:

1. official/public ATS endpoint
2. structured JSON
3. public board API
4. RSS/Atom
5. structured HTML
6. browser

The owner decision recorded on issue #71 (2026-12-24) asks for broader vendor
coverage than a few Greenhouse and Lever boards. The earlier acceptance note
requires selecting and documenting the vendor/tenant evidence scope, providing
local adapters for those public employer endpoints, and verifying endpoint
precedence and collection behavior against them. The local 1.0 code-support
scope is the five providers with documented public listing endpoints and
tenant-specific board identity:

| Provider | Public endpoint | Tenant evidence | Listing behavior |
| --- | --- | --- | --- |
| Greenhouse | `https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs` | exact `boards.greenhouse.io/{tenant}`, `job-boards.greenhouse.io/{tenant}/jobs/{id}`, or embed `for={tenant}` link | Public board inventory |
| Lever | `https://api.lever.co/v0/postings/{tenant}` | exact `jobs.lever.co/{tenant}/...` (global) or `jobs.eu.lever.co/{tenant}/...` (eu); canonical tenant is `{region}:{tenant}` | Public posting inventory |
| Recruitee | `https://{tenant}.recruitee.com/api/offers` | exact `https://{tenant}.recruitee.com/o/{slug}` or `/o/{slug}/c/new` link | Public tenant offers |
| Workable | `https://apply.workable.com/api/v1/widget/accounts/{tenant}` | exact `apply.workable.com/{tenant}`, `/j/{shortcode}`, `/j/{shortcode}/apply`, or `jobs.workable.com/{tenant}/widget.js` | Public widget inventory |
| SmartRecruiters | `https://api.smartrecruiters.com/v1/companies/{tenant}/postings` | exact `https://jobs.smartrecruiters.com/{tenant}/{id-slug}` link | Public active company postings, with detail GETs |

The live evidence record
`docs/evidence/2026-12-24-mj-req-070-more-vendor-endpoints.json` records the
earlier single bounded checks: Greenhouse board `greenhouse`, Lever board
`leverdemo`, Workable account `fuseenergy` (capped prefix only), and Recruitee
tenant `ecconsultants`; Ashby and SmartRecruiters were NOT_FETCHED under the
recorded site-rules decisions at that time. Those are provider sample
observations, not employer-tenant acceptance. SmartRecruiters support was added
from official provider documentation in PR #2209 without a live provider read.
The synthetic tests for this scope use synthetic tenants only and contact no
live employer site.

The project acceptance matrix already records the first four collectors and
explicitly names Ashby as skipped breadth work. SmartRecruiters is included
because its public list/detail API binds company identity to posting records.
Ashby is excluded because its published root-level job and apply URLs have no
documented posting ID or shared slug, so the adapter cannot prove they refer to
the same posting. This scope does not claim that a provider tenant has been
observed, that every employer has enabled a public board, or that provider live
behavior has been independently qualified.

The registered public collectors use only bounded public GETs; normalized
Recruitee and SmartRecruiters postings declare `submission_capability` as
`MANUAL_ONLY`, and their application adapters' `capabilities()` declarations
set `submission: false`, `live_form_interaction: false`, and
`document_upload: false`, with only route normalization, form metadata
extraction, human review for uncertainty, and `mock_fixture_upload` true.
SmartRecruiters uses the documented public Posting API list and detail
endpoints; it does not use the separate authenticated `/feed/publications`
route. SmartRecruiters collection
is capped at 50 postings per refresh so its per-posting detail reads stay inside
the existing bounded worker budget. A public endpoint being documented does not
imply access to private or unpublished jobs. Ashby collection stays unsupported
until a documented public response includes an ID that binds both URLs, or both
URLs carry matching board tenant and posting identity.

Official provider documentation:

- SmartRecruiters, [Posting API endpoints](https://developers.smartrecruiters.com/docs/endpoints)
- SmartRecruiters, [Posting API overview](https://developers.smartrecruiters.com/docs/posting-api)

## Synthetic coverage of the recorded scope

- Endpoint builders, tenant extraction, registered-adapter collection, and
  authoritative public-API precedence over an advertised feed:
  `tests/unit/test_company_ats_provider_contracts.py`.
- SmartRecruiters tenant-evidence refusals, list/detail paging, job limit,
  duplicate/malformed/cross-tenant rejection, monitoring inventory validation,
  persisted `collect_source` inventory, and quality endpoint attribution:
  `tests/unit/test_public_ats_endpoint_collectors_71.py`.
- Provider-wide company ATS identity, malformed/cross-tenant/redirect refusal,
  and ambiguous-tenant review refusal:
  `tests/unit/test_company_source_contract_sustain_224.py`.
- Workable and Recruitee detailed collection, fixture and precedence contracts:
  `tests/unit/test_workable_recruitee_ats_collectors.py`.
- Route-intent and redirect-probe boundary coverage for Workable, Recruitee,
  and SmartRecruiters (including the five-provider `COLLECTOR_PROVIDERS`
  boundary and collectorless `DISCOVERY_PROVIDERS` remainder, sanitized
  redirect resolution, unverified blocked-redirect hints, cross-tenant and
  reserved-tenant refusals, unproven-origin approval refusal, review-only
  behavior for a SmartRecruiters tenant outside the collector contract, and
  approved redirect queue/enrollment for Workable, Recruitee, and
  SmartRecruiters):
  `tests/unit/test_route_intent_workable_recruitee_71.py` and
  `tests/integration/test_route_intent_workable_recruitee_71.py`.
- Recruitee and SmartRecruiters application-adapter capability declarations:
  `tests/unit/test_recruitee_adapter_351.py`,
  `tests/unit/test_recruitee_application_adapter.py`, and
  `tests/unit/test_smartrecruiters_application_adapter.py`.

Completion for this code slice means SmartRecruiters has tenant parsing,
registered read-only collection, enrollment and monitoring contracts, synthetic
collection tests, and documented precedence through the existing API collector
strategy, alongside the existing Greenhouse, Lever, Recruitee, and Workable
contracts. Route-intent review persistence, redirect-probe refusal behavior,
and bounded collector admission are covered offline for Workable, Recruitee,
and SmartRecruiters. On current main all five registered public collectors,
including Recruitee and SmartRecruiters, are in
`verified_route_intents.COLLECTOR_PROVIDERS` (commit `8bda231ea`, merged in PR
#2264); an approved `NEW_ATS_TENANT` intent queues one bounded
`COMPANY_DISCOVER` operation only after the existing employer-origin, tenant,
policy, and authorization checks pass, and approval replay returns the same
operation. SmartRecruiters keeps the exact stored route and intent tenant
spelling for provenance while board enrollment uses its canonical tenant
identifier; a SmartRecruiters tenant outside the collector contract remains
review-only. This does not mean live-provider or employer-tenant acceptance,
hosted deployment, UI-filter or other per-vendor UI availability, or
deployment acceptance.
