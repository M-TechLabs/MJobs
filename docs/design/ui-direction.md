# Career Ledger — MJobs visual direction (tracked record)

**Version:** 2 · 2026-12-19 direction · **Tracked refresh:** 2026-12-26 · **Mode:** Operate

**Status:** confirmed Career Ledger visual direction. The shared tokens, themes and components are implemented in `apps/web/src/style.css`, `apps/web/src/theme.tsx`, `apps/web/src/ui/components.tsx`, `apps/web/src/navigation.tsx` and documented in [CAREER_LEDGER_DESIGN_SYSTEM.md](CAREER_LEDGER_DESIGN_SYSTEM.md). This file is the tracked record of the historical v2 direction at `H:\MJobs-Local\reports\ui-direction.md` (preserved unchanged outside Git); it fixes the stale mockup references and adds current evidence pointers without introducing new direction or claiming final acceptance. Current candidate disposition and open findings are in [ui-audit.md](ui-audit.md).

## Direction and identity

**Career Ledger** is a local career file: each opportunity is a ruled record with a role, match grade, source authority, and collection time; each action can be traced to a selected profile and reviewed fact. The desktop shell uses a dark ink spine against a quiet, slightly green-gray work surface. Teal marks the action and verified source trail; table rules, tabular numerals, and a selected row’s full-width tint make the ledger literal. The interface leads with current work, then scope and evidence. It should feel composed for recurring career decisions, not like a sales dashboard or generic SaaS admin kit.

The visual signature is **ink spine + ruled record rows + provenance column**. It is the one strong device. Surfaces remain mostly flat, groups use rules, and controls retain familiar native affordances. Data, source authority, profile scope, and the manual-review boundary remain visible before a user acts.

### Design passes and typography decision

**Pass 1:** dark ink rail, cool paper-like canvas, deep teal action, one recurring record-row pattern, and system-ui text with a fixed compact scale.

**Pass 2:** after comparing with the brief and Frontend Design’s default warnings, I kept the dark ink/teal character already present in MJobs rather than move toward pale blue SaaS chrome. I rejected warm cream + serif + clay, acid-on-near-black, newspaper hairlines, identical rounded cards, hero-stat tiles, gradient, and all-caps eyebrows. I made the ledger visible through structured columns and record rules rather than decoration.

**Typeface:** use the deliberate system stack `system-ui, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif`; no font download, CDN, or product asset is introduced in this direction-only slice. `system-ui` makes the UI familiar and local on every platform; its metrics and exact shapes vary by OS, so screenshots made on Windows do not prove identical mobile/Mac rendering. The identity comes from the ink/teal palette and record grammar rather than a proprietary display face. If later visual QA shows a consequential cross-platform mismatch, evaluate an OFL-licensed self-hosted Source Sans 3 variable Latin `woff2` plus its OFL license in a separate approved token PR; do not fetch it at runtime. No serif pairing is proposed.

Type scale is fixed, with `font-variant-numeric: tabular-nums` on counts, compensation, and timestamps; use `.num` for aligned measures. 12px/0.75rem metadata and chips (never smaller); 14px/0.875rem controls and record text; 15px/0.9375rem body; 16px/1rem detail prose; 18px/1.125rem section headings; 24px/1.5rem detail headings; 30px/1.875rem page title on desktop and 24px on mobile. Weights: 400 body, 500 secondary controls, 600 labels and task titles, 700 current destination or page title. Line heights: 1.5 body/prose, 1.4 row and control text, 1.2–1.3 headings. Tracking is 0 except page titles at −0.02em. Prose measure is 65–75ch; dense table rows are exempt.

## Color tokens

Core palette: **Spine ink** `#15303A`; **Ledger canvas** `#F2F4F3`; **Record ink** `#16262E`; **Review teal** `#1B6B5C`; **Rule gray-green** `#D5DEDA`; **Selection tint** `#E3EEEA`. Link/info blue `#2459C4` is secondary and is never the primary action color.

### Light theme

