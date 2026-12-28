# MJ-REQ-172 / Issue #173 — defensive web safeguards candidate

- Requirement: `MJ-REQ-172` (Security — Web), GitHub issue #173.
- Disposition: **OPEN / PARTIAL**. Issue #173 stays open; canonical planning
  and acceptance matrices are unchanged. This record is author evidence, not
  independent review, hosted CI, deployment proof, or owner-approved closure.
- UTC: 2026-12-28T11:34:59Z.
- Worktree: `H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish`, branch
  `MulattoTech/dsh-0505-173-finish`.
- Assigned protected base:
  `c90cb6d0a014fa2e704ddd369671bdc349fe8265`. Read-only `origin/main` at
  preparation time was `c556cfebc14ad62e61aab27ef839063f17a1f5f4`, whose first
  parent is `c90cb6d0a` and whose only delta is five unrelated issue #232
  fixture-guard commits (`tests/unit/test_dev_fixture_guard.py`,
  `tools/dev_fixture_guard.py`). The assigned base is an ancestor of both this
  candidate and the observed main.
- Continuation verification: the assigned protected main object
  `c12568c809948de3e22c791e58b0e5cd004dda6f` was present and became the
  observed live main before continuation edits. Before publication, live
  `origin/main` had advanced to `8cdb6f40857610f7ea06def7b647aec585210f02`
  (four unrelated issue #136 commits: two evidence docs, one browser test, and
  one unit test), and `git merge-tree --write-tree HEAD origin/main` produced
  clean tree `903ace095cd734bda723343033d69552383d6ab8` with exit 0 and no
  overlap with any changed path on this branch. No force-push or history
  rewrite was used.
- Candidate code head tested:
  `bb098f0b7835809ab955caa076858d29582f1f2c` (tree
  `508fd647486708e3e6fbe9479e3b1aa098ffb61f`), followed only by this
  docs-only evidence record. This candidate repairs the two blocking
  `structured_text` defects from the independent non-author NO-GO on exact
  head `6d68e09efe1d69bc36d403ba00051f269837daa3`. Earlier candidate heads
  `9763a2a0f...`, `77614746c...`, `9aa6e5f6b...`, `135d305e7...`,
  `e74772dbf...`, `c9618b774...`, `cc2da4895...`, `c0d08f688...`,
  `e8fe6ebc9...`, `d10498c74...`, `79739dda5...`, `555efb841...`,
  `6ee9a565e...`, `5b8a8e60c...`, `e725da9c0...`, `92c3b2115...`,
  `c24ef77d3...`, and `6d68e09ef...` remain preserved in history. The final
  published head is recorded in the PR description.
- Preserved prior work: the old `finishline-173-preview-followthrough`
  worktree (whose base-child commit `47fa8c361` is adopted unchanged),
  `dsh-harden-evidence-link-173`, `paced-0728-retry-173-source`,
  `sweep-1221-173`, `sweep-1237-173`, and `MulattoTech/finish-173-security`
  were not modified or deleted. Held PR #2299, authentication ownership, and
  all existing safeguards were untouched. Open PR #1964 overlaps
  `docs/security/web_request_boundary.md`, so that file was deliberately left
  unchanged.

## Candidate commits

1. `47fa8c361` — `fix(discovery): exclude embedded content from posting text`:
   `structured_text` decomposes `iframe`, `object`, and `embed` alongside
   `script`, `style`, `noscript`, and `template`, so embedded fallback content
   never enters third-party job-description text. Added inert synthetic unit
   coverage.
2. `71db098e9` — `chore(web): reuse safeExternalHref for source evidence links`:
   selected-application and preserved-route links in `SourceValueEvidence` use
   the shared credential-free HTTP(S) `safeExternalHref` guard; malformed and
   credentialed values stay inert while surrounding copy is unchanged.
3. `76fb326ba` — `test(api): cover fixed AI validation error envelopes`: two
   synthetic fixed-code/shape controls for AI task settings and cost policy.
4. `b6d43a853` — `test(security): pin public error envelopes and validation
   privacy`: ordinary body, query, and malformed-JSON validation privacy,
   fixed credential/AI envelopes, handled 403/404/405 JSON errors with
   security headers, public-host HSTS, `no-store`, no `Set-Cookie`, and
   unchanged persisted profile on synthetic local/public hosts.
5. `c3a906781` — `test(web): cover profile validation recovery`: an ordinary
   synthetic configured-public-host caller is rejected on invalid profile
   input without echo or persisted change, then saves a versioned valid update
   with API and SQLite readback and no `Set-Cookie`.
6. `05214b9b4` — `test(web): mount inert posting quote rendering proof`:
   mounted DOM test with an inert synthetic safe-format posting-quote fixture
   proves job-description quote HTML remains text and creates no `strong`
   element.
7. `9763a2a0f` — `fix(web): validate scoped resume preview links`: measured PDF
   preview links must match the selected profile, job, preview, and
   `resume.pdf` path before review or generation is offered; otherwise the link
   is marked unavailable and generation stays disabled.
