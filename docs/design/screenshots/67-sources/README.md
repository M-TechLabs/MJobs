# UI/UX item 67 — Sources disclosure refresh captures

Before and after captures for the Sources presentation refresh. All data is
sanitized fictional fixture data (`Alex Fixture`, `alex@example.test`,
`Harborlight Example`, `Northwind Example`, `Juniper Example`, synthetic
`.example` domains, and synthetic source candidates). No real employer,
profile, resume, application, account, token, or personal data appears in any
image or metrics file.

## Sources

- **Before (`before/`):** baseline working tree from current `main`
  (`02cfbbf46e6c8a5c927a4c238925e55d6155051b`), built to `apps/web/dist`.
- **After (`after/`):** refreshed Sources-owned components in this worktree
  (`company-sources.tsx`, `company-sources.css`, `source-health-dashboard.tsx`,
  `source-candidate-review-panel.tsx`, and `sources-disclosure.css`), built to
  `apps/web/dist`.
- **Fixture:** an isolated temporary SQLite database in `PERSONAL` mode seeded
  with the synthetic fixture profile, one global public source, three synthetic
  company sources (pinned/active, review-required, disabled), and three
  synthetic review candidates. An ephemeral FastAPI app on loopback served the
  built web app; every non-loopback request was aborted. No persistent server,
  public/source-provider call, or external submission was used.
- **Browser:** headless Chromium, device scale factor 1, light theme. Desktop
  `1440x900`; mobile `390x844`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `desktop-top`, `desktop-full`, `mobile-top`, `mobile-full` | Sources at rest with `Add source` first and source status/safety indications visible. |
| `before/`, `after/` | `desktop-add-source-focus`, `mobile-add-source-focus` | Primary `Add source` action focuses the provider select with its existing focus ring; navigation behavior unchanged. |
| `before/`, `after/` | `desktop-company-card`, `mobile-company-card` | First enrolled company source at rest. Before shows the full 14-field facts grid; after shows a five-field operational summary with the full fields on demand. |
| `after/` | `desktop-company-details-open`, `mobile-company-details-open` | Secondary `Source details and fields` disclosure opened on demand. |
| `before/`, `after/` | `desktop-company-evidence-open` | Raw `View Evidence` opened on demand. `before/desktop-company-details-open` is the baseline legacy evidence-open capture from the old layout. |
| `before/`, `after/` | `desktop-candidate-filters` | Candidate filters: before always expanded; after collapsed by default (image shows the opened state). |
| `after/` | `companies-1440`, `companies-390`, `companies-1440-keyboard-details` | Companies navigation (`More` sheet on mobile, sidebar on desktop) lands on the mounted `CompanySources` surface; `companies-1440-keyboard-details` shows the keyboard-opened `Source details and fields` disclosure with its visible focus ring. |

Fixture-backed UI checks are recorded in `ui-checks.json`.

## Companies surface scope

The Companies tab resolves to the Sources surface and scrolls to the
`#companies` mount of `CompanySources`; that component and
`company-sources.css` are the only Companies surface files changed here.
Companies now presents:

- Visible `Companies / Sources` heading with `N need review`/`N need attention`
  and `N enrolled` status chips, the scope note, the full safety callout
  (`External application submission remains OFF.`), and the existing
  per-source status/pinned chips.
- Browse-first enrolled company sources with `Unpin`/`Pin`, `Disable`/`Enable`,
  and `Watch`/`Unwatch` actions first, followed by a compact operational
  summary (`Jobs Found`, `Relevant Jobs`, `Applications`, `Last Checked`,
  `Next Check`) and the `Source details and fields` disclosure for the full
  14-field record.
- On-demand `Monitoring and automatic collection`, `Capabilities, link
  observations, and quality`, `Company intelligence workspace`, `Company
  context and generated proposals`, `Recent discovery and company notes`,
  `View Evidence`, and `Company advisor report and date filters` disclosures.
- Existing footer actions (`Run Now`/`Rediscover`/`Verify`/`Edit`, including
  explicit unavailable states), verification copy and disabled/eligible
  behavior, monitoring controls, pagination, error/loading/empty states,
  callbacks, and profile/tenant checks unchanged.
- Raw `CompanySourceVerify` behavior is unchanged: `Verify — unavailable` is
  disabled in this fixture, the verification copy stays visible, and no
  verify/update request is sent on mount or while opening disclosures.

The `Add a company` discovery form, discovery requests, and source
relationship graph remain in `main.tsx` outside this component boundary and
were not changed.

## Measured changes

- Full document scroll height: desktop `9989px` -> `8091px` (`-19.0%`);
  mobile `15743px` -> `11831px` (`-24.9%`).
- Candidate review queue top: desktop `2380px` -> `1696px` (`-684px`);
  mobile `3382px` -> `2549px` (`-833px`).
- Companies / Sources section top: desktop `2740px` -> `2056px` (`-684px`);
  mobile `3914px` -> `3081px` (`-833px`).
- First enrolled company source top: desktop `3578px` -> `2368px` (`-1210px`);
  mobile `5223px` -> `3585px` (`-1638px`).
- First company source card height: desktop `1002px` -> `748px` (`-25.3%`);
  mobile `1804px` -> `1039px` (`-42.4%`).
- Health dashboard status summary (`Global sources` / `Company sources (this
  page)`) stays visible while the three detailed health tables and methodology
  move behind `Source health tables and measured evidence`; pagination stays
  visible and shared page navigation is unchanged.
- Candidate review filters move behind the native `Filter source candidates`
  disclosure with a live `Showing X of Y` count; filter behavior, review form,
  profile isolation, and retry/readback contracts are unchanged.
