# Career Ledger design system

Issue: #1808. Status: the shared design system is complete in `apps/web`: tokens, light and dark themes, the base layer, shared components, the app shell, the layout grid, and the empty, loading and error states. Screen restyles are tracked separately as per-screen work items (#1839 to #1856) and build on this merged design system (see the handoff at the end).

## Direction (confirmed)

Career Ledger is a calm, daily-use workspace for career decisions. It is an **Operate** surface: people scan, compare and act, so hierarchy, density and familiar controls beat decoration.

The single strong device is **ink spine + ruled record rows + provenance column**. A dark ink rail holds navigation. The work surface is a quiet green-grey canvas. Deep teal marks the primary action, the selected record and verified provenance. Groups are separated by rules, not by rounded cards with shadows. Everything else stays disciplined.

Rejected on purpose: warm cream with a serif and clay accent, acid accent on near-black, identical rounded card grids, big-number hero metric tiles, gradients, all-caps eyebrow labels above headings, and coloured one-sided bars on boxes.

## Tokens

All tokens live at the top of `apps/web/src/style.css` in `:root` (light) and `:root[data-theme="dark"]`. `apps/web/src/design-tokens.test.ts` enforces them.

| Group | Tokens | Rule |
|---|---|---|
| Colour | `--color-bg`, `--color-surface`, `--color-surface-raised`, `--color-rail*`, `--color-text`, `--color-muted`, `--color-subtle`, `--color-primary*`, `--color-accent`, `--color-link`, `--color-selection*`, `--color-focus`, `--color-{success,warning,danger,info}{,-bg,-border}`, `--color-disabled*`, `--color-hover`, `--color-active`, `--color-scrim`, `--color-caret`, `--color-scrollbar-*` | Use semantic names only. Do not add raw hex values to screen CSS. Blue `--color-link` is for links and never the primary action. |
| Type | `--type-xs` 12px, `--type-sm` 14px, `--type-body` 15px, `--type-detail` 16px, `--type-section` 18px, `--type-detail-heading` 24px, `--type-page` 30px (24px on mobile); `--weight-body/control/label/title`; `--line-body/row/heading` | System UI stack, no downloaded font. 12px is the floor. Use `.num` or `time` for tabular numerals. Sentence case everywhere. |
| Spacing | `--space-1` to `--space-12` (4, 8, 12, 16, 20, 24, 32, 40, 48px) | 8–12px inside controls, 16–24px inside a group, 32px between sections. |
| Radius | `--radius-control` 6px, `--radius-row` 4px, `--radius-group` 4px, `--radius-pill` (count badges only) | Do not round cards by default. |
| Elevation | `--elevation-overlay` (one value per theme) | Only overlays (menus, sheets) get a shadow. Groups use a border or a rule, never both a border and a shadow. |
| Layout | `--layout-rail` 248px, `--layout-rail-compact` 224px, `--layout-content` 1380px, `--page-gutter` clamp(24px, 3.2vw, 48px) (16px on mobile), `--topbar-height` 92px, `--layout-detail-min` 360px | Breakpoints: 780px (mobile shell), 1023px (compact rail), 1100px (list/detail stacks). |
| Controls | `--height-control` 40px, `--height-control-touch` 44px | Touch height applies at 780px and below. |

### Light and dark

Both themes share one green-ink identity. Dark is designed, not inverted: the canvas is distinct from the surface, control borders stay visible, and selection, caret and scrollbars are themed. The existing System / Light / Dark preference (`apps/web/src/theme.tsx`) is unchanged.

## Components

Shared primitives are in `apps/web/src/ui/components.tsx`, icons in `apps/web/src/icons.tsx`, and the shell in `apps/web/src/navigation.tsx` and `apps/web/src/theme.tsx`.

