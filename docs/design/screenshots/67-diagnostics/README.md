# UI/UX item 67 — Diagnostics presentation refresh captures

Before and after captures for the Diagnostics screen presentation refresh.
All data is sanitized fictional fixture data (`Morgan Example`,
`morgan@example.test`, `Northstar Careers Feed`, `Harborlight Example`,
`SOURCE_RATE_LIMITED`, `BROWSER_TIMEOUT`, `AI_PROVIDER_UNAVAILABLE`, safe ATS
review copy, synthetic operation, source and request identifiers). No real
diagnostic folder, profile, operation
payload, export, capture, credential, account or personal data is opened or
shown.

## Sources

- **Before (`before/`):** baseline `main` at
  `02cfbbf46e6c8a5c927a4c238925e55d6155051b`, rebuilt from an isolated
  `git archive HEAD` copy of the checkout.
- **After (`after/`):** local held worktree changes in
  `apps/web/src/error-management.tsx`, `apps/web/src/error-management.css`,
  `apps/web/src/error-management.test.tsx` and
  `tests/browser/test_diagnostics_layout_67.py`, built to `apps/web/dist`.
- **Fixture:** an isolated temporary SQLite database in `PERSONAL` mode seeded
  with the synthetic fixture profile and served by an ephemeral FastAPI app on
  loopback. Diagnostics endpoints were fulfilled with synthetic GET payloads:
  one failed configured source, one failed browser dry-run operation, one
  retryable dead-lettered AI evaluation, one safe ATS detection activity row,
  and one failed company discovery request. Every non-loopback request was
  aborted. No persistent server, real diagnostics data or external submission
  was used.
- **Browser:** headless Chromium 161, device scale factor 1, light and dark
  themes. Desktop `1440x900`; mobile `390x844`.