8. `77614746c` — `fix(discovery): sanitize TestedRecruits listing text with
   shared structured_text`: TestedRecruits pre-flattened listing descriptions
   with a duplicate `_plain_text` helper that removed only
   `script`/`style`/`noscript`/`template`, so active `iframe`/`object` fallback
   text and `hidden`/`style="display:none"` content survived into both the raw
   item and the normalized posting text. `_plain_text` now delegates to the
   shared `structured_text` sanitizer while preserving its space-collapsed
   style. A synthetic regression first failed with the iframe fallback sentinel
   present in the raw and normalized description, then passed after the fix.

## Focused lock-matched validation (exact code candidate `9763a2a0f`)

Continuation validation at exact code head
`77614746c76268c44a1055db4188016424ec3792` (then followed only by this
docs-only evidence update): the new TestedRecruits regression failed before
the fix (`iframe fallback sentinel` present in both raw and normalized
description) and passed after the fix; the combined TestedRecruits unit,
TestedRecruits integration, focused #173 description and structured-text group
passed `85 passed, 9 subtests passed`; an exact-head rerun of TestedRecruits
unit/integration plus `test_job_description_active_embeds_173.py` passed
`69 passed`; the focused #173 group passed `29 passed, 9 subtests passed`;
the boundary group passed `147 passed, 122 subtests passed`; mounted
`tests/browser/test_third_party_job_description_rendering_173.py` passed
`1 passed`; lock-matched Vitest passed `7 files, 79 tests`; the protected
`prepare-worker-python.ps1 -ExpectedHead 77614746c76268c44a1055db4188016424ec3792`
check exited 0 with `No broken requirements found.`; `git diff --check` was
clean; and `python -m tools.verification.commit_provenance --commit
77614746c76268c44a1055db4188016424ec3792` returned PASS. Memory before runs
remained above 8 GiB free physical and below 90% committed.

Runs were headless, offline, synthetic, and sequential; no browser GUI/dialog,
WSL, Docker, live-network probe, exploit, or full suite was used. Free physical
memory was 19.92–22.66 GiB and committed memory 62.4–65.5% before runs (8 GiB
free and 90% committed boundaries preserved).

- Python environment: workspace `.venv` (Python 3.12.10) with
  `requirements.lock` -> `requirements.txt` effective SHA256
  `0D2B46F83633CEA05C38E2C09F7CA1BE4C675423E3B93E30EDD722D0B373EF1E` and
  `.github/test-requirements.txt` SHA256
  `809D42169B35D0909DB670A73E8649C342294ECAEB879870BF152802BBE59941`
  identical to the preserved worktree source. The protected
  `H:\DEV\MJobs-campaign\handoffs\prepare-worker-python.ps1 -Worktree
  H:\DEV\Orca\workspaces\MJobs\dsh-0505-173-finish -ExpectedHead <exact head>
  -CheckOnly` check passed (exit 0): worktree root and exact HEAD verified,
  workspace interpreter is Git-ignored and not a link, isolated Python 3.12.10
  at the workspace `.venv`, lock/test-requirement dry-run resolution produced
  no install diff, and `pip check` reported `No broken requirements found.`
  The focused Python checks below used that protected workspace interpreter.
- Focused pytest:
  `tests/unit/test_job_description_active_embeds_173.py`,
  `tests/unit/test_structured_text_web_security_sustain_173.py`,
  `tests/unit/test_structured_posting_descriptions.py`,
  `tests/unit/test_validation_error_privacy.py`,
  `tests/integration/test_web_error_envelope_privacy_173.py`,
  `tests/integration/test_web_validation_recovery_173.py`
  -> `29 passed, 9 subtests passed in 6.31s`.
- Affected existing web boundary pytest:
  `tests/integration/test_web_security_sustain_173.py`,
  `tests/integration/test_web_security_remote_boundary_173.py`,
  `tests/unit/test_request_security_boundary.py`,
  `tests/unit/test_public_host_deployment.py`,
  `tests/unit/test_security_boundary_contract.py`
  -> `147 passed, 122 subtests passed in 18.61s`. This covers normal
  local-host reads, public-host same-origin authorization, refusal to trust
  spoofed Access/proxy/cookie headers, Host allow-list, CSP, and no API-issued
  session cookie.