| Need | Use | Notes |
|---|---|---|
| Buttons | `Button` (`primary`, `secondary`, `quiet`, `danger`; `small`; `loading`) | One primary action per view. Every variant has its own hover and pressed colours. `loading` sets `aria-busy` and disables. Disabled keeps readable text and a visible border, not opacity alone. Plain `<button>` elements get the same base styling. |
| Inputs | `Field` | Wires label, hint and error to the control with `aria-describedby` and `aria-invalid`, and keeps any description the control already has. Invalid controls get `--color-error-border`; disabled controls get the disabled fill. The error has an icon and text, so colour never carries it alone. |
| Cards or groups | `LedgerSection` | A ruled, named section (`region`) with a heading, optional description and an action slot. Use it instead of `.panel` cards. |
| Tables | `RecordTable`, `RecordHeader`, `RecordRow`, `RecordCell` | One record grammar for Jobs, Applications, Documents, Review Queue and activity. Selected rows get a full tint, a full outline, a check marker in a reserved gutter (so cells stay under their headers) and `aria-current`. Headers are visually hidden on mobile but stay available to screen readers. |
| Chips | `StatusChip` (`current`, `stale`, `degraded`, `attribute`, `grade`, `safety`) | Status uses an icon plus a word. A grade uses a 3-step meter (filled steps solid, empty steps hollow) plus a named grade, with no percentage. |
| Evidence | `EvidenceBlock` | Pairs a profile fact with a role requirement and an Approved or Suggested label. |
| Safety | `SafetyCallout`, shell `.persistent-safety` | "Manual review only / External submission OFF" is always visible in the top bar. |
| Navigation | `MainNavigation` | Desktop: dark rail with grouped destinations and service status. Mobile: bottom bar (Dashboard, Jobs, Applications, Review Queue, More) and a More sheet listing all 19 destinations. |
| Dialogs and sheets | `Dialog` | Native `<dialog>` with focus trap, Escape, backdrop close and focus return. On mobile it becomes a bottom sheet. |
| Empty | `EmptyState`, `JobsEmptyActions` | One factual reason and one safe next action. It never implies that a source ran. |
| Loading | `SkeletonRows` | Neutral rows with `role="status"` and the name "Loading records". There is no spinner-only state. |
| Error | `ErrorState` | `role="alert"`. States the problem, then the recovery, plus an optional retry action. It does not apologise. |
| Layout | `SplitView`, `PageHeader` | `SplitView` puts the list and detail side by side at 1100px and wider. The detail is a named region that scrolls on its own (`overscroll-behavior: contain`) and stacks below 1100px. |

## Reference page

`apps/web/design-system.html` renders every token, component and state above with fictional records, in light and dark (`?theme=dark`). It is for development and review only: `vite build` still bundles only `index.html`, and the page makes no API calls. From `apps/web`, run `npx vite --host 127.0.0.1` and open `/design-system.html`. `src/design-system/showcase.test.tsx` checks that every area is present, that the empty, loading and error states render with the right roles, and that the page uses tokens only. Screen slices should check new shared patterns here before using them in a screen.

Screenshots of the reference page and the before and after shell are in [`screenshots/1808/`](screenshots/1808/README.md).

## Layout grid

```text
≥1024px   [ rail 248 ][ top bar: page title · services · profile · appearance · safety ]
                      [ content ≤1380, gutter clamp(24..48) ]
                      [ list (1fr) | detail (≥360, 1.1fr, sticky, own scroll) ]   (≥1100px)
781–1023  [ rail 224 ][ same; list/detail stacked below 1100px ]
≤780      [ sticky top bar: title · profile · safety · utilities menu ]
          [ single column, gutter 16 ]
          [ fixed bottom nav, 44px+ targets, safe-area padding; hidden while typing ]
```

## Accessibility findings (WCAG 2.1 AA)

**Contrast.** The token test computes WCAG 2.x ratios for both themes. It checks text on the canvas, surface, selection, danger tint and disabled fill, rail text, links, status text on its tint, and 3:1 for control borders, the focus ring, the error border and the selected-row accent. All pass. In the direction's verified matrix, the lowest normal-text pair is light `--color-subtle` on the canvas at 4.74:1. Do not use `--color-rail-muted` on `--color-rail-selected` (4.16:1). Active rail items use `--color-rail-text`.