| CSS token | Value | Role |
|---|---|---|
| `--color-bg` | `#F2F4F3` | Canvas |
| `--color-surface` | `#FFFFFF` | Record/table and control surface |
| `--color-surface-raised` | `#E8ECE9` | Subtle raised control/disabled layer |
| `--color-rail` | `#15303A` | Persistent dark spine |
| `--color-rail-text` | `#C9D8DC` | Rail labels and selected text |
| `--color-rail-muted` | `#93A9B0` | Secondary rail labels on unselected rail only |
| `--color-rail-selected` | `#24464C` | Current destination fill; use rail text, not muted text |
| `--color-border` | `#D5DEDA` | Decorative row/group rules only |
| `--color-border-control` | `#7C8C92` | Input/select/button boundary, ≥3:1 |
| `--color-text` | `#16262E` | Primary text |
| `--color-muted` | `#4F6168` | Supporting text, provenance, placeholders |
| `--color-subtle` | `#5E6F75` | Quiet text only where ≥4.5:1 on its surface |
| `--color-primary` / `--color-primary-text` | `#1B6B5C` / `#FFFFFF` | Main safe action |
| `--color-accent` | `#1B6B5C` | Provenance and selected-record marker |
| `--color-link` | `#2459C4` | Links and source navigation |
| `--color-success` / `--color-success-bg` | `#145C4E` / `#E3F1EC` | Current/verified |
| `--color-warning` / `--color-warning-bg` | `#7A4B00` / `#FBEFD5` | Stale source/attention |
| `--color-danger` / `--color-danger-bg` | `#8F3930` / `#F9E8E5` | Error/destructive |
| `--color-info` / `--color-info-bg` | `#204E9D` / `#E9F0FA` | Informational |
| `--color-selection` / text | `#E3EEEA` / `#16262E` | Full selected row or menu item |
| `--color-focus` | `#165DCC` | 3px keyboard ring on light surfaces |
| `--color-error-border` | `#A7473C` | Invalid field boundary |
| `--color-disabled` / text / border | `#E4E8E6` / `#53645F` / `#6D807A` | Disabled controls; not opacity-only |
| `--color-hover` / `--color-active` | `#EAF1EE` / `#D9E8E2` | Hover/pressed background |
| `--color-scrim` | `rgba(10,25,28,.58)` | Modal backdrop |
| `--color-caret` / scrollbar thumb / track | `#1B6B5C` / `#839691` / `#E2E8E5` | Native input and scroll surfaces |

### Dark theme

The dark theme keeps the same green-ink identity, not a separate navy/blue palette. Its canvas is distinct from surface; controls get explicit visible borders. Set `color-scheme: dark`, themed text selection, caret and scrollbars. Appearance uses the existing **System / Light / Dark** preference; no theme-persistence change is proposed.

| CSS token | Value | Role |
|---|---|---|
| `--color-bg` | `#101C20` | Dark canvas |
| `--color-surface` | `#1B2E31` | Record and control surface |
| `--color-surface-raised` | `#23383A` | Raised layer |
| `--color-rail` | `#102B31` | Dark spine |
| `--color-rail-text` | `#C9D8DC` | Rail text |
| `--color-rail-muted` | `#93A9B0` | Unselected secondary rail text |
| `--color-rail-selected` / selected text | `#24433E` / `#E3EEEA` | Current destination |
| `--color-border` | `#405B57` | Decorative rules |
| `--color-border-control` | `#8DA9A3` | Control boundary, ≥3:1 |
| `--color-text` | `#E8F0ED` | Main text |
| `--color-muted` / `--color-subtle` | `#B3C3BF` | Supporting text |
| `--color-primary` / foreground | `#74C8B1` / `#10231F` | Teal action |
| `--color-accent` | `#74C8B1` | Provenance and selected marker |
| `--color-link` | `#A7C7F3` | Links/info blue |
| `--color-success` / tint | `#76D0B1` / `#24423A` | Current/verified |
| `--color-warning` / tint | `#F5C875` / `#4C370D` | Stale/attention |
| `--color-danger` / tint | `#FFAB9F` / `#492A28` | Error/destructive |
| `--color-info` / tint | `#A7C7F3` / `#263A50` | Information |
| `--color-selection` / text | `#24433E` / `#E3EEEA` | Selected record |
| `--color-focus` | `#A7D9CC` | Keyboard ring on dark surfaces |
| `--color-error-border` | `#FFAB9F` | Invalid field boundary |
| `--color-disabled` / text / border | `#344441` / `#B3C3BF` / `#8DA9A3` | Disabled but legible |
| `--color-hover` / `--color-active` | `#294341` / `#34544E` | Hover/pressed surface |
| `--color-scrim` | `rgba(0,0,0,.70)` | Modal backdrop |
| `--color-caret` / scrollbar thumb / track | `#74C8B1` / `#748C86` / `#1B2E31` | Native input and scroll surfaces |
| `--color-selection-text-native` | `#10231F` | Legible selected text on the teal browser selection background |

