# MJ-REQ-100 grounding guard hardening — 2026-12-22

## Decision

**Issue #101 and MJ-REQ-100 remain OPEN/PARTIAL.** This slice closes three defects in the generated employer-context guard added by PR #1897. No canonical matrix, requirement index or planning record changed.

- Tested revision: `de93596c46b15fc7993c095c6799ae685646f91f`
- Base: `76d927eb3d792ecc97b15ebdc501daddd99067ba`
- Environment: Windows, Python 3.12.10 from the pinned shared `.venv`; web checks used the shared `node_modules` through a temporary junction, removed afterwards.

## Defects reproduced on the base revision

A probe of `_summary_has_source_support` returned "supported" for all of these:

- `arm` from "pharmacy", `profit` from "non-profit", `5 million` from "2.5 million"
- a tag name, script text, comment text and attribute text

The check also ran only at generation, so a saved revision could be approved and used in a letter without being checked again.

## Behaviour now

- A claim must match whole words. Hyphenated compounds, decimals and thousands separators count as one token.
- Evidence is the visible text of the excerpt, one paragraph, list item or table cell at a time, or the attributed employer statement.
- A cut-off final word and unterminated markup are not evidence.
- Approval raises `COMPANY_CONTEXT_SUMMARY_UNSUPPORTED` (HTTP 409). Rejection stays available.
- Saved revisions that fail report `source_support: UNSUPPORTED`, are not `user_approved`, and are left out of cover letters. History is retained.
- The review panel says so, disables approval, and has a message for the new refusal code.

Two existing tests in `tests/integration/test_company_context_refresh.py` had summaries quoting a JSON-LD script block that the statement extractor had rejected (other organisation, shared or unverified alias). They now quote visible page text and assert that the script quote is refused.

## Checks on the tested revision

| Check | Result |
| --- | --- |
| Cover-letter, company-context and application-kit pytest files (14 files) | 121 passed, 1 skipped, 110 subtests passed |
| Catalogue, progress validation, dashboard freshness | PASS |
| Commit provenance (`--strict`), public repository policy, `git diff --check` | PASS |

Run on the same file contents before the commit:

| Check | Result |
| --- | --- |
| `vitest run company` (16 files, includes `company-generated-context.test.tsx`) | 130 passed |
| `tsc --noEmit`; ESLint on the two changed web files | PASS |

## Not run

Secret scan (the pinned binary is Linux-only), full test suite, PostgreSQL/Redis, browser tests, production web build, UI before/after screenshots, live provider or employer pages, installed deployment, hosted CI and independent review. All fixtures were synthetic. External application submission remains OFF.

Screenshots are required by project guidance for `apps/web` changes and are still owed before a pull request is ready.

## Remaining gaps

- [ ] The check is lexical, not semantic. A whole-word quote can still drop a negation or qualifier ("does not build weapons" permits "build weapons").
- [ ] The excerpt is the first 8,000 characters of raw markup. Pages with large heads may leave little visible text there, and meta descriptions no longer count, so more real refreshes may be refused. Not measured on real pages.
- [ ] Text hidden only through a stylesheet class is still read as visible.
- [ ] The generated `company_name` is not checked when the revision is saved; a mismatch is only omitted later from the letter.
- [ ] Live-provider and deployment acceptance, and integration-owner adjudication of the full MJ-REQ-100 criteria.