**Keyboard.**
- New: a "Skip to main content" link comes first in the tab order and moves focus to `<main>`. Without it, keyboard users had to tab past up to 19 rail buttons on every page.
- Every interactive element shows a 3px `--color-focus` ring. The current page uses `aria-current="page"` in the rail, the bottom bar and the More sheet.
- The More sheet traps focus, closes with Escape and returns focus to its trigger (`navigation.shell.test.tsx`, `ui/components.test.tsx`).
- "Continue setup" moves focus to the first incomplete step.
- The mobile bottom bar hides while a text field has focus, so the on-screen keyboard cannot cover the input.

**Known gaps, left for the screen slices.**
- Record rows are not yet a keyboard listbox (Up/Down to move, Enter to open), because no screen uses `RecordTable` yet. Add this when Jobs adopts it (#1840). The selected row uses `aria-current`, because `aria-selected` is not valid on a row inside `role="table"`. If Jobs adopts a listbox or grid role, switch to `aria-selected` there.
- 200% zoom and 320px width have not been rechecked on every screen.
- Reduced motion is respected globally. The only authored motion is the setup progress fill.

**Rendered review fixes, second pass.** Hovered primary buttons fell back to the base `button:hover` tint, which showed white text on a pale fill. Each variant now has its own hover and pressed state. Disabled inputs and invalid borders never applied, because the base control selector outranked both state rules. They now use the same selector. A `Field` beside a field with a hint stretched its control to 53px, and it now aligns to the start. A selected record's check marker pushed its cells out of line with the headers, so it now sits in a reserved gutter. The grade meter's empty and filled steps looked the same in dark, so empty steps are now hollow.

**Rendered review fixes, first pass.** `margin: 0 -clamp(...)` is invalid CSS, so the browser dropped the whole declaration and the top bar did not reach the page edges. It now uses `calc(-1 * var(--page-gutter))`, and a test blocks negated CSS functions. Setup chips and buttons no longer stretch to full width. Rail count badges sit on the row's centre line. Icon chips keep a gap. Mobile count badges use teal instead of error red. The all-caps setup label and rail tagline are now sentence case.

## Handoff: screen restyles (Antigravity)

The design system in this note is complete and is the base for every screen. Screen restyles are separate work items, not part of #1808: one issue and one small PR per screen, built on the merged design system.

Rules for every screen PR:
- Build on these primitives. Do not add new tokens or one-off colours in screen CSS. If a screen needs something new, extend the shared layer first, with a test, and show it on the reference page.
- Include before and after screenshots at 1440×900 and 390×844, in light and dark, using the fictional fixture only.
- Do not change behaviour or API contracts. The apply flow stays review-only.
- Swap `.panel`, `.empty`, `.alert` and ad-hoc loading text for `LedgerSection`, `EmptyState`, `ErrorState` and `SkeletonRows`.

Order, most-used first:

1. **Dashboard (#1839).** Replace the metric tile grid and the stacked `.panel` cards with a task-first `PageHeader` (one primary next action), a one-line scope strip, and `LedgerSection` plus `RecordTable` for "Next in this search" and recent source activity. Default setup to the compact summary only with product sign-off, because that is a visible behaviour change with existing browser and CLI helpers.
2. **Jobs list and detail (#1840).** Move `.job-grid` to `SplitView`. Turn job cards into `RecordRow`s with columns for role and company, grade, pay and source with collection time. Add listbox keyboard behaviour. Use one "Filters (n)" control on mobile. Remove the duplicate score in the detail.
3. **Applications (#1841).** Use the same record grammar for the list. Keep the pipeline board only where it is needed, with sticky stage headers.
4. **Settings and AI Settings (#1842).** Use `LedgerSection` groups and `Field` for every input, with hints and inline errors.
5. **Everything else (#1843 to #1856).** Review Queue, Documents, Sources, Companies, Saved Searches, Analytics, Diagnostics, Pipeline, Profile, Career Stories, Contacts, Learning, Automation and Activity.

Each screen item is done when that screen uses only the shared tokens and components, its tests stay green, and an Impeccable review of that screen finds no high-severity issues.
