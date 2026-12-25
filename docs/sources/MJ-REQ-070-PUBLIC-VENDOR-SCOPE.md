# MJ-REQ-070 public employer endpoint scope

MJ-REQ-070 requires machine-readable endpoints to precede RSS/Atom, structured
HTML, and browser collection when a career site is identified. Its local 1.0
vendor scope is the six providers with documented public listing endpoints and
tenant-specific board identity:

| Provider | Public endpoint | Listing behavior |
| --- | --- | --- |
| Greenhouse | `boards-api.greenhouse.io/v1/boards/{tenant}/jobs` | Public board inventory |
| Lever | `api.lever.co/v0/postings/{tenant}` | Public posting inventory |
| Recruitee | `{tenant}.recruitee.com/api/offers` | Public tenant offers |
| Workable | `apply.workable.com/api/v1/widget/accounts/{tenant}` | Public widget inventory |
| Ashby | `api.ashbyhq.com/posting-api/job-board/{tenant}` | Public listed job-board inventory |
| SmartRecruiters | `api.smartrecruiters.com/v1/companies/{tenant}/postings` | Public active company postings, with detail GETs |

The project acceptance matrix already records the first four collectors and
explicitly names Ashby and SmartRecruiters as skipped breadth work. This scope
therefore treats all six as expected for code support. It does not claim that a
provider tenant has been observed, that every employer has enabled a public
board, or that provider live behavior has been independently qualified.

The new adapters use only bounded public GETs and declare no submission
capability. Ashby collection uses the documented public Job Postings API and
drops entries explicitly marked unlisted. Its documented root-level job and
apply URL forms are accepted alongside tenant-prefixed board routes; URLs on
other hosts and explicit path tenant mismatches are rejected. The API request
itself remains scoped to the detected board tenant. SmartRecruiters uses the
documented public Posting API list and detail endpoints; it does not use the
separate authenticated `/feed/publications` route. SmartRecruiters collection
is capped at 50 postings per refresh so its per-posting detail reads stay inside
the existing bounded worker budget. A public endpoint being documented does not
imply access to private or unpublished jobs.

Official provider documentation:

- Ashby, [Job Postings API](https://developers.ashbyhq.com/docs/public-job-posting-api)
- SmartRecruiters, [Posting API endpoints](https://developers.smartrecruiters.com/docs/endpoints)
- SmartRecruiters, [Posting API overview](https://developers.smartrecruiters.com/docs/posting-api)

Completion for this code slice means both providers have tenant parsers,
registered read-only collectors, enrollment contracts, monitoring validation,
synthetic collection tests, and documented precedence through the existing API
collector strategy. It does not mean live-provider, hosted, UI-filter, or
deployment acceptance.
