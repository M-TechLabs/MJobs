# MJ-REQ-018: accessibility/DOM collection stage (rung 7)

Date: 2026-12-24 UTC. Requirement: issue #19 / MJ-REQ-018. Base:
`754ee233da0a2d488998aff7064b097348d48b6d`. Source/test revision validated:
`73c821d4632d87b5e06787210fc8ab29525d1feb` (this evidence document is the only
change after that revision; the PR records the final pushed head).

## Scope delivered

- `services/discovery/sources/contract.py` adds `CollectionStrategy.ACCESSIBILITY`
  and maps it to the existing MJ-REQ-018 rung `ACCESSIBILITY_DOM` at order 7.
  Rung 8 `OCR_FALLBACK` remains in the documented precedence but is not mapped
  to any strategy and depends on issue #132.
- `services/discovery/sources/accessibility_dom.py` adds
  `AccessibilityDomCollection`, which reuses the existing guarded, headless
  `BrowserCollection` envelope (trusted-origin configuration, one-use document
  permit, same-origin route and WebSocket guards, page/time/byte/item bounds,
  normalization and provenance). It overrides only page extraction.
- The stage interprets explicit accessible semantics only:
  - a job card is a native `<article>` or an element with ARIA
    `role="article"`;
  - exactly one heading (native `h1`-`h6` or `role="heading"`) supplies the
    title using its explicit `aria-label` or accessible text;
  - adjacent description-list terms/definitions (`dt`/`dd` or ARIA
    `role="term"`/`role="definition"`) must explicitly label Employer and
    Description; Identifier and Location are optional, unknown labels are
    ignored, and duplicate known labels fail closed;
  - exactly one same-origin, non-root, fragment-free named link supplies the
    posting URL, and duplicate identifiers/URLs or nested cards fail closed;
  - `hidden`, `aria-hidden="true"`, `display:none`, `visibility:hidden`,
    scripts, styles, templates and `noscript` content are excluded before
    interpretation;
  - pages with no explicit card, only plain links/prose, or only structured
    JSON-LD return no postings and fail with `SOURCE_PAYLOAD_INVALID` rather
    than claiming an empty complete inventory. The stage never invents jobs,
    guesses company identity from arbitrary text, or uses OCR.
- `services/discovery/sources/browser.py` extracts the shared browser page
  extraction hook while preserving the existing JSON-LD-first and narrow
  Schema.org microdata behavior for `BrowserCollection`.
- `services/discovery/sources/registry.py` registers the `accessibility`
  provider sharing the browser trusted-origin configuration and bounded runtime.
- `services/discovery/sources/collect.py` treats `ACCESSIBILITY` like the other
  browser-backed strategy for page-budget/collection-contract admission,
  source snapshot eligibility and `search_url` persistence.
- `services/company_discovery/sources.py` admits the `ACCESSIBILITY` collection
  strategy for durable company-source records, and `workers/browser_quiet_hours.py`
  defers scheduled `accessibility` browser-backed discovery during quiet hours.
- Tests added/updated with synthetic fixtures only:
  - `tests/unit/test_accessibility_dom_stage_018.py` (ladder mapping including
    unmapped OCR, native/ARIA semantics, hidden exclusion, fail-closed
    ambiguity/cross-origin/duplicate/empty cases, synthetic browser envelope
    and provider declaration).
  - `tests/integration/test_accessibility_dom_strategy_018.py` (real headless
    Chromium over an intercepted synthetic document whose inline JavaScript
    renders the accessible card, then full `configure_source`/`collect_source`
    persistence as strategy `ACCESSIBILITY`).
  - `tests/unit/test_documented_feed_admission_018.py`,
    `tests/unit/test_extension_point_contracts.py`,
    `tests/unit/test_company_source_capabilities.py`,
    `tests/unit/test_source_adapter_contract_223.py`,
    `tests/unit/test_company_source_contract_sustain_224.py` and
    `tests/integration/test_company_source_view.py` updated for rung 7 and the
    registered browser-backed provider mirror.

## Truthfulness and safety boundaries

- All fixtures are synthetic URLs, payloads and in-memory documents. The
  headless Chromium test intercepts the configured document before any network
  I/O and only renders inline synthetic script; no live sites, provider
  requests, application submissions or GUI windows were opened.