### Verified contrast matrix

Ratios use WCAG 2.x relative luminance, calculated locally by `contrast_check.py` and rounded to two decimals. Normal text pairs meet 4.5:1; control boundaries, focus, disabled boundaries, and other non-text indicators meet 3:1. Ratios are against the actual listed rendered pair, not inferred across different surfaces.

| Theme | Foreground / indicator | Surface | Ratio |
|---|---|---|---:|
| Light | Main ink `#16262E` | Canvas `#F2F4F3` | 14.07 |
| Light | Muted `#4F6168` | Canvas `#F2F4F3` | 5.86 |
| Light | Muted `#4F6168` | White `#FFFFFF` | 6.48 |
| Light | Subtle `#5E6F75` | Canvas `#F2F4F3` | 4.74 |
| Light | Rail text `#C9D8DC` | Rail `#15303A` | 9.46 |
| Light | Rail muted `#93A9B0` | Rail `#15303A` | 5.64 |
| Light | Rail muted `#93A9B0` | Rail selected `#24464C` | 4.16; do not use this pairing |
| Light | White `#FFFFFF` | Teal action `#1B6B5C` | 6.36 |
| Light | Teal `#1B6B5C` | Canvas `#F2F4F3` | 5.75 |
| Light | Link `#2459C4` | White `#FFFFFF` | 6.36 |
| Light | Link `#2459C4` | Canvas `#F2F4F3` | 5.76 |
| Light | Selected text `#16262E` | Selection `#E3EEEA` | 13.09 |
| Light | Success `#145C4E` | `#E3F1EC` | 6.76 |
| Light | Warning `#7A4B00` | `#FBEFD5` | 6.50 |
| Light | Danger `#8F3930` | `#F9E8E5` | 6.33 |
| Light | Info `#204E9D` | `#E9F0FA` | 6.94 |
| Light | Control border `#7C8C92` | White `#FFFFFF` | 3.49 |
| Light | Control border `#7C8C92` | Canvas `#F2F4F3` | 3.16 |
| Light | Focus `#165DCC` | Canvas `#F2F4F3` | 5.48 |
| Light | Focus `#165DCC` | White `#FFFFFF` | 6.05 |
| Light | Rail focus `#A7D9CC` | Rail `#15303A` | 8.87 |
| Light | Rail focus `#A7D9CC` | Selected rail `#24464C` | 6.54 |
| Light | Disabled text `#53645F` | `#E4E8E6` | 5.06 |
| Light | Disabled boundary `#6D807A` | `#E4E8E6` | 3.38 |
| Dark | Main ink `#E8F0ED` | Canvas `#101C20` | 14.99 |
| Dark | Muted `#B3C3BF` | Surface `#1B2E31` | 7.74 |
| Dark | Rail muted `#93A9B0` | Rail `#102B31` | 6.05 |
| Dark | Rail text `#C9D8DC` | Rail `#102B31` | 10.16 |
| Dark | Teal `#74C8B1` | Canvas `#101C20` | 8.80 |
| Dark | Action text `#10231F` | Teal `#74C8B1` | 8.30 |
| Dark | Selected text `#E3EEEA` | Selection `#24433E` | 9.08 |
| Dark | Success `#76D0B1` | `#24423A` | 5.97 |
| Dark | Warning `#F5C875` | `#4C370D` | 7.21 |
| Dark | Danger `#FFAB9F` | `#492A28` | 7.04 |
| Dark | Info `#A7C7F3` | `#263A50` | 6.71 |
| Dark | Control border `#8DA9A3` | Surface `#1B2E31` | 5.63 |
| Dark | Control border `#8DA9A3` | Canvas `#101C20` | 6.90 |
| Dark | Focus `#A7D9CC` | Canvas `#101C20` | 11.12 |
| Dark | Focus `#A7D9CC` | Surface `#1B2E31` | 9.07 |
| Dark | Focus `#A7D9CC` | Rail `#102B31` | 9.52 |
| Dark | Disabled text `#B3C3BF` | `#344441` | 5.60 |
| Dark | Disabled boundary `#8DA9A3` | `#344441` | 4.07 |

Decorative rule `--color-border` is not used to identify a control. The rail’s muted color is reserved for unselected entries; active entries use `--color-rail-text`. Status always includes a textual label and authored icon, so color alone never carries meaning.