- Lock-matched web dependencies: `apps/web/node_modules` copied from an idle
  worktree whose `package-lock.json` SHA256
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C` matches
  this base; Vitest 5.0.3. `vitest run` on
  `src/source-value-evidence.test.tsx`, `src/safe-external-url.test.ts`,
  `src/resume-page-fit.test.tsx`, `src/resume-page-fit-job-scope.test.tsx`,
  `src/ai-job-evidence-dom-173.test.tsx`, `src/ai-job-evidence.test.tsx`, and
  `src/ai-search-provenance.test.tsx`
  -> `7 files passed (7)`, `79 tests passed (79)`. The 0% coverage summary is
  not a coverage measurement.
- Web static/compile checks: `tsc --noEmit` exit 0; targeted `eslint` on the
  changed web files exit 0; `vite build` exit 0 from the exact source bytes
  (ignored `apps/web/dist`).
- Mounted synthetic browser check:
  `tests/browser/test_third_party_job_description_rendering_173.py`
  -> `1 passed in 8.64s` using headless Chromium against the local loopback API
  and built assets, with zero external requests and synthetic provider data.
- Hygiene: `git diff --check c90cb6d0a..HEAD` clean;
  `python -m tools.verification.commit_provenance --commit <sha>` PASS on all
  seven code/test commits.

## Continuation posting-sanitization hardening (exact code head `9aa6e5f6b`)

- `9aa6e5f6b` — `fix(discovery): close hidden-content sanitizer gaps in
  posting text`: `structured_text` now strips CSS comments before matching
  hidden style declarations and treats `visibility:collapse` as hidden, so
  commented or collapsed third-party posting content cannot enter extracted
  text or evidence. `TestedRecruits` now chooses the first description cell
  with non-empty sanitized text instead of selecting by unsanitized
  `get_text`, so hidden or active-only content in an earlier cell cannot blank
  out a later visible description.
- New synthetic regressions failed before the fix: the commented/collapsed
  style fixture returned all three hidden sentinels, and the TestedRecruits
  hidden/iframe first-cell fixture returned an empty raw and normalized
  description. After the fix the two new regressions pass, the focused
  TestedRecruits and #173 description group passed `87 passed, 9 subtests
  passed`, and the affected discovery group passed `439 passed, 101 subtests
  passed`. Lock-matched web focused Vitest passed `7 files, 79 tests`,
  including the mounted inert posting-quote fixture.
- Protected setup `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  9aa6e5f6b8d7668b841747624bed921187db19ca` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit 9aa6e5f6b8d7668b841747624bed921187db19ca`
  PASS; `git diff --check` clean. Free physical memory was 20.07 GiB and
  committed memory 77.6% before runs. No full suite, Docker/WSL, live probe,
  browser GUI, real data, or nested worker was used. Changed paths have no
  overlap with open PRs.

## Continuation visible-rendering sanitization (exact code head `135d305e7`)

- `135d305e7` — `fix(discovery): omit closed disclosure content from posting
  text (Refs #173)`: `structured_text` now decomposes non-rendered `head`/`title`
  metadata and closed `dialog` elements, keeps only the first direct `summary`
  of closed `details` while discarding its hidden body, and treats inline
  `content-visibility:hidden` as hidden; open `dialog`/`details` content and
  visible summaries remain readable. This closed the visible-description
  selection gap where a first TestedRecruits description cell containing only a
  closed dialog/details body or `content-visibility:hidden` text produced
  non-empty sanitized text and prevented selecting a later visible cell.
- New synthetic regressions failed before the fix (structured text returned the
  closed dialog, closed details body, `content-visibility:hidden`, and head
  title sentinels; TestedRecruits selected the hidden first cell instead of the
  visible second cell) and passed after it. Exact-head focused and affected
  group on `135d305e725728fb4b01f8643ba3875c6f031689`: `738 passed, 337 subtests
  passed in 27.92s`. Lock-matched focused web Vitest: `7 files passed (7)`,
  `79 tests passed (79)` including the mounted inert posting-quote fixture.
  Inert mounted browser readback
  `tests/browser/test_third_party_job_description_rendering_173.py`:
  `1 passed in 9.55s` (headless Chromium, synthetic local fixture). Protected
  `prepare-worker-python.ps1 -Worktree H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish
  -ExpectedHead 135d305e725728fb4b01f8643ba3875c6f031689` exited 0
  (`No broken requirements found.`); `commit_provenance --commit
  135d305e725728fb4b01f8643ba3875c6f031689` PASS; `git diff --check` clean.
  Free physical memory was 21.51–22.89 GiB and committed memory 75–79% during
  the runs; no full suite, Docker/WSL, live probe, exploit, browser GUI, real
  data, or nested worker was used.

## Continuation visibility override and style declaration correctness (exact code head `e74772db`)

- `e74772db` — `fix(discovery): preserve visible text from hidden ancestors
  (Refs #173)`: `structured_text` previously removed an entire subtree for
  `visibility:hidden` and matched hidden declarations with one regex, so a
  descendant with `visibility:visible` under a `visibility:hidden` ancestor
  was dropped even though browsers render it, last-winning/`!important`
  declarations were not honored, and comment-like text inside quoted CSS
  values could hide or leak content. Inline declarations now use a
  quote/paren/comment-aware parser with CSS last-winning and `!important`
  resolution; visibility is inherited through hidden ancestors and visible
  overrides/siblings are retained while unreachable hidden text is removed.
  Added inert synthetic structured-text regressions for hidden ancestors with
  visible siblings, overridden/important declarations, and quoted/commented
  style values, plus TestedRecruits listing regressions proving a hidden
  ancestor cell is skipped and visible sibling content under a hidden ancestor
  survives raw listing and normalized posting text.
- Three new visibility/declaration regressions failed before the fix (visible
  sibling under a hidden ancestor dropped; overridden hidden declarations
  wrongly removed visible text; TestedRecruits hidden ancestor produced an
  empty description) and passed after it. Exact-head focused and affected
  group on `e74772dbf265cbf2c624bafbc4ac7c27fa95ea43`: `747 passed, 337
  subtests passed in 22.82s`. Lock-matched focused web Vitest: `7 files passed
  (7)`, `79 tests passed (79)` including the mounted inert posting-quote
  fixture. Inert headless mounted browser readback
  `tests/browser/test_third_party_job_description_rendering_173.py`:
  `1 passed in 10.04s` with locked packages and built assets under 18.22 GiB
  free physical and 73% committed memory. Protected
  `prepare-worker-python.ps1 -Worktree H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish
  -ExpectedHead e74772dbf265cbf2c624bafbc4ac7c27fa95ea43` exited 0
  (`No broken requirements found.`); `commit_provenance --commit
  e74772dbf265cbf2c624bafbc4ac7c27fa95ea43` PASS; `git diff --check` clean.
  No full suite, Docker/WSL, live probe, exploit, browser GUI, real data, or
  nested worker was used. `_HIDDEN_STYLE` remains exported unchanged for its
  existing company-context importer.

