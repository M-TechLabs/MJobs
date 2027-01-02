# Item 67 — Diagnostics sticky-header overlap correction (combined preview)

Before and after captures for the named Diagnostics sticky-header overlap on
the combined secondary-route preview
`46dc99ef4ddf667e206e8ec0a24875c20338b390`. All data is generated synthetic
fixture data (`Morgan Example`, `morgan@example.test`, `Northstar Careers Feed`,
`Harborlight Example`, synthetic redacted safe codes and identifiers). No real
diagnostic folder, profile, operation payload, export, capture, credential or
account data is opened or shown.

## Baseline and reproduction

- **Combined preview baseline:** `46dc99ef4ddf667e206e8ec0a24875c20338b390`
  ("Merge reviewed desktop sidebar safety into secondary route preview"),
  which includes Diagnostics commit `cd485370995e7e4b72cba7559858cd3e48d16968`.
- **Correction branch:** `MulattoTech/ui-67-diagnostics-sticky-header` in the
  existing Diagnostics worktree, based directly on the combined preview above.
- **Fixture:** isolated temporary SQLite database in `PERSONAL` mode seeded with
  the synthetic fixture profile, served by an ephemeral FastAPI app on loopback;
  Diagnostics GET endpoints fulfilled with synthetic health metadata. Every
  non-loopback request was aborted. No persistent server, external request,
  real diagnostics data or old evidence folder was used.
- **Browser:** headless Chromium 161, device scale factor 1, light and dark
  themes, `320x800`, `390x844` and `1440x900`.

Before the correction, the combined mobile shell stacks the persistent
`Manual review only / External submission OFF` safety badge on its own row, so
the actual sticky `.app-topbar` is `282px` high at `320px` and `390px` (the
standalone shell was `223px`). `error-management.css` reserved a fixed
`223px + 16px = 239px` scroll margin, so the Diagnostics anchor placed the page
heading at viewport `y=246.5..276.5`, fully covered by the `282px` sticky header
(`headingVisibleBelowTopbar=false`, heading hit-test covered, baseline
`scrollY=210`).

Baseline targeted failure:

```text
python -m pytest -q tests/browser/test_diagnostics_layout_67.py --tb=line
# 3 failed, 2 subtests passed
# light 390, dark 390, light 320: AssertionError headingVisible 247
```

## Exact correction

Only Diagnostics-owned files and its targeted tests/evidence changed:

- `apps/web/src/error-management.tsx`: the `#diagnostics` root callback ref
  reads the actual `.app-topbar` position and rendered height (when sticky or
  fixed), writes `--diagnostics-topbar-offset` on the Diagnostics root, observes
  topbar resize and window resize, and removes the property when the topbar is
  static/fixed-less (desktop). Cleanup disconnects the observer and listener.
- `apps/web/src/error-management.css`: the mobile rule now uses
  `scroll-margin-top: calc(var(--diagnostics-topbar-offset, 223px) + var(--space-4))`.
  The `223px` fallback preserves the prior standalone-shell spacing exactly;
  the component supplies the measured `282px` under the combined shell.
- `apps/web/src/error-management.test.tsx`: added a unit test proving
  measurement updates from `282px` to `310px` on resize and clears when the
  topbar is static.
- `tests/browser/test_diagnostics_layout_67.py`: extends the existing
  standalone/combined browser checks to assert the measured topbar offset,
  initial heading and `Open Sources` / `Refresh diagnostics` controls are below
  the sticky header and hit-test themselves, 320px keyboard focus remains on
  `Refresh diagnostics`, and desktop keeps `scroll-margin-top: 0px` with no
  offset property.

No `main.tsx`, shared shell, topbar, navigation/catalog, API, policy, status or
redaction semantics changes were made. No publication, push or PR was created.

## Measured before -> after

| Viewport / theme | Topbar | Scroll margin | Heading viewport top | Heading below topbar | Heading hit-test |
|---|---|---|---|---|---|
| 320 light/dark | sticky `282px` | `239px` -> `298px` | `246.5px` -> `305.5px` | false -> true | covered -> self |
| 390 light/dark | sticky `282px` | `239px` -> `298px` | `246.5px` -> `305.5px` | false -> true | covered -> self |
| 1440 light/dark | static `129.5px` | `0px` -> `0px` | `8px` -> `8px` | true -> true | self -> self |

- Combined-shell `--diagnostics-topbar-offset` is `282px`, matching the
  measured sticky header; `scrollY` after anchor navigation changes from `210`
  to `151`, leaving the heading at `305.5px` with a `16px` gap below the header.
- At `320px` and `390px`, `Open Sources` and `Refresh diagnostics` are visible
  below the header and hit-test themselves in both themes. Keyboard focus on
  the first on-demand disclosure (`Show 2 clear workflows`) opens it with Enter,
  keeps focus on `SUMMARY` with `:focus-visible` true and a `3px solid` outline;
  the focused summary sits at `y=490.6` (`320px`) / `y=534.8` (`390px`) below
  the `282px` topbar and hit-tests itself.
- Desktop captures are byte-identical before and after (light
  `500ECAB34A864BE3753D8206FEE2F4A612CC81454BB699B9D40995FEED68604D`,
  dark `820EA17CB5D07F860EEA405B8A9FAC8CB187521DA88462F24FDEA43816792778`);
  heading, controls, summary, disclosures and layout are unchanged.
- Reduced motion remains respected: `prefers-reduced-motion: reduce` matches,
  disclosure transition property is `none` (effective duration `0s`/`1e-05s`),
  root scroll behavior remains `auto`.
- Horizontal overflow is `false` at `320px`, `390px` and `1440px`; Diagnostics-owned
  overflowing elements = `0`. No external requests and no page errors occurred
  in any capture.

## Files

| Folder | Files | Notes |
|---|---|---|
| `before/` | `light-320-top`, `light-320-full`, `dark-320-top`, `dark-320-full`, `light-390-top`, `light-390-full`, `dark-390-top`, `dark-390-full`, `light-1440-top`, `dark-1440-top`, `before-metrics.json` | Combined preview baseline showing the heading covered by the `282px` sticky header at 320/390. |
| `after/` | Same viewport/theme captures plus `light-320-focus-open`, `dark-320-focus-open`, `light-390-focus-open`, `dark-390-focus-open`, `light-1440-focus-open`, `dark-1440-focus-open`, `after-metrics.json` | Corrected combined preview; focus-open captures show the keyboard-opened disclosure and visible focus ring below the sticky header. |

## Checks executed

```text
npm --prefix apps/web ci --prefer-offline --no-fund --no-audit
npm --prefix apps/web exec -- vitest run src/error-management.test.tsx
# 12 tests passed
npx eslint src/error-management.tsx src/error-management.test.tsx (from apps/web)
# passed
npm --prefix apps/web run build
# passed (large chunk warning only)
python -m pytest -q tests/browser/test_diagnostics_layout_67.py --tb=short
# 1 passed, 4 subtests passed on combined preview
python -m tools.verification.commit_provenance --commit HEAD
git diff --check
```

Standalone preservation was checked in an isolated temporary `git archive` copy
of branch `MulattoTech/ui-67-diagnostics-presentation` (`cd4853709`) overlaid
with the four changed Diagnostics/test files: `npm ci`, `npm run build` and the
same targeted `tests/browser/test_diagnostics_layout_67.py` passed
(`1 passed, 4 subtests passed`), confirming standalone anchor visibility,
desktop layout and the 320/390 checks remain valid with the measured sticky
topbar offset and the `223px` standalone fallback.

No broad suites, full repository tests, hosted checks, deployment, real data or
publication were run.