## Layout, rhythm, and component specification

- **Spacing:** 4, 8, 12, 16, 20, 24, 32, 40, 48px. Use 8/12 inside controls, 16–24 within a record group, 32 between page sections.
- **Radii:** 6px controls; 4px rows/dialog group corners; pill radius reserved for count badges only. Avoid rounded cards as a default container.
- **Elevation:** one rule system. Borders and record separators define groups; no general card shadows. Selected record gets a full-row tint, a full-row outline, and a small authored check marker at the leading edge—never a colored one-sided bar.
- **Motion:** 150–200ms only for state feedback and opening a sheet. No page-load choreography. Reduced-motion removes nonessential transition/animation. Row detail swap may use one subtle ≤150ms transition after implementation.
- **Breakpoints:** below 780px uses bottom navigation and a single-column flow; 780–1023px keeps a compact 224px rail; ≥1024px uses the 248px rail. At 320px, controls reflow and prose wraps; test 200% zoom. This proposal replaces ambiguous 760/960/780/860 mockup thresholds; reconcile current product CSS at implementation.
- **Desktop shell:** scrollable 248px dark spine, profile/workspace controls in sticky top bar, persistent shell safety flag, and 1380px content max. The list/detail job split uses fluid columns; below 1100px the detail moves under the list. A detail region is independently scrollable at desktop with `max-height: calc(100vh - 92px)`, visible focus, and `overscroll-behavior: contain`.
- **Mobile shell:** sticky profile/appearance/service/safety header plus fixed bottom nav with safe-area padding. Content reserves nav height. Hide the fixed bottom nav while a text field has focus so the on-screen keyboard cannot cover an input. Detail is a separate mobile screen with a “Back to jobs” control and retained shell safety status.
- **Page header:** task statement first, one primary next action, then setup progress. No greeting that needs time-zone/profile-name logic.
- **Fields/buttons:** 40px minimum desktop; 44px touch target mobile. Boundary uses `--color-border-control`, not a decorative group line. Primary/secondary/quiet/danger buttons preserve default, hover, active, focus, disabled, loading states. Invalid field gets error border plus text. Disabled states retain readable text and a visible boundary; never reduce opacity alone. Search stays visible on mobile; one “Filters (n)” button opens a native sheet instead of scattering selects.
- **One recurring record row:** fixed desktop columns (record title/company, match or record state, right-aligned numeric/pay, source/provenance+collected); hairline row boundaries; tabular numerals. The same anatomy maps to Jobs, source activity, Applications, Documents, Review Queue. Mobile converts to two/three-line vertical rows; title clamps at two lines, company/source identifiers wrap anywhere. Full row is keyboard selectable. In the split view, list is a labeled listbox with selected row state; Up/Down moves focus and selection, Enter opens the detail, `aria-current`/`aria-selected` reflects the current item. Detail has a named landmark. External source link says it opens the original listing, uses an authored external-link icon, and `rel="noopener"`.
- **Provenance column:** source name and collection timestamp are visible at list level, not a faint bottom footer. Long source identifiers wrap in detail and truncate only in the compact row with full value available to assistive technology.
- **Match/evidence:** Grade chip uses a three-step meter and a text grade (Strong/Good/Needs review). Numeric percentages are omitted from the mockup to avoid false precision. Detail reports “Matches 3 of 4 reviewed profile facts” once, then fact-to-requirement pairs with Approved/Suggested labels; unavailable evidence explicitly says “Unavailable.” Do not repeat a score in the detail badge.
- **Chip taxonomy:** `status` = icon + word + semantic tint (Current, Stale, Degraded); `attribute` = plain text with no tint (Hybrid, Health tech); `grade` = meter + named grade; `safety` = persistent dark-spine label; `count` = compact outlined numeral. Leave 6–8px before actions. Color never replaces wording/icon.
- **Setup strip:** exact ten-step model and compact visible “x/10” summary (accessible name reads “x of 10 steps complete”); ≥120px-wide, 6px-high real progress track. `Continue setup` exposes the expanded list and focuses/scrolls the next incomplete item; `Set up later` collapses it and `Resume first-run setup (x/10)` brings the summary back. Expanded list uses native numbering once and keeps the step-10 saved-search/source selects and Run action. Progress remains profile-scoped, from saved product data and browser-stored acknowledgements. Existing “Set up later” localStorage hide/resume behavior and safety notice remain. The saved-search/source selects and run action inside step 10 stay in the expanded step.
- **Setup behavior boundary:** replacing the currently full visible checklist with a collapsed-by-default summary is a small visibility/interaction change, not purely CSS. Keep existing progress calculation, inline actions, profile key, and hide/resume persistence; add a focused interaction test for expand, first incomplete step focus/scroll, hide, and resume before implementation. The mockup’s toggling is illustrative. A one-line compact variant belongs above each of the 12 currently affected screens (Dashboard, Jobs, Saved Searches, Applications, Review Queue, Documents, Settings, Profile, Career Stories, Contacts, Learning, AI Settings); never push the selected task below a ten-step list.
- **Empty state:** one factual reason plus one safe next action; profile scope named. Loading uses neutral row skeletons and a text state. Source failure/degraded status is visible and includes recovery text; empty/loading/error states do not imply successful data retrieval.
- **Dialog/toast:** More and filter panels use native `<dialog>` for modal focus, Escape close, and focus return; grouped headings, selected page marker and accessible labels. Toast confirms local state changes only, never external submission.