- Company advisor report date filters and table move behind the native
  `Company advisor report and date filters` disclosure below the enrolled
  source browse list. The component stays mounted so its existing fetch,
  readback, and callback behavior is unchanged.
- Per-card source status (`Active` / `Review required` / `Disabled`), pinned
  badge, header attention count, and the full safety callout copy remain
  visible at rest.
- Horizontal overflow at `1440px` and `390px`: `false` before and after. At
  `320px` the pre-existing shared shell `.persistent-safety` badge still extends
  to `338px` (outside Sources ownership and untouched).
- No external requests, no page errors, and no non-loopback requests occurred
  during captures.

## Keyboard, reduced-motion and Companies anchor checks

`ui-checks.json` records a synthetic mounted Chromium check at 1440x900,
390x844, and reduced motion:

- Companies at 1440: no horizontal overflow (`1440 == 1440`), region top `0`,
  status chips `Active`/`Pinned`/`Disabled`/`Review required`, header chips
  `1 need review`/`3 enrolled`, safety callout present, all source details and
  advisor disclosures closed at rest, `Verify — unavailable` disabled with
  unchanged copy, and zero verify/update POSTs or external requests.
- Companies at 390 (mobile `More` sheet -> `Companies`): no horizontal overflow
  (`390 == 390`), the `Companies / Sources` heading is below the 193px sticky
  topbar (`headingTop=356`, `regionTop=336`), all four status chips are
  visible, the safety callout is visible, source details stay closed at rest,
  and `Add source` remains visible at the top.
- Keyboard: `Source details and fields`, `Filter source candidates`,
  `Source health tables and measured evidence`, and
  `Company advisor report and date filters` each open with Enter and close with
  Enter on the focused native summary; every focused summary has a visible
  `3px solid` focus outline.
- Reduced motion: `prefers-reduced-motion: reduce` matches, the disclosure
  chevron transition is effectively zero (`0.00001s`), root scroll behavior is
  `auto`, and Companies navigation still lands on the Companies surface.

## Checkpoint commits

- `5c4bb084c613a2dbdde5baa79d391d8a4b7d1f27` — first checkpoint:
  `feat(web): refresh Sources disclosure presentation (item 67)` (Sources and
  Companies presentation, tests, captures, README, metrics and UI checks).
- `ed4f45bfb848197980328d417445470f8f26d81d` — separate CSS-only Companies
  anchor fix: `fix(web): keep Companies heading visible after mobile
  navigation` (`company-sources.css` only). At the first checkpoint the mobile
  anchor landed at viewport top under the `193px` sticky topbar
  (`headingTop=20`, `barBottom=193`); the CSS `scroll-margin-top` follow-up
  yields `headingTop=356` / `barBottom=193` at 390px and `headingTop=204` at
  780px.

## Screenshot and report paths

- `docs/design/screenshots/67-sources/before/` and
  `docs/design/screenshots/67-sources/after/` — Sources before/after captures
  (`desktop-top`, `desktop-full`, `mobile-top`, `mobile-full`,
  `desktop-add-source-focus`, `mobile-add-source-focus`,
  `desktop-company-card`, `mobile-company-card`, `desktop-candidate-filters`,
  `desktop-company-evidence-open`, plus after-only
  `desktop-company-details-open`, `mobile-company-details-open`,
  `companies-1440`, `companies-390`, `companies-1440-keyboard-details`).
- `docs/design/screenshots/67-sources/after-metrics.json` and
  `docs/design/screenshots/67-sources/before-metrics.json` — scroll-height,
  position, overflow, disclosure and safety-snapshot measurements.
- `docs/design/screenshots/67-sources/ui-checks.json` — post-fix Companies
  anchor, keyboard, reduced-motion, verification and request audit.
- `docs/design/screenshots/67-sources/README.md` — this report.

## Still visible issues

- At `320px`, the shared shell `.persistent-safety` badge still extends past
  the viewport (right `338px`); shared shell CSS is outside this ownership.
- The shell page title for `Companies` (`Explore company sources.`) and the
  `Add a company` form live in `main.tsx`; both remain unchanged.

## Checks

- Targeted Vitest (one file at a time): `company-sources` 16,
  `company-advisor-report` 5, `company-sources-pagination` 4,
  `company-source-monitoring` 10, `company-source-verify` 11,
  `company-context-history` 2, `company-generated-context` 19,
  `company-intelligence-workspace` 10, `source-candidate-review-panel` 7,
  `source-candidate-review` 12, `source-health-dashboard` 16,
  `sources-overview` 7, `sources-disclosure` 4 — all PASS.
- `npm --prefix apps/web run build` (TypeScript + Vite) PASS.
- Targeted ESLint on changed TypeScript files PASS.
- `git diff --check` PASS.
- Targeted isolated Chromium tests, one at a time, PASS:
  `tests.browser.test_company_source_view`,
  `tests.browser.test_company_advisor_report_connected_391`,
  `tests.browser.test_source_candidate_review_panel_connected`,
  `tests.browser.test_company_source_monitoring`,
  `tests.browser.test_source_enrollment`,
  `tests.browser.test_company_source_verify_82` (with its opt-in flag),
  `tests.browser.test_company_intelligence_workspace_connected_391`,
  `tests.browser.test_company_generated_context_connected_391`, and
  `tests.browser.test_company_source_view_pagination_232` (with its opt-in flag).

Existing browser tests were updated only to open the affected native
disclosures before reading the now-collapsed detail sections; their data,
profile-scope, safety, and readback assertions are unchanged. No files in
`main.tsx`, shared shell CSS (`style.css`), policies, locale, or other route
workspaces were changed.
