# Mobile shell safety layout (UI item 67)

## Scope

Current-main-based worktree at `02cfbbf46e6c8a5c927a4c238925e55d6155051b`.
Reviewed the active Settings route and the three route scope: Jobs,
Applications, and Documents.

Changed only the dedicated shared mobile shell stylesheet
`apps/web/src/shell.css` and its import in the existing separate shell
component `apps/web/src/theme.tsx`. `main.tsx`, route stylesheets, locale
catalog, consent state, and submission policy were not edited. The safety
wording remains `Manual review only` / `External submission OFF`.

## Before and after

Synthetic local API (temporary SQLite store seeded with `PROFILE`, one
synthetic company/job, and one synthetic base resume) served the pinned
`apps/web/dist` build. Pinned web packages were installed from
`apps/web/package-lock.json` with `npm ci` (React 19.3.0, Vite 8.4.4,
TypeScript 7.0.2, Vitest 5.0.3). Browser checks used a worktree-local `.venv`
with pinned `requirements.txt` (`playwright==1.63.0`, Chromium
153.0.8010.12). All browser contexts ran headless with local-only request
routing; no desktop GUI or real user settings were touched.

| Route | Viewport | Before | After |
|---|---|---|---|
| Jobs | 390x844 | `.persistent-safety` overlapped `.mobile-utilities` by 7.56x44px (safety right 337.56, trigger left 330) | No overlap; safety 16..188, trigger 330..374; no horizontal overflow |
| Applications | 390x844 | Same 7.56x44px overlap | No overlap; no horizontal overflow |
| Settings | 390x844 | Same 7.56x44px overlap | No overlap; no horizontal overflow |
| Documents | 390x844 | Same 7.56x44px overlap; page scroll width 401 from route row actions | No shell overlap; page scroll width still 401 from route row actions |
| Jobs / Applications / Settings | 320x720 | Shell overflow: document width 338px (safety right 337.56) | Document width 320px; no shell overflow |
| Documents | 320x720 | Document width 401px (shell right 337.56 plus route row actions) | Shell contained (safety right 188, trigger 260..304); document width still 401px from route row actions |
| Jobs (desktop) | 1440x900 | Safety 1220..1394, width 174, no overflow | Unchanged geometry; desktop Appearance select visible, mobile utilities hidden |

Known remaining out-of-scope finding: on Documents at 320px and 390px,
`.documents-row-actions` (width 384.98, right 400.98) still extends past the
viewport. Its layout rules live in the Documents route section of
`apps/web/src/style.css` (`.documents-row-main`, `.documents-row-copy`,
`.documents-row-actions`), which is outside the allowed shell-only boundary.
The shell itself is contained.

## Captures

All captures are sanitized synthetic fixtures.

- `before/light-390-jobs.png` / `after/light-390-jobs.png`
- `before/light-390-applications.png` / `after/light-390-applications.png`
- `before/light-320-documents.png` / `after/light-320-documents.png`
- `before/light-320-settings.png` / `after/light-320-settings.png`
- `before/dark-390-jobs.png` / `after/dark-390-jobs.png`
- `before/light-1440-jobs.png` / `after/light-1440-jobs.png`

## Checks

- Headless matrix: 2 themes (light, dark) x 3 viewports (1440, 390, 320) x
  4 routes (Jobs, Applications, Documents, Settings) = 24 rows; verified full
  safety wording, no shell overflowers, no safety/utilities/language overlap,
  viewport containment, reduced-motion (`matchMedia` true, scroll behavior
  auto), and no external requests or page errors.
- Keyboard: language select Tab to menu summary, 3px focus outline, Enter
  opens the utilities disclosure, Tab reaches the Appearance select, End/Home
  plus Enter changes and restores the theme, and the mobile More sheet still
  traps focus, closes on Escape, and returns focus to its trigger.
- Targeted Vitest (run one at a time): `src/navigation.shell.test.tsx` 3
  passed, `src/theme.test.tsx` 5 passed, `src/design-tokens.test.ts` 18
  passed.
- `npm --prefix apps/web run build` (typecheck + Vite build): PASS.
- `git diff --check`: PASS.

## Follow-up: open Appearance state and deferred setup focus