### Dashboard — desktop

```text
┌────── dark spine ──────┬───────────────────────────────────────────────────────────────────┐
│ MJobs / workspace      │ Profile + New profile · Appearance · Services · Safety OFF       │
│ Daily work             ├───────────────────────────────────────────────────────────────────┤
│ Dashboard              │ 3 matches ready for your review              [Review matches]     │
│ Jobs (6)               │ ━ ruled title divider                                             │
│ Applications (3)       │ Setup 3 of 10 ━━━━━━━ Next: Configure desired jobs [Continue]     │
│ Review queue (0)       │ Workspace: 24 open / 3 sources │ Morgan: 8 saved matches           │
│ Documents              │ Next in this search                                                   │
│ Workspace              │ Task             Profile         State           Source record       │
│ Sources / Analytics    │ Review matches   Morgan Example  Ready to review 3 new listings      │
│ Settings / More pages  │ Refresh source   Workspace       Stale            Built In / checked   │
│ Local services         │ Recent source activity — same ruled record-row grammar             │
└────────────────────────┴───────────────────────────────────────────────────────────────────┘
```

### Dashboard — mobile (390px)

```text
┌──────────────────────────────────────┐
│ Active profile / New profile         │
│ Appearance / Services                │
│ Manual review only / Submission OFF  │ sticky shell flag
│ 3 matches ready for your review      │
│ [Review matches]                     │
│ Setup 3/10 ━━━━━ [Continue] [Later]    │ compact one-line progress strip
│ Workspace 24 roles │ Morgan 8 saved  │ one scope strip
│ Next in this search                  │
│ Review three new matches             │
│ Refresh source records               │ vertical, ruled rows
├──────────────────────────────────────┤
│ Dashboard Jobs Applications Review More │
└──────────────────────────────────────┘
```

### Jobs — desktop

```text
┌──── dark spine ────────┬──────────────────────────────────────────────────────────────────┐
│ Jobs                   │ Search roles                     Location / Match / Sort          │
│                        │ 24 listings · 8 for this profile                                  │
│                        │ Role + company   Grade       Pay       Source + collected         │
│                        │ ┌ selected full-row tint + leading check ─────────────────────┐ │
│                        │ │ Senior Product Designer  Strong  $145–172k  Design Jobs / 9:02│ │
│                        │ ├──────────────────────────────────────────────────────────────┤ │
│                        │ │ Staff UX Designer        Good    $158–194k  Northwest / 8:35 │ │
│                        │ └──────────────────────────────────────────────────────────────┘ │
│                        │                  Independently scrollable detail                 │
│                        │ Facts · evidence pairs · source record · review boundary          │
└────────────────────────┴──────────────────────────────────────────────────────────────────┘
```

### Jobs — mobile list and drill-in detail

```text
┌─────────────────────────────────────┐        ┌─────────────────────────────────────┐
│ Sticky profile / appearance / safety│        │ [Back to jobs] · safety stays shown │
│ Jobs                                │        │ Senior Product Designer             │
│ [Search jobs               ]        │        │ Employer, place, salary, collected   │
│ [Filters (2)]                       │        │ [Save] [Review source]              │
│ 24 listings · 8 for this profile    │        │ Evidence pairs (approved/suggested)  │
│ Senior Product Designer · Strong   │ tap →  │ Source record · manual review only   │
│ Harbor Health · $145–172k · source │        │                                     │
│ Staff UX Designer · Good           │        │                                     │
│ Morrow Market · salary unavailable │        ├─────────────────────────────────────┤
├─────────────────────────────────────┤        │ Dashboard Jobs Applications Review More │
│ Dashboard Jobs Applications Review More │     └─────────────────────────────────────┘
└─────────────────────────────────────┘
```

