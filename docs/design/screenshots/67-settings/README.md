# UI/UX item 67 — Settings navigation slice captures

Before and after captures for the Settings navigation dedupe and focus-transfer
slice. All data is fictional fixture data (`Alex Fixture`). No real profile,
account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** combined base commit `e5a98c7b7` (current `main`
  `02cfbbf46` with reviewed local UI checkpoint `b89a4553` merged), before the
  Settings slice. `apps/web` built from that tree.
- **After (`after/`):** the Settings navigation slice on top of that combined
  base, built with `npm --prefix apps/web ci` (pinned lockfile) and
  `npm --prefix apps/web run build` (typecheck plus Vite).
- **Fixture:** disposable temporary SQLite database seeded with the synthetic
  `fixture` profile and discovered fixture jobs; loopback-only FastAPI app;
  every non-loopback request aborted. No persistent server or live site was
  used.
- **Browser:** headless Chromium, device scale factor 1, light and dark themes.
  Desktop `1440x900`; mobile `390x844`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `desktop-1440-workspace-tools-light`, `desktop-1440-workspace-tools-dark` | Settings active on desktop with Workspace tools opened and the sidebar scrolled to show the destination list. Before lists both `Settings` and `AI Settings`; after lists only `Settings`. |
| `before/`, `after/` | `mobile-390-more-light`, `mobile-390-more-dark` | Mobile More sheet scrolled to the workspace group. Before lists both `Settings` and `AI Settings`; after lists only `Settings`. |
| `after/` | `mobile-390-settings-light` | 390px Settings surface after choosing the single `Settings` destination; no horizontal overflow, safety indicators visible. |

## Measured changes (same isolated fixture)

- Desktop rail destinations: `19` → `18` visible destinations; Workspace tools
  entries: `7` → `6`. The single visible Settings button keeps
  `data-navigation-destination="AI Settings"` and no anchor, so the existing
  route alias/destination id and bookmark selector stay valid.
- Mobile More sheet destinations: `19` → `18`; `Settings` appears once and the
  duplicate `AI Settings` entry is gone.
- Route aliases preserved: `navigationSurface('Settings') === 'AI Settings'`,
  `firstRunNavigationTarget('configure-ai')` still targets `{tab:'AI Settings',
  anchor:''}`, and opening `AI settings` from the first-run wizard still lands
  on the Settings surface with the single visible Settings destination marked
  `aria-current="page"`.
- Focus transfer: before, activating Settings left focus on the Settings button
  (or `More · Settings` on mobile); after, focus moves to `main#main-content`.
  Non-anchored routes scroll with `behavior: smooth` normally and
  `behavior: auto` when `prefers-reduced-motion: reduce` matches; anchored
  destinations (for example Documents) keep their existing anchor scroll while
  focus still moves to main.
- Keyboard: Enter and Space on the Settings button transfer focus to main, and
  the next Tab enters main content. Mobile More selection closes the dialog and
  lands focus on main; Escape still returns focus to the More trigger.
- Width/metrics: `document.documentElement.scrollWidth == window.innerWidth`
  and `document.body.scrollWidth == window.innerWidth` at both `1440` and `390`;
  zero external requests, zero API writes, zero page errors during the headless
  audit.
- Preserved safety/status surfaces: persistent top bar `Manual review only` /
  `External submission OFF`; Settings scope strip
  `External apply: OFF · Review only`; Settings still omits the shared safety
  banner exactly as before (`contentTab` maps to `AI Settings`). Provider/model
  switch remains local state only; workflow consent, policy controls, locale
  wording and settings values were untouched.

## Checks

- Focused Vitest: `navigation.test.tsx`, `navigation.shell.test.tsx`,
  `navigation.settings.test.tsx`, `main.characterization.test.ts`,
  `navigation.analytics.test.tsx`, `navigation.diagnostics.test.tsx` — passed.
- `npm --prefix apps/web run build` (typecheck plus Vite) — passed.
- Focused headless Chromium: `python -m unittest
  tests.browser.test_settings_navigation_67` — passed (desktop 1440 normal and
  reduced motion, keyboard, alias via first-run wizard, anchored Documents,
  mobile 390 More sheet, focus, overflow, zero writes/external/errors).
- Local capture harness (ignored): `test-tmp/item67-settings-slice/capture.py`.