Review rejected checkpoint `5958ea078dd37681d3c081fc45e2882be4341a71`
because opening the Appearance menu covered `External submission OFF` at 390px
and the whole safety badge at 320px, and keyboard focus on the deferred setup
target could remain covered. This follow-up preserves the original checkpoint
and changes only `apps/web/src/shell.css` and the existing separate appearance
handler `apps/web/src/theme.tsx`, plus controlled tests
(`apps/web/src/theme.test.tsx` and
`tests/browser/test_mobile_shell_appearance_67.py`). `navigation.tsx`,
`main.tsx`, route styles, locale, consent, and submission policy were not
edited.

Open state now renders the Appearance menu in normal top-bar grid flow on its
own full-width row, with the safety badge following on the next row. The
closed and 1440 layouts keep the same geometry. The menu closes on Escape
(returning focus to the summary), on focus leaving the control (Tab), and on
outside pointer input; the summary keeps a 3px focus outline and `aria-controls`
mapping to the menu. Reduced-motion transition limits and `scroll-behavior:
auto` were verified in the browser.

| State | Viewport | Before | After |
|---|---|---|---|
| Appearance open, Jobs | 390x844 | Menu (94..374, top 177..309) overlapped safety (16..188, top 190..241) by 94.33x51px; both safety lines hidden | Menu 16..374, top 190..322; safety 16..188, top 330..381; both lines visible, no overlap |
| Appearance open, Jobs | 320x720 | Menu (24..304, top 207..339) overlapped safety 164.33x51px (entire badge covered) | Menu 16..304, top 220..352; safety 16..188, top 360..411; both lines visible, no overlap |
| Appearance open, Applications / Documents / Settings | 390 and 320 | Same safety overlap; Tab left the menu open over content | No safety or language overlap; grid tracks unchanged from closed; Escape closes and restores summary focus; Tab out closes before the next target |
| Deferred setup target (Resume first-run setup) | 390 and 320 | Could remain under the open overlay | Menu closes when Tab leaves it; focused target is visible via `elementFromPoint` and below the top bar; also verified with combined `b89a4553` assets (`e5a98c7b7` base) |

New captures (all synthetic fixtures):

- `open-before/light-390-jobs-open.png` / `open-after/light-390-jobs-open.png`
- `open-before/light-390-applications-open.png`
- `open-before/light-320-jobs-open.png` / `open-after/light-320-jobs-open.png`
- `open-before/light-320-documents-open.png` / `open-after/light-320-documents-open.png`
- `open-after/light-320-settings-open.png`
- `open-after/dark-390-jobs-open.png`
- `open-after/light-320-jobs-deferred-open.png`
- `combined-after/light-390-jobs-open.png`
- `combined-after/light-320-jobs-open.png`
- `combined-after/light-320-jobs-deferred-open.png`

Additional checks on the corrected code:

- `apps/web/src/theme.test.tsx` 7 passed (adds controlled open/Escape/focus-leave
  and outside-pointer coverage).
- `tests/browser/test_mobile_shell_appearance_67.py` passed on the corrected
  branch and on the temporary combined `b89a4553` / `e5a98c7b7` worktree.
- Headless open-state matrix: 2 themes x 2 mobile viewports x 4 routes plus
  desktop 1440 and deferred setup rows; no external requests or page errors.
- `npm --prefix apps/web run build` and `npm --prefix apps/web run lint`: PASS.
- `git diff --check`: PASS.

## Follow-up: inherited sticky-header focus gap on Documents

The latest integration review identified a distinct inherited gap on Documents
with first-run setup deferred at 320/390: wheel down 125px, open Appearance by
pointer, then press Tab twice. Focus moved to `Resume first-run setup` while
the closing top bar collapsed over it, leaving the focused target entirely
under the closed sticky header. Checkpoints `5958ea078`, `e7c1731cd`, `9828f00a8`
and `e7437ec1b` were preserved. Only `apps/web/src/theme.tsx` focus/scroll
handling, focused tests, and these captures/docs changed.

Fix: when focus leaves the open mobile appearance control, the disclosure is
closed synchronously and the newly focused target is measured against the
actual collapsed sticky top bar and fixed bottom navigation insets; if the
target is covered, the page scrolls by the exact deficit (instant
`behavior:auto`, preserving reduced-motion with no animation). Targets inside
the sticky top bar or bottom navigation are left alone, so Escape focus
restore, Shift+Tab into the header, outside clicks, and normal app navigation
keep working without extra scroll.