## Complete navigation and shell mapping

The canonical list below names all 19 current destinations. Desktop exposes primary destinations in the rail and a “More pages” native dialog for destinations not pinned there; mobile pins four frequent destinations and places the remaining 15 in grouped More sheet. The current page always gets `aria-current="page"`; if current destination is in More, the More button shows the page name/current marker and its item is selected in the sheet.

| Existing destination | Desktop location | Mobile location / mapping |
|---|---|---|
| Dashboard | Daily work rail | Bottom nav |
| Jobs | Daily work rail | Bottom nav |
| Saved Searches | Jobs saved-search subview | More → Search and records → Jobs saved-search view |
| Companies | Sources company subview | More → Search and records → Sources company view |
| Applications | Daily work rail | Bottom nav, full label “Applications” |
| Review Queue | Daily work rail, badge | Bottom nav, full “Review queue” label and badge |
| Documents | Daily work rail | More → Search and records |
| Automation | More pages dialog | More → Workspace tools |
| Sources | Workspace rail | More → Search and records |
| Analytics | Workspace rail | More → Workspace tools |
| Settings | Workspace rail; aliases AI Settings | More → Workspace tools; same AI Settings surface |
| Diagnostics | More pages dialog | More → Workspace tools |
| Pipeline | More pages dialog | More → Search and records; horizontal board is allowed only here with sticky stage headers and “Stage 2 of 5” position cue |
| Profile | More pages dialog and profile controls | More → Workspace tools; Active profile / New profile stay in shell |
| Career Stories | More pages dialog | More → Workspace tools |
| Contacts | More pages dialog | More → Workspace tools |
| Learning | More pages dialog | More → Workspace tools |
| AI Settings | More pages dialog; same surface as Settings | More → Workspace tools; same configuration surface |
| Activity | More pages dialog | More → Workspace tools |

Shell controls remain explicit: **Active profile** selector and **New profile** action in the top bar; **Appearance: System / Light / Dark**; **Services ready/degraded** with explanatory warning; supplied badges on Jobs, Applications, Review Queue; persistent **Manual review only / External submission OFF** indicator at shell level and contextual safety copy on decision screens. Desktop service status also appears in the rail. On mobile the header stays sticky with the same safety status. More is a native modal dialog/sheet with grouped links, selected page, visible Close control, focus trap, Escape, and focus return; its keyboard behavior must be verified at implementation. The compact mobile setup variant is one line: `x/10`, a ≥120px progress bar, Continue, and Later (with its full accessible label); the next real step is announced in the Continue label and visible after expansion. The bottom bar has ≥44px targets, 12px labels, safe-area padding, `aria-current`, and badge display. It hides while text input is focused. The chosen layout switches at 780px; 780–1023px keeps a compact rail, ≥1024px uses full rail, resolving the previous overlapping 760/960 and 780/860 proposals.

## State and component checks

| Component/state | Visual rule and mock evidence |
|---|---|
| Record row: default/hover/focus/selected | Rule-separated; hover tint; 3px focus; selected full-row tint + full outline + authored check; no one-sided bar |
| Button: default/hover/active/focus | Primary deep teal, secondary outlined, quiet text button; fixed 40px desktop / 44px mobile |
| Button: disabled/loading | Readable disabled text and ≥3:1 boundary; loading uses text plus neutral skeleton, no spinner-only state |
| Search field: invalid | Red boundary, `aria-invalid`, explicit recovery copy; not color alone |
| Grade/status/attribute/safety/count | Separate variants as specified above; grade not duplicated in detail |
| Empty Jobs | Profile-specific reason and “Choose a source” action; no empty state claims a source ran |
| Setup | 0/10, 1/10 with next step blocked, real 3/10, expanded 10-step list; safety visible at all times |
| Loading list/detail | Four neutral row skeletons; action disabled with “Loading records” |
| Source warning / services degraded | Stale source chip and separate shell service status; explanatory banner |
| Long data | Two-line title; long company and source identifier wrap without horizontal overflow |
| Dark | Both Dashboard and Jobs rendered in light and dark; control borders and selection stay explicit |
| Mobile Jobs | Vertical rows, one Filters sheet, separate detail screen with Back to jobs; no nested horizontal carousel |