- **Displayed state:** Diagnostics after dismissing `Set up later`, with the
  page scrolled to the Diagnostics destination (the real navigation anchor).

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-1440-top`, `light-1440-full`, `dark-1440-top`, `dark-1440-full`, `light-390-top`, `light-390-full`, `dark-390-top`, `dark-390-full` | Populated synthetic state at both viewports and themes. Full-page captures include the fixed mobile bottom navigation at its viewport seam, a capture artifact rather than an in-page second bar. |
| `after/` | `light-1440-disclosures-open`, `light-1440-inspect-open`, `light-390-disclosures-open`, `light-390-inspect-open` | Keyboard-opened `Show 2 clear workflows` / `Record limits and retention` disclosures and row `Inspect source` detail with visible focus ring. |
| `before/` | `before-metrics.json` | Pre-change layout, anchor, disclosure, button and request measurements. |
| `after/` | `after-metrics.json` | Post-change layout, anchor, contrast, keyboard focus, reduced-motion, disclosure, button and request measurements. |

## Measured changes

- Summary order now leads with `Active failures` and `Retry available`, then
  `Monitored workflows clear` and `Profile scope`. The active-failure stat uses
  the existing danger surface/text tokens with a `24px` tabular value when
  non-zero; measured text contrast is `6.33:1` light and `7.04:1` dark.
- Diagnostics section height: desktop `2382px` -> `2174px` (`-8.7%`), mobile
  `3511px` -> `3178px` (`-9.5%`). Document height: desktop `2783px` -> `2543px`,
  mobile `4126px` -> `3760px`.
- Mobile `390px` Diagnostics anchor: baseline heading top was hidden under the
  `223px` sticky topbar (heading viewport top `0`, `visibleBelowTopbar=false`).
  After `scroll-margin-top: calc(223px + var(--space-4))`, the heading sits at
  viewport top `247px`, below the `223px` topbar. The same check passes at
  `320px`, `600px` and `780px`.
- The persistent retention paragraph moved into the closed native disclosure
  `Record limits and retention` (exact retained copy); it is no longer visible
  at rest. Secondary row details (`Inspect failure` / `Inspect source`) stay
  collapsed and reveal redacted safe metadata in an inset token surface.
- When failures exist, clear workflows move behind the closed native disclosure
  `Show 2 clear workflows`; when no failures exist, `Workflow health` remains
  directly visible with its seven-row ruled table.
- Each failing workflow is one ruled surface group with its own heading,
  description and failure count chip. The embedded
  `Company discovery requests` component is visually de-carded inside the
  category surface without changing its own component or behavior.
- Redacted safe codes render in a `--color-surface-raised` data chip; measured
  contrast is `13.03:1` light and `10.67:1` dark. Unsafe error values still use
  the existing generic fallback copy.
- `Retry` is the primary remediation button for server-retryable dead letters;
  `Open Job` / `Open Application` stay secondary and `Dismiss` stays quiet.
  Button labels, accessible names, disabled behavior, retry/dismiss guards,
  status labels, counts, redaction and callbacks are unchanged.
- Mobile touch targets: every visible Diagnostics button and every disclosure
  summary measures at least `44px` at `390px`; desktop row buttons remain the
  design-system `32px` small height. Mobile failure/summary rows use explicit
  `data-label` field labels instead of relying on the visually hidden table
  header row.
- Keyboard/focus: `Show 2 clear workflows`, `Record limits and retention` and
  row `Inspect source` each open and close with Enter while focus remains on
  the native `SUMMARY`, with `:focus-visible` true and a `3px solid` focus
  outline. Native disclosure markers remain present.
- Reduced motion: with `prefers-reduced-motion: reduce`, the disclosure summary
  transition property is `none` (effective duration `0s`/`1e-05s`) and root
  scroll behavior remains `auto`.
- Horizontal overflow: `false` at `1440px` and `390px` in light and dark themes.
  At `320px`, Diagnostics-owned content has no overflow (`rootRight <= 320`);
  the pre-existing shared-shell `.persistent-safety` badge still extends the
  document to `338px`, which is outside Diagnostics ownership and unchanged.
- No external requests and no page errors occurred in any before/after capture.

## Checks executed

- `npm --prefix apps/web ci --no-audit --no-fund` (pinned web dependencies)
- `npm --prefix apps/web exec -- vitest run src/error-management.test.tsx`
  (`11` tests passed, including new hierarchy/disclosure/redaction assertions)
- `npm --prefix apps/web run typecheck` (passed)
- `npm --prefix apps/web run build` (passed)
- `npx eslint src/error-management.tsx src/error-management.test.tsx` from
  `apps/web` (passed)
- `python -m pytest -q tests/browser/test_diagnostics_layout_67.py --tb=short`
  (`1` test and `4` subtests passed; light/dark 1440/390, 320 anchor, reduced
  motion, disclosures/focus, contrast, touch sizes, healthy state in the same
  loopback fixture)
- `python -m tools.verification.commit_provenance --commit HEAD` and
  `git diff --check` (run on the local held commit; exact SHA in the handoff)

## Ownership boundary and overlap check

- Edited only the mounted Diagnostics presentation component
  `apps/web/src/error-management.tsx`, its new local CSS
  `apps/web/src/error-management.css`, its targeted test
  `apps/web/src/error-management.test.tsx`, the targeted headless test
  `tests/browser/test_diagnostics_layout_67.py`, and this evidence folder.
- No `main.tsx`, shared shell, navigation/catalog, API, policy, credential,
  logging, export or status/redaction semantics changes. No PR, push, deploy,
  real data or broad test suite.
- **#2273 check:** PR #2273 is an open, `agent:hold` backend change
  (`cli/*`, `services/*`, `tests/unit/*`) for credential HTTP logging and
  backup diagnostics; its file list has no `apps/web` paths and does not hold
  or overlap this dedicated Diagnostics presentation module. No open PR touches
  `apps/web/src/error-management.*`. Sibling `ui-67-*` worktrees, old held UI
  branches and their dirty files were inspected and left untouched; this scope
  is not retired.

## Still visible / not verified

- `320px` shared-shell `.persistent-safety` horizontal edge (pre-existing,
  outside Diagnostics ownership).
- No real diagnostic folders, real profiles, exports, captures, credentials,
  live backends or background service processes were used or verified; all
  evidence is generated synthetic fixture data.
- Full suites, hosted CI, review and publication remain NOT_RUN and are outside
  this local held task.