| Scenario (Documents, setup deferred) | Before | After |
|---|---|---|
| 390x844, scrollY 154 (after 125px wheel), open Appearance by pointer, Tab twice | `Resume first-run setup` rect top 146/bottom 190 under sticky top bar bottom 282; elementFromPoint hit the header, not the target | Scroll adjusts to scrollY 10; target top 290/bottom 334 below top bar bottom 282 (+8px gap); elementFromPoint hits the focused button |
| 320x720, scrollY 216, same sequence | Target top 84/bottom 128 under sticky top bar bottom 282; completely covered | Scroll adjusts to scrollY 10; target top 290/bottom 334 below top bar bottom 282; elementFromPoint hits the focused button |
| 320/390 deep scroll and top scroll | Target could remain covered by the closed sticky header | Target revealed above the header boundary after collapse in both cases; scroll returns to top when already at top |
| 1440x900 | Desktop top bar is static | `position: static`, scrollY 125, deferred target visible at top 28.5..68.5; desktop Appearance select remains visible and mobile utilities hidden |

Capture previews (synthetic fixtures):

- `sticky-before/light-390-after-tab2.png` / `sticky-after/light-390-after-tab2.png`
- `sticky-before/light-320-after-tab2.png` / `sticky-after/light-320-after-tab2.png`
- `sticky-after/light-1440-documents-deferred.png`
- `sticky-combined-after/light-390-after-tab2.png`
- `sticky-combined-after/light-320-after-tab2.png`

Checks on the corrected code:

- `apps/web/src/theme.test.tsx` 8 passed, including a direct assertion that the
  focused target scrolls clear of a simulated sticky 282px top bar.
- `tests/browser/test_mobile_shell_appearance_67.py` passed both methods on the
  isolated worktree and the focused sticky test passed on a temporary combined
  `e7437ec1b` worktree; the combined Documents layout sticky-bounds test also
  passed.
- Verified 320/390/1440, top and deep scroll, reduced-motion and normal motion,
  Tab/Shift+Tab, Escape focus restore, outside click, normal bottom/sidebar
  navigation, and Documents sticky top-bar position.

## Separate observation: desktop 1440 sidebar safety with Workspace tools open

Staging preview report `ui-stage-4c7c6077b199` observed that on desktop 1440
Career Stories with Workspace tools expanded, scrolling down can hide both
safety copies because the sidebar safety region moves below the viewport.

Classification: **baseline behavior, not a regression from the shell
checkpoints.** Headless measurement on baseline `02cfbbf46` and on the shell
branch before this desktop change produced identical geometry:

- At page top with Workspace tools open: sidebar safety text
  `Manual review only / External submission OFF` spans y 1076–1195 in a 900px
  viewport while the sidebar client height is 900 and scroll height is 1231;
  the top-bar safety copy is still visible at top.
- After scrolling the page to 1400: top-bar safety spans y -1340.5 to -1285.5
  and the sidebar safety spans y 1076–1195; neither is visible via
  `elementFromPoint`. The sidebar itself had to scroll 331px to show both
  lines (top 757–876).
- `git diff 02cfbbf46..HEAD` touched only `shell.css` (mobile media block) and
  `theme.tsx`; `navigation.tsx`, `main.tsx`, and `style.css` are unchanged, so
  this desktop sidebar overflow predates the shell work.

Minimal visibility fix (separate local checkpoint, `apps/web/src/shell.css`
only, no wording or policy changes): at desktop widths (`min-width: 781px`)
when Workspace tools is open, make the main navigation and the Workspace tools
region the shrinkable scroll areas and keep the sidebar safety note
non-shrinking:

```css
@media (min-width: 781px) {
  .sidebar:has(> .workspace-tools[open]) > nav,
  .sidebar:has(> .workspace-tools[open]) > .workspace-tools {
    min-height: 0;
    flex: 0 1 auto;
    overflow-y: auto;
  }
  .sidebar:has(> .workspace-tools[open]) > .side-note {
    flex: 0 0 auto;
  }
}
```

Measured after the fix: closed desktop layout is identical to baseline
(sidebar safety text y 841–891, scroll height 923); with Workspace tools open
the sidebar safety note stays visible at y 818–868 at page top and y 757–876
after scrolling to 1400 (both status lines pass hit testing), sidebar scroll
height equals its 900px client height, and page scrollY remains 0 when
Workspace tools opens. Hidden main-nav and Workspace-tools items remain
reachable through their own scroll regions; the focused browser test
navigates to Settings and Activity while Workspace tools is open and collapses
it again. Mobile media rules and safety copy are unchanged.

Captures (synthetic Career Stories fixture):