## Continuation inline whitespace and hidden sibling spacing (exact code head `c9618b774`)

- `c9618b774` — `fix(discovery): normalize inline whitespace and hidden
  sibling spacing (Refs #173)`: `structured_text` previously treated literal
  source newlines inside paragraphs and nested inline formatting as line
  breaks instead of HTML whitespace, splitting legitimate pretty-printed
  descriptions; it also dropped whitespace-only text inherited under
  `visibility:hidden` ancestors, joining visible sibling spans together.
  Source whitespace is now collapsed outside `pre`/`textarea` before block and
  `br` boundaries are inserted, and hidden-ancestor whitespace is retained
  only when a visible descendant survives. Added inert synthetic
  structured-text regressions for nested inline formatting/source whitespace,
  visible siblings under hidden ancestors, and a nested list with inline
  formatting plus a hidden sibling, plus a TestedRecruits listing regression
  for hidden-ancestor visible sibling spacing in raw and normalized text.
- Four new inline/hidden-sibling regressions failed before the fix (source
  newlines split sentences; hidden-ancestor visible siblings concatenated;
  nested list/inline formatting lost boundaries; TestedRecruits collapsed
  visible sibling words) and passed after it. Exact-head focused and affected
  group on `c9618b7742685d3f9d6dc3059f89856927acb9ee`: `751 passed, 337
  subtests passed in 24.87s`. Lock-matched focused web Vitest with the
  unchanged lock `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  c9618b7742685d3f9d6dc3059f89856927acb9ee` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  c9618b7742685d3f9d6dc3059f89856927acb9ee` PASS; `git diff --check` clean.
  Free physical memory was 18.97 GiB with 71% committed before runs; no full
  suite, PostgreSQL/Redis/Docker/WSL, headless browser (no named isolated
  lease/fresh host admission was requested for this continuation), live probe,
  exploit, browser GUI, real data, or nested worker was used.

## Continuation preformatted whitespace boundary preservation (exact code head `cc2da4895`)

- `cc2da4895` — `fix(discovery): preserve visible preformatted whitespace
  boundaries (Refs #173)`: `structured_text` previously let the final
  line-normalization pass collapse `pre`/`textarea` and inline
  `white-space: pre` code text, losing visible indentation, repeated spaces,
  tabs, and blank lines at ordinary-inline/pre boundaries. Visible
  preformatted text is now captured after active-content and hidden-content
  removal, ordinary lines are normalized, and the captured text is restored
  exactly; hidden descendants and visibility-hidden content remain suppressed,
  and the HTML leading newline after `pre`/`textarea` start tags is stripped.
  Added inert synthetic regressions for an inline/pre boundary with
  indentation and blank lines, inline `white-space: pre` `<code>` boundaries,
  and hidden-attribute/visibility-hidden content inside preformatted text.
- Three new preformatted-whitespace regressions failed before the fix
  (indentation/blank lines collapsed; inline preformatted code spaces
  collapsed; preformatted hidden-content fixture lost preformatted spacing)
  and passed after it. Exact-head focused and affected group on
  `cc2da4895daf22b4c286ef1f7946359ce94b09ca`: `754 passed, 337 subtests passed
  in 27.53s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  cc2da4895daf22b4c286ef1f7946359ce94b09ca` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  cc2da4895daf22b4c286ef1f7946359ce94b09ca` PASS; `git diff --check` clean.
  Free physical memory was 17.83 GiB with 71% committed; no full suite,
  PostgreSQL/Redis/Docker/WSL, browser readback (no named isolated lease/fresh
  host admission requested), live probe, exploit, browser GUI, real data, or
  nested worker was used.

## Continuation collision-free preformatted placeholder markers (exact code head `c0d08f688`)

- `c0d08f688` — `fix(discovery): make preformatted placeholders collision-free
  (Refs #173)`: `structured_text` generated preformatted placeholder tokens
  from a fixed private-use prefix checked only against the raw input, so
  ordinary posting text split across inline tags or comments could concatenate
  into a token after parsing and be replaced with captured preformatted
  content. A private-use marker absent from both the raw input and the parsed
  visible text is now chosen before generating tokens (with a checked-prefix
  fallback), so ordinary placeholder-like text round-trips unchanged while
  hidden content remains suppressed. Added inert synthetic regressions for
  placeholder-like text across tags/comments with preformatted blocks and
  hidden content, and multiple pre blocks with placeholder-like markers.
- Two new placeholder-collision regressions failed before the fix (ordinary
  text was replaced by captured preformatted content) and passed after it.
  Exact-head focused and affected group on
  `c0d08f688095b25af006d1d1cf350e5e15e506f1`: `756 passed, 337 subtests passed
  in 24.21s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  c0d08f688095b25af006d1d1cf350e5e15e506f1` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  c0d08f688095b25af006d1d1cf350e5e15e506f1` PASS; `git diff --check` clean.
  Free physical memory was 16.65 GiB with 72% committed; no full suite,
  PostgreSQL/Redis/Docker/WSL, browser readback (no named isolated lease/fresh
  host admission requested), live probe, exploit, browser GUI, real data, or
  nested worker was used.

## Continuation clipped and overflow-hidden word suppression (exact code head `e8fe6ebc9`)

- `e8fe6ebc9` — `fix(discovery): omit clipped and overflow-hidden posting
  words (Refs #173)`: `structured_text` preserved visually clipped words from
  inline `clip: rect(...)` zero-area rectangles, `clip-path` inset/circle/
  ellipse zero-area shapes, and zero-dimension `overflow: hidden` containers,
  including inside preformatted content. Those inline declarations now count
  as hard-hidden (decomposing their subtrees while preserving surrounding
  visible normal/preformatted text and nested visibility overrides). Added
  inert synthetic structured-text regressions for clipped words inside
  preformatted content with nested visibility/whitespace preservation and for
  overflow/inset/circle clipping, plus a TestedRecruits listing regression
  omitting clipped words while preserving visible text.
- Two new clipped-word structured-text regressions failed before the fix
  (clipped/overflow-hidden words were exposed) and passed after it; the
  inset edge case was corrected during validation. Exact-head focused and
  affected group on `e8fe6ebc9e49eb4ebbdcb997b3a11882e471fda9`: `759 passed,
  337 subtests passed in 18.37s`. Lock-matched focused web Vitest with the
  unchanged lock `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  e8fe6ebc9e49eb4ebbdcb997b3a11882e471fda9` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  e8fe6ebc9e49eb4ebbdcb997b3a11882e471fda9` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean. Free physical memory was 15.63 GiB with 71% committed; no full suite,
  PostgreSQL/Redis/Docker/WSL, browser readback (no named isolated lease/fresh
  host admission requested), live probe, exploit, browser GUI, real data, or
  nested worker was used.

## Continuation escaped and nested white-space declarations (exact code head `d10498c74`)

- `d10498c74` — `fix(discovery): honor escaped and nested white-space
  declarations (Refs #173)`: `structured_text` previously missed CSS-escaped
  style declarations (`display: n\6f ne`, `visibility: h\69 dden`,
  `dis\70 lay`, `!\69mportant`, escaped `clip-path`, `white-space: p\72 e`),
  and forced preformatted preservation on every `pre` element while ignoring
  valid `white-space` overrides (`normal`/`nowrap`/`pre-line`/`initial`/
  `inherit`) and nested pre/normal boundaries. CSS escapes in declaration
  names and values are decoded, inherited `white-space` modes are resolved
  with `pre`/`textarea` UA defaults and inline overrides, `normal`/`pre-line`
  boundaries collapse appropriately while `pre`/`pre-wrap`/`break-spaces`
  content stays preserved, and inert synthetic structured-text regressions
  cover nested overrides and escaped declarations.
- Two new nested white-space/CSS-escape regressions failed before the fix
  (pre-normal/pre-line overrides and nested normal spans preserved too much,
  and escaped hidden/clipped/white-space declarations leaked or lost visible
  whitespace) and passed after it. Exact-head focused and affected group on
  `d10498c74041a5e9fa14f5fda7aed6fa12f2d6fc`: `761 passed, 337 subtests passed
  in 21.51s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  d10498c74041a5e9fa14f5fda7aed6fa12f2d6fc` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  d10498c74041a5e9fa14f5fda7aed6fa12f2d6fc` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean. Free physical memory was 17.81 GiB with 70% committed; no full suite,
  PostgreSQL/Redis/Docker/WSL, browser readback (no named isolated lease/fresh
  host admission requested), live probe, exploit, browser GUI, real data, or
  nested worker was used.

## Continuation first-wins duplicate attributes and white-space shorthand (exact code head `79739dda5`)

- `79739dda5` — `fix(discovery): match first-wins attributes and white-space
  shorthand (Refs #173)`: BeautifulSoup's default duplicate-attribute
  replacement kept the last HTML `style`/`aria-hidden` attribute, disagreeing
  with browser first-wins parsing for `white-space`, visibility, clipping and
  display around preformatted segments. `structured_text` and TestedRecruits
  listing parsing now use the duplicate-attribute `ignore` (first-wins)
  option, and inline CSS handling recognizes valid `white-space` shorthand
  tokens (`preserve`/`preserve-breaks`/`preserve-spaces`/`break-spaces`/
  `collapse` plus `wrap`/`nowrap`), `-webkit-clip-path`, and
  `clip: rect(... auto ...)` zero spans. Added inert synthetic
  structured-text and TestedRecruits regressions.
- Three new duplicate-attribute/shorthand regressions failed before the fix
  (last-wins duplicate attributes leaked hidden/clipped content or dropped
  visible text; shorthand declarations and prefixed/auto clipping were not
  recognized) and passed after it. Exact-head focused and affected group on
  `79739dda54881f96129d527376c8422abfc4b10a`: `764 passed, 337 subtests passed
  in 21.63s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  79739dda54881f96129d527376c8422abfc4b10a` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  79739dda54881f96129d527376c8422abfc4b10a` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean. Free physical memory was 16.76 GiB with 70% committed; no full suite,
  PostgreSQL/Redis/Docker/WSL, browser readback (no named isolated lease/fresh
  host admission requested), live probe, exploit, browser GUI, real data, or
  nested worker was used.

## Continuation shorthand/longhand cascade precedence (exact code head `555efb841`)

- `555efb841` — `fix(discovery): resolve shorthand and longhand CSS cascade
  precedence (Refs #173)`: declarations are now resolved in source order with
  importance handling instead of per-property last-wins without cross-property
  ordering. `white-space` shorthand expansion resets `white-space-collapse`,
  modern collapse longhands (`preserve`, `preserve-breaks`, `preserve-spaces`,
  `break-spaces`) work, `overflow` shorthand resets `overflow-x`/`overflow-y`,
  `all` resets relevant styles (so `all: initial` clears earlier hidden
  styles), and zero-dimension overflow clipping is axis-aware rather than
  hiding content clipped on an unrelated axis. Added inert synthetic
  structured-text and TestedRecruits cascade regressions.
- Two new cascade regressions failed before the fix (longhand/shorthand
  ordering, `all: initial`, and axis-scoped overflow were wrong) and passed
  after it. Exact-head focused and affected group on
  `555efb841dc8278fe50db539ed0aba9e18f2c1fe`: `766 passed, 337 subtests passed
  in 22.31s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  555efb841dc8278fe50db539ed0aba9e18f2c1fe` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  555efb841dc8278fe50db539ed0aba9e18f2c1fe` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean. Free physical memory was 18.83 GiB with 68% committed; no full suite,
  PostgreSQL/Redis/Docker/WSL, browser readback (no named isolated lease/fresh
  host admission requested), live probe, exploit, browser GUI, real data, or
  nested worker was used.

## Continuation inherited overflow and clip-path alias resolution (exact code head `6ee9a565e`)

- `6ee9a565e` — `fix(discovery): resolve inherited overflow and clip-path
  aliases (Refs #173)`: resolved inline styles against parent computed values
  for `all:inherit`, `overflow:inherit`/`overflow-x:inherit`, and
  `width`/`height`/`max-*` inherited keywords while keeping axis-aware
  zero-dimension overflow clipping, and treated `-webkit-clip-path` as an
  ordered alias of `clip-path` so last-winning importance/order matches browser
  cascade precedence. Added inert synthetic structured-text and TestedRecruits
  regressions.
- Two new inherited-overflow regressions failed before the fix (inherited
  overflow/width did not clip visible text, and prefixed clip-path order was
  wrong) and passed after it. Exact-head focused and affected group on
  `6ee9a565e8cf34310f4040dc0ca32eed94c5dd79`: `768 passed, 337 subtests passed
  in 18.31s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  6ee9a565e8cf34310f4040dc0ca32eed94c5dd79` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  6ee9a565e8cf34310f4040dc0ca32eed94c5dd79` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean. Free physical memory was 19.09 GiB with 67% committed; no full suite,
  PostgreSQL/Redis/Docker/WSL, browser readback (no named isolated lease/fresh
  host admission requested), live probe, exploit, browser GUI, real data, or
  nested worker was used.

## Continuation calculated/percentage zero-size clipping and mounted browser fixture (exact code head `5b8a8e60c`)

- `5b8a8e60c` — `fix(discovery): resolve calculated and percentage zero-size
  clipping (Refs #173)`: `structured_text` now evaluates bounded CSS math
  (`calc`, `min`, `max`, `clamp`) for zero-size detection and resolves
  percentage width/height/max sizes against zero parent dimensions, so
  clipped words from calculated/inherited sizes stay omitted while visible
  nearby labels and whitespace are preserved. Extended the inert mounted
  synthetic browser fixture
  (`tests/browser/test_third_party_job_description_rendering_173.py`) with
  inherited overflow/size and ordered clip-path alias content plus hidden
  sentinels, proving visible labels/whitespace survive through storage API and
  mounted detail.
- Two new calculated-size regressions failed before the fix (calculated and
  percentage zero sizes leaked clipped words; mounted fixture expected prefix
  did not match) and passed after it. Exact-head focused and affected group on
  `5b8a8e60c7060639c7662d7fde54d0ed138dc869`: `770 passed, 337 subtests passed
  in 22.43s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Headless mounted browser readback on the exact code
  head: `1 passed in 9.07s` (isolated temp SQLite loopback, built assets,
  headless Chromium, zero external requests, fresh memory 17.84 GiB free and
  68% committed). Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  5b8a8e60c7060639c7662d7fde54d0ed138dc869` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  5b8a8e60c7060639c7662d7fde54d0ed138dc869` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean.

## Continuation nested calculated axis sizes, exponent zeros, and calc whitespace (exact code head `e725da9c0`)

- `e725da9c0` — `fix(discovery): validate calc spacing and exponent zero
  sizes (Refs #173)`: scientific-notation zero dimensions (`0e0px`) now count
  as zero sizes, while `calc()`/`min()`/`max()`/`clamp()` binary `+`/`-`
  operators now require CSS whitespace so syntactically invalid expressions
  do not hide visible labels. Extended the inert mounted synthetic browser
  fixture with nested calculated zero/nonzero inherited axis sizes, exponent
  zero clipping, and invalid-calc visible-label cases.
- Two new exponent/calc-syntax structured-text and TestedRecruits regressions
  failed before the fix (exponent zero leaked clipped words; no-space invalid
  calc hid visible labels) and passed after it. Exact-head focused and
  affected group on `e725da9c0ad63d68f9352ea5287eea0d2161d25e`: `772 passed,
  337 subtests passed in 20.02s`. Lock-matched focused web Vitest with the
  unchanged lock `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Headless mounted browser readback on the exact code
  head: `1 passed in 9.26s` (isolated temp SQLite loopback, built assets,
  headless Chromium, zero external requests, fresh memory 14.40 GiB free and
  71% committed). Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  e725da9c0ad63d68f9352ea5287eea0d2161d25e` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  e725da9c0ad63d68f9352ea5287eea0d2161d25e` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean.

## Continuation nested block auto width and calc unary syntax (exact code head `92c3b2115`)

- `92c3b2115` — `fix(discovery): resolve nested block auto width and calc
  unary syntax (Refs #173)`: zero containing-block width now propagates
  through auto-width block wrappers so nested percentage/max-width clipping is
  suppressed, and `calc()` unary signs must immediately precede numeric
  literals so invalid spaced or doubled signs no longer hide visible labels.
  Extended the inert mounted synthetic browser fixture with nested auto-width
  and calc unary cases.
- Two new nested-auto/unary structured-text and TestedRecruits regressions
  failed before the fix (auto-width block wrappers leaked nested percentage
  clipped words; invalid `- 0px`, `+ 0px`, and `--0px` hid visible labels) and
  passed after it. Exact-head focused and affected group on
  `92c3b2115ddfd8ac5482eff636261e1e598f3b8d`: `774 passed, 337 subtests passed
  in 19.94s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Headless mounted browser readback on the exact code
  head: `1 passed in 8.48s` (isolated temp SQLite loopback, built assets,
  headless Chromium, zero external requests, fresh memory 12.76 GiB free and
  73% committed). Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  92c3b2115ddfd8ac5482eff636261e1e598f3b8d` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  92c3b2115ddfd8ac5482eff636261e1e598f3b8d` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean.

## Continuation flex and grid zero-width child visibility (exact code head `c24ef77d3`)

- `c24ef77d3` — `fix(discovery): resolve flex and grid zero-width child
  visibility (Refs #173)`: `structured_text` now tracks bounded flex
  shorthand/longhands (`flex`, `flex-grow`, `flex-shrink`, `flex-basis`),
  `flex-direction`, and `grid-template-columns` track lists. It zeroes clipped
  zero-basis and zero-track children, keeps grown zero-width flex items and
  auto items under zero-width flex/grid containers visible (skipping block
  auto-width propagation for flex/grid parents and shrinking clipped auto flex
  items), preserves neighboring labels, and leaves invalid `calc()` syntax
  visible. Extended the inert mounted synthetic browser fixture with flex,
  grid, nested-zero-track, zero-container, and invalid flex syntax cases.
- Two new flex/grid structured-text and TestedRecruits regressions failed
  before the fix (clipped zero-basis/zero-track words leaked, grown zero-width
  and auto zero-container labels were dropped) and passed after it.
  Exact-head focused and affected group on
  `c24ef77d3f9f4bbd8ea0822be613ef25cb81c2c2`: `776 passed, 337 subtests passed
  in 24.41s`. Lock-matched focused web Vitest with the unchanged lock
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`:
  `7 files passed (7)`, `79 tests passed (79)` including the mounted inert
  posting-quote fixture. Headless mounted browser readback on the exact code
  head: `1 passed in 9.69s` (isolated temp SQLite loopback, built assets,
  headless Chromium, zero external requests, fresh memory 16.67 GiB free and
  70% committed). Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  c24ef77d3f9f4bbd8ea0822be613ef25cb81c2c2` exited 0 (`No broken requirements
  found.`); `commit_provenance --commit
  c24ef77d3f9f4bbd8ea0822be613ef25cb81c2c2` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean.

## Review repair: iterative sanitizer walks and bounded placeholder marker (exact code head `bb098f0b7`)

- Independent non-author review of exact head
  `6d68e09efe1d69bc36d403ba00051f269837daa3` returned a comment-only NO-GO for
  two blocking `structured_text` defects in the new sanitizer: recursive
  hidden-visibility, white-space, and source-whitespace walks raised an
  uncaught `RecursionError` at roughly 1,000 nested tags (about 12 KB, while
  protected base handled 2,000 nested divs), escaping `Lever.normalize` and
  `collect.py` per-item `SourceError` handling; and the placeholder fallback
  grew `placeholder_prefix` with repeated full-input scans when input
  contained all private-use characters `U+E000..U+F8FF` (9.9s at 106 KB,
  super-linear toward the 500,000-character cap). All other functional
  targeted checks passed.
- `bb098f0b7` — `fix(discovery): bound structured_text recursion and
  placeholder fallback (Refs #173)`: replaces the hidden-visibility,
  white-space resolution, and source-whitespace collapse recursive walks with
  iterative traversals preserving the same hidden/visibility/whitespace
  behavior and skip exclusion. When every single private-use character is
  present, `_placeholder_marker` selects a two-character private-use marker
  absent from both `value` and `source_text` in one linear pass (the
  practically unreachable `None` fails closed to `""`), and placeholder
  tokens use that marker instead of a growing prefix. Existing defensive
  behavior is preserved; no held path (`#2299`, `#2269`, `#2019`, `#2205`,
  parked `#2249`, `apps/web/src/main.tsx`, `services/applications/mock_adapter.py`)
  was touched.
- Three failing-first regressions were added on the owned test paths:
  `test_structured_text_handles_deeply_nested_markup_without_recursion_error`
  (2,000 nested divs containing a hidden/visible override),
  `test_lever_normalize_handles_deeply_nested_description_without_recursion_error`
  (1,200 nested divs through `Lever.normalize`), and
  `test_structured_text_bounds_placeholder_fallback_on_private_use_input`
  (106 KB crafted private-use input with a preformatted block). Before the
  fix, both nested tests raised `RecursionError` in `prune_hidden_visibility`
  and the crafted fallback input took 10.878s and failed the 2.0s bound.
  After the fix, the three regressions passed in 0.95s (0.22s, 0.13s, 0.04s).
- Exact-head focused checks on code head
  `bb098f0b7835809ab955caa076858d29582f1f2c`: reviewer nine-file focused set
  (`tests/unit/test_job_description_active_embeds_173.py`,
  `tests/unit/test_structured_posting_descriptions.py`,
  `tests/unit/test_testedrecruits_source.py`,
  `tests/unit/test_validation_error_privacy.py`,
  `tests/unit/test_structured_text_web_security_sustain_173.py`,
  `tests/integration/test_testedrecruits_source.py`,
  `tests/integration/test_structured_posting_description_preview.py`,
  `tests/integration/test_web_error_envelope_privacy_173.py`,
  `tests/integration/test_web_validation_recovery_173.py`) -> `139 passed, 9
  subtests passed in 10.76s`. A separate affected adapter/description run of
  17 files (the same structured/TestedRecruits/posting-preview files plus
  arbeitnow, company source contract, greenhouse adapter, lever source,
  initial sources, both source adapter contracts, source description
  collection policy, security boundary contract, usajobs, and yubhub tests)
  -> `626 passed, 187 subtests passed in 23.01s`. A 300-case synthetic
  old/new sanitizer comparison corpus produced 0 mismatches.
- Exact-head lock-matched web and mounted checks on code head `bb098f0b7`:
  locked `apps/web/package-lock.json` SHA256
  `9C0A91DA46B380487E7341C33AC98EB7F783167CD12700936F9ED9B37BEAFA6C`;
  targeted Vitest (7 affected files) -> `7 files passed (7)`, `79 tests
  passed (79)`; `npm --prefix apps/web run build` (`tsc --noEmit` + `vite
  build`) exit 0; mounted headless Chromium
  `tests/browser/test_third_party_job_description_rendering_173.py` ->
  `1 passed in 11.13s` (isolated temp SQLite/loopback, built assets, zero
  external requests; 10.48 GiB free physical / 81% committed before, 11.36
  GiB / 80.7% committed after).
- Protected `prepare-worker-python.ps1 -Worktree
  H:/DEV/Orca/workspaces/MJobs/dsh-0505-173-finish -ExpectedHead
  bb098f0b7835809ab955caa076858d29582f1f2c` exited 0 (`No broken requirements
  found.`); `git merge-tree --write-tree bb098f0b7
  fd49c00a234553d2323cedbd53c5517cadf2f7a0` exit 0 (clean tree
  `847b01cec22d2560fea140308c6e9ebb5dfaac59`); `commit_provenance --commit
  bb098f0b7835809ab955caa076858d29582f1f2c` PASS; policy validators `progress
  validate` PASS and `progress_dashboard --check` CURRENT; `git diff --check`
  clean. Issue #173 remains OPEN/PARTIAL with `Refs #173`; no closing keyword
  is used.

## Remaining blocked / owner-controlled evidence (NOT_RUN)

- Deployed-host authentication and authorization: complete Cloudflare Access
  application/policy list including external-evaluation decisions, Access JWT
  enforcement, tunnel ingress, remote sign-in allow/deny, and identity/workspace
  isolation.
- Edge HTTPS enforcement and TLS certificate validity; HTTP-to-HTTPS redirect;
  deployed security/HSTS headers and exact deployed revision readback after an
  authorized deployment.
- Deployed session-cookie attributes (`Secure`, `HttpOnly`, `SameSite`, `Path`,
  lifetime) and JavaScript invisibility of the Cloudflare Access cookie, plus
  deployed-host browser confirmation.
- Hosted `CI / required`, PR CI secret scan, and independent non-author review
  on the final published head (the docs-only commit following code head
  `bb098f0b7835809ab955caa076858d29582f1f2c`) must be confirmed on that exact
  head; the branch is updated with an ordinary non-force push only. The
  independent non-author review of the prior published head
  `6d68e09efe1d69bc36d403ba00051f269837daa3` returned NO-GO for the two
  sanitizer defects repaired here; because code changed after that head, a
  separate non-author exact GO is required on the new final head. Full
  suites, PostgreSQL/Redis/Docker/Compose fixtures, and any separately
  requested pinned-Docker gitleaks diagnostic scan are NOT_RUN.
- Canonical `CAPABILITY_MATRIX.json`, index/dashboard, issue #173 state,
  Project status, ready/queue/merge actions, and external submission remain
  unchanged. `MJ-REQ-172` stays `PARTIAL` until the owner supplies live-edge
  evidence and separately authorizes any acceptance change.