## Token map and implementation boundary

Implemented product tokens live in `apps/web/src/style.css` under the existing theme selector and map the CSS table names directly: `--color-*`, `--space-*`, `--radius-*`, `--height-control`, and `--nav-height`; `apps/web/src/design-tokens.test.ts` enforces the shared sizing/radius/contrast contract. The tracked historical mockups use the same variable names in [mockups/mockup.css](mockups/mockup.css). The shared `RecordRow` component owns columns, metadata, match/state variant, selected/focus states, and responsive reflow; dashboard activity, Jobs, Applications, Documents, and Review Queue compose that row instead of bespoke cards. The remaining shared layer owns `AppRail`, `MobileNav`, `MoreSheet`, `ShellSafety`, `PageHeader`, `SetupStrip`, `Field`, `Button`, `StatusChip`, `EvidenceList`, `EmptyState`, `SkeletonRows`, `DetailPanel`, and `Toast/Dialog`. The historical mockup revision changed no product code, repo assets, skills, PR, issue, or GitHub artifact; current candidate evidence is tracked separately under [screenshots/67-audit-refresh/](screenshots/67-audit-refresh/README.md).

## Local mockups, screenshots, and evidence limits

The tracked mockup set is documented in [mockups/README.md](mockups/README.md). [mockups/dashboard.html](mockups/dashboard.html) and [mockups/jobs.html](mockups/jobs.html) are the historical static design mockups; [mockups/mockup.css](mockups/mockup.css) is their only stylesheet, and icons are hand-authored inline SVG symbols. There are no remote fonts/images, network assets, or product data writes. The tracked `jobs.html` copy fixes the stale `../ui-mockups/dashboard.html?state=setup-zero` link to `dashboard.html?state=setup-zero`. [mockups/capture_mockups.py](mockups/capture_mockups.py) now resolves files relative to its own directory, accepts `--out`, and uses local Playwright/Chromium with non-loopback HTTP/HTTPS requests aborted. It rendered **39 screenshots**: the core light and dark Dashboard/Jobs at 1440×900 and 390×844, no-profile, setup 0/10, setup blocked at 1/10, the expanded setup list, More sheet, empty Jobs, mobile detail, loading, stale-source/degraded-service, invalid input, and long-title/company/source states. All 39 PNGs are tracked byte-identically under [mockups/screenshots/](mockups/screenshots/) and hashed in [mockups/mockup-manifest.json](mockups/mockup-manifest.json); a bounded render from the tracked folder reproduced all 39 byte-identically with all measured document widths equal to their viewport widths and zero page errors. The separate `dashboard-setup-expanded-full.png` is an additional full-page reading aid, not a viewport capture. Selected mockup captures were visually compared with current candidate Dashboard and Jobs captures; the state mapping, divergences, and missing current-state captures are recorded in [mockups/README.md](mockups/README.md).

Historical baseline note (preserved from the 2026-12-19 report; those external baseline captures were not reopened in this refresh): `H:\MJobs-Local\reports\ui-audit\populated` contains **42 PNG files** (plus README.md). The independent reviewer inspected Dashboard, Job detail, Jobs mobile, and Application detail captures and found that they remain wizard-first/anchor-scrolled; fixture Morgan Example, degraded service status, nav counts, Appearance selector, and New profile are visible, but no actual job list or authoritative job/application detail state is evidenced. Therefore mockup role details remain fictional and are not claims about a real listing. Audit screen coverage exists across those 42 images, but the underlying job-card behavior still needs a purpose-made safe fixture before production visual acceptance. That historical gap is distinct from the current candidate's bounded synthetic Dashboard/Jobs captures in [screenshots/67-audit-refresh/](screenshots/67-audit-refresh/README.md), which do not establish full-screen acceptance either.

## Audit traceability