- `desktop-before/light-1440-career-stories-workspace-open.png`
- `desktop-before/light-1440-career-stories-scrolled.png`
- `desktop-after/light-1440-career-stories-workspace-open.png`
- `desktop-after/light-1440-career-stories-scrolled.png`

Checks:

- `tests/browser/test_shell_desktop_sidebar_safety_67.py` passed (1440x900
  light/dark, top and scrolled page, safety hit testing, Settings and Activity
  navigation, collapse restoration).
- `tests/browser/test_mobile_shell_appearance_67.py`, `test_theme`, Vitest
  `theme.test.tsx`, build/typecheck and lint re-run on the final code.

## Follow-up: desktop sidebar scrollport focus outline (46dc99ef4 preview)

The desktop-only preview `46dc99ef4ddf667e206e8ec0a24875c20338b390` was
inspected on a new local desktop-only branch
(`MulattoTech/ui-secondary-df1e9c089d1c-desktop-shell-focus`) while preserving
`1ddfd6cb1`, `46dc99ef4` and the mobile refs. The reported Activity clipping is
part of a broader sidebar scrollport clipping issue: the desktop sidebar nav
and Workspace tools lists are independent scrollports when Workspace tools is
open (`overflow-y:auto`), while the global focus ring is
`outline:3px solid var(--color-focus)` with `outline-offset:2px` (5px outside
the button). `getBoundingClientRect` geometry and captures show:

| Target (Career Stories, scrollY 1300, Workspace tools open) | Before (46dc) | After |
|---|---|---|
| Main nav first, Dashboard (light/dark) | outline clipped top 5px, left 5px, right 5px; only bottom edge line visible | complete inset 3px ring, offset -3px, clipped 0px |
| Main nav last, Diagnostics (light/dark) | clipped bottom 5.1px, left 5px, right 5px; only top edge line visible | complete inset ring, clipped 0px (0.1px subpixel layout rounding) |
| Workspace tools summary (light/dark) | clipped top 5px, left 5px, right 5px | complete inset ring, clipped 0px |
| Workspace tools first, Pipeline (light/dark) | clipped left 5px, right 5px | complete inset ring, clipped 0px |
| Workspace tools last, Activity (light/dark) | clipped bottom 4.6px, left 5px, right 5px; only top edge line visible | complete inset ring, clipped 0px |

This genuinely impaired keyboard focus visibility: first/last targets lost
the side and scrollport-edge outline, leaving a single horizontal blue line.
All observations kept page scrollY at 1300 and both sidebar safety labels
(`Manual review only`, `External submission OFF`) visible and hit-tested in
light and dark themes.

Narrow fix (`apps/web/src/shell.css` only, desktop `min-width: 781px`): keep
the 3px focus outline inside the focused control for the sidebar navigation
buttons and Workspace tools summary:

```css
@media (min-width: 781px) {
  .sidebar nav button:focus-visible,
  .sidebar .workspace-tools > summary:focus-visible {
    outline-offset: -3px;
  }
}
```

No route files, navigation markup/actions, wording, policy, or mobile rules
were changed; the reviewed `1ddfd6cb1` desktop safety layout and the `46dc99ef4`
preview ref remain intact.

Captures (synthetic Career Stories fixture, 1440x900):

- `desktop-focus-before/light-1440-nav-first-dashboard.png` / `desktop-focus-after/light-1440-nav-first-dashboard.png`
- `desktop-focus-before/light-1440-nav-last-diagnostics.png` / `desktop-focus-after/light-1440-nav-last-diagnostics.png`
- `desktop-focus-before/light-1440-tools-first-pipeline.png` / `desktop-focus-after/light-1440-tools-first-pipeline.png`
- `desktop-focus-before/light-1440-tools-last-activity.png` / `desktop-focus-after/light-1440-tools-last-activity.png`
- `desktop-focus-before/dark-1440-nav-first-dashboard.png` / `desktop-focus-after/dark-1440-nav-first-dashboard.png`
- `desktop-focus-before/dark-1440-tools-last-activity.png` / `desktop-focus-after/dark-1440-tools-last-activity.png`

Checks on the new branch:

- `tests/browser/test_shell_desktop_sidebar_safety_67.py` 2 tests passed
  (existing safety/navigation test plus new first/last scrollport focus outline
  test covering Dashboard, Diagnostics, Workspace tools summary, Pipeline and
  Activity in light and dark; also Enter on Activity navigates).
- `tests/browser/test_mobile_shell_appearance_67.py` 2 tests passed.
- `npm --prefix apps/web run build` (typecheck + Vite) and lint passed.