- The accessibility stage requires explicit labelled semantics; it is a narrow
  collection rung, not a general screen-scraper or OCR fallback. Ambiguous or
  unstructured pages fail closed and cannot retire known jobs.
- OCR (rung 8) was intentionally left out and is not simulated or claimed.
  No runtime, model, package or external OCR service was installed or called.
- Canonical acceptance matrices, planning state and the PR queue were not
  edited; those remain coordinator/single-writer owned and requirement
  MJ-REQ-018 / issue #19 remain open.

## Commands executed on `73c821d4632d87b5e06787210fc8ab29525d1feb`

Interpreter: `H:\DEV\MJobs\.venv\Scripts\python.exe`.

```text
-m pytest -q tests/unit/test_accessibility_dom_stage_018.py tests/integration/test_accessibility_dom_strategy_018.py tests/unit/test_browser_semantic_fallback.py tests/integration/test_browser_semantic_strategy_018.py tests/unit/test_documented_feed_admission_018.py tests/unit/test_extension_point_contracts.py tests/unit/test_company_source_capabilities.py tests/unit/test_source_adapter_contract_223.py tests/unit/test_company_source_contract_sustain_224.py tests/integration/test_browser_quiet_hours_155.py --tb=short
```

Result: **150 passed, 108 subtests passed** (zero failed, zero skipped).

Earlier targeted commands run on the identical source/test tree before commit:

```text
-m pytest -q tests/unit/test_accessibility_dom_stage_018.py tests/integration/test_accessibility_dom_strategy_018.py tests/unit/test_browser_semantic_fallback.py tests/unit/test_browser_discovery_page_crash_retry.py tests/unit/test_browser_shared_http_234.py tests/integration/test_browser_semantic_strategy_018.py tests/integration/test_mj_req_018_strategy_precedence.py tests/integration/test_mj_req_018_documented_feed_provider_strategy.py tests/unit/test_documented_feed_admission_018.py tests/unit/test_source_strategy_admission.py tests/unit/test_collection_completion_403.py --tb=short
```

Result: **146 passed, 20 subtests passed**.

```text
-m pytest -q tests/unit/test_extension_point_contracts.py tests/unit/test_company_source_capabilities.py tests/unit/test_source_adapter_contract_223.py tests/unit/test_company_source_contract_sustain_224.py tests/unit/test_operation_types_contract_sustain_158.py tests/integration/test_browser_quiet_hours_155.py --tb=short
```

Result: **80 passed, 123 subtests passed**.

```text
-m pytest -q tests/integration/test_company_source_view.py tests/unit/test_company_ats_provider_contracts.py tests/unit/test_hiringcafe_source.py tests/unit/test_dice_source_capabilities.py tests/unit/test_aggregator_provider_assessment_contract.py --tb=short
```

Result: **135 passed, 4 skipped** (PostgreSQL-gated cases require
`MJOBS_TEST_POSTGRES_URL`; not counted as passed), 2 subtests passed.

Also passed on the exact validated revision: `py_compile` for changed Python
files, `python -m tools.verification.commit_provenance --commit HEAD`,
`python -m tools.verification.catalogue`,
`python -m tools.verification.progress validate`,
`python -m tools.verification.progress_dashboard --check`,
`python -m tools.ci.check_repository`, `python -m tools.ownership_index --check`
and `git diff --check`.

## NOT_RUN / remaining gaps

- `NOT_RUN`: full repository test suite locally (task prohibits full suites),
  live provider/network verification, PostgreSQL-gated tests, hosted
  `CI / required`, independent non-author exact-head review, deployment and
  any OCR runtime/fallback tests (rung 8 depends on issue #132 and is
  explicitly out of scope).
- Remaining MJ-REQ-018 gaps include level 8 OCR, broader documented-feed
  provenance, and broader provider coverage; this slice is a `Refs #19`
  partial-rung implementation and does not close issue #19 or change
  canonical acceptance records.

## Main merge reconciliation (2026-12-24 UTC)

Merged `origin/main` at `1519ffc12ed200a688e6e8368f67de34fa332213` into the
branch without conflicts. The new MJ-REQ-017 initial-sources registry
reconciliation fixture and test now include the registered `accessibility`
provider with its `ACCESSIBILITY` strategy and `DISCOVERY`-only declaration,
without relaxing the exact registry-membership or capability checks. Targeted
registry, capability, provider-mirror and accessibility/DOM tests were rerun on
the merged revision; the PR records the resulting pushed head.
