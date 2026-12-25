# MJ-REQ-070 public employer endpoint scope

MJ-REQ-070 requires machine-readable endpoints to precede RSS/Atom, structured
HTML, and browser collection when a career site is identified. Its local 1.0
vendor scope is the five providers with documented public listing endpoints and
tenant-specific board identity:

| Provider | Public endpoint | Listing behavior |
| --- | --- | --- |
| Greenhouse | `boards-api.greenhouse.io/v1/boards/{tenant}/jobs` | Public board inventory |
| Lever | `api.lever.co/v0/postings/{tenant}` | Public posting inventory |
| Recruitee | `{tenant}.recruitee.com/api/offers` | Public tenant offers |
| Workable | `apply.workable.com/api/v1/widget/accounts/{tenant}` | Public widget inventory |
| SmartRecruiters | `api.smartrecruiters.com/v1/companies/{tenant}/postings` | Public active company postings, with detail GETs |

The project acceptance matrix already records the first four collectors and
explicitly names Ashby and SmartRecruiters as skipped breadth work. SmartRecruiters
is included because its public list/detail API binds company identity to posting
records. Ashby is excluded because its published root-level job and apply URLs
have no documented posting ID or shared slug, so the adapter cannot prove they
refer to the same posting. It does not claim that a
provider tenant has been observed, that every employer has enabled a public
board, or that provider live behavior has been independently qualified.

The new adapters use only bounded public GETs and declare no submission
capability. SmartRecruiters uses the documented public Posting API list and
detail endpoints; it does not use the
separate authenticated `/feed/publications` route. SmartRecruiters collection
is capped at 50 postings per refresh so its per-posting detail reads stay inside
the existing bounded worker budget. A public endpoint being documented does not
imply access to private or unpublished jobs. Ashby collection stays unsupported
until a documented public response includes an ID that binds both URLs, or both
URLs carry matching board tenant and posting identity.

Official provider documentation:

- SmartRecruiters, [Posting API endpoints](https://developers.smartrecruiters.com/docs/endpoints)
- SmartRecruiters, [Posting API overview](https://developers.smartrecruiters.com/docs/posting-api)

Completion for this code slice means SmartRecruiters has tenant parsing,
registered read-only collection, enrollment and monitoring contracts, synthetic
collection tests, and documented precedence through the existing API collector
strategy. It does not mean live-provider, hosted, UI-filter, or deployment
acceptance.