| Item | Revised direction/mocks |
|---|---|
| H1 setup interrupts task | Compact 10-step summary sits below task header; expanded sequence is on demand; 0/10, 1/10 blocked, and 3/10 states rendered; mobile uses a single-line progress strip and identifies the next step in its accessible Continue name; one-line variant specified for all 12 affected destinations. Existing profile-scoped progress, hide/resume and inline actions preserved; collapsing by default is called out as a test-requiring behavior change. |
| M1 clipped mobile navigation | Sticky bottom bar, readable full labels, current-state styling, count badges, More sheet, safe-area/padding/keyboard behavior, and complete IA mapping. |
| M2 wireframe panel scaffold | One two-part scope strip, ruled task/activity ledger, and list/detail composition replace stacks of equal cards. |
| M3 tiny metadata | 12px absolute content floor, darker verified muted token, tabular numbers, no low-contrast gray provenance. |
| M4 empty states lack action | Empty Jobs screenshot states profile scope and provides one safe “Choose a source” action. |
| M5 mobile long scans/comparison | Vertical compact records and separate detail route; filters collapse to one sheet; pipeline alone gets a positional horizontal-scroll spec. |
| L1 duplicate step numbers | Native ordered list numbers once; no repeated manual number. |
| L2 chip/action spacing | 6–8px between chip groups and actions; semantic chips stay secondary. |
| L3 operations-console sameness | Plain task statement, source log, evidence pair, and record rows; technical detail only where it establishes provenance/recovery. |
| Product truths | Profile/workspace scope strip; local service status; source provenance; persistent Manual review only / External submission OFF; fictional data labeled. |
| Reviewer P0-1 | Literal ledger rows/provenance, no three stat tiles, ink spine + teal action, inline SVG icons. |
| Reviewer P0-2 | Explicit utilitarian system stack choice/tradeoff, offline-only, fixed scale and tabular numerals. |
| Reviewer P0-3 | One canonical token map; 12px type floor; ≥3:1 control edges; aligned amber; verified light/dark contrast; 40/44px control heights. |
| Reviewer P0-4 | Exact 10 labels and presentation/behavior boundary, profile persistence, existing step actions, next-step focus/scroll test. |
| Reviewer P0-5/P0-6 | “Applications” and “Review queue” full labels; all 19 destinations mapped; selector, New profile, appearance, badges and service status located. |
| Reviewer P0-7 | Persistent shell safety indicator at desktop/mobile, plus contextual detail reminder. |
| Reviewer P1-1..9 | Vertical mobile rows/detail; More/nav mechanics; task-first dashboard; no duplicate percentage; independent detail scrolling; rendered states; designed dark theme; corrected contrast matrix; separate chip variants. |

## Verification and remaining design review

The historical mockups were rendered on Windows Chrome at the named exact viewports; local layout-overflow and JavaScript page-error checks passed on all final capture states, and the tracked render check reproduced 39/39 PNGs byte-identically. The historical `contrast_check.py` reproduces the light/dark contrast matrix, including focus on content and rail surfaces. This verifies static mockup layout and listed token pairs only; it does not establish product interaction, assistive-technology behavior, production theme application, or real populated job data. Before token implementation, request the reviewer’s focused re-review of: the ink/teal identity versus existing product teal, the compact setup’s small behavior change, the grouped More IA, and the vertical mobile list/detail route. At implementation, verify 320px and 200% zoom, actual keyboard/focus behavior, reduced motion, live theme preference, external source-link behavior, and real fixture content. Print styling is out of scope.

Current candidate status (2026-12-26): the shared implementation is present; fresh bounded synthetic Dashboard/Jobs captures cover populated, empty and no-profile states at 1440×900, 390×844 and 320×800 in light and dark, with persistent safety wording intact and zero horizontal overflow ([manifest](screenshots/67-audit-refresh/manifest.json)). Fresh mounted captures on exact base `4657d5ec` also cover setup-zero/expanded setup/blocked (actual 3/10 vs mockup illustrative 1/10), More sheet, real-503 degraded vs browser-aborted simulated unavailable ([setup-state](screenshots/67-audit-refresh/setup-state/README.md)), and Jobs selected detail/long-data/input-error states ([jobs-states](screenshots/67-audit-refresh/jobs-states/README.md)); these captures do **not** include later focus-clearance or graph patches. The current assembled candidate remains **local NO-GO / completion PARTIAL** because the 320/390 keyboard focus occlusion finding is open, M10 graph findings remain open, and fresh Jobs quick-nav reveal, validation/accessibility and long-stack findings remain open at exact preview `4657d5ec`; see [ui-audit.md](ui-audit.md) and [keyboard/manifest.json](screenshots/67-audit-refresh/keyboard/manifest.json). No final acceptance, publication, merge, or release claim is made.
