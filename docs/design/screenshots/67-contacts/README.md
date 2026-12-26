# UI/UX item 67 — Contacts presentation refresh captures

Before and after captures for the bounded Contacts presentation slice. All data
is sanitized fictional fixture data (`Alex Fixture` / `alex@example.test`,
`Riley Sample`, `Casey Demo`, `Jordan Example`, `Taylor Example`, synthetic
`Northstar Metrics` / `Cedar Labs` records, and `.example.invalid` /
`careers.example.invalid` URLs). No real employer, profile, credential, resume,
application, account, or personal data appears in any image or metrics file.

## Capture setup

- **Before (`before/`):** baseline `main`
  (`02cfbbf46e6c8a5c927a4c238925e55d6155051b`), built to `apps/web/dist`.
- **After (`after/`):** current working tree Contacts presentation changes
  (`professional-contacts.tsx`, `contact-proposals.tsx`,
  `professional-contacts.css`), built to `apps/web/dist` with pinned web
  dependencies (`npm ci --prefix apps/web`).
- **Fixture:** an isolated temporary SQLite database in `FIXTURE` mode seeded
  with the synthetic fixture profile, two synthetic contacts with linked
  records and interaction history, and two evidence-bound proposals (one
  awaiting review with full provenance and one review-required with missing
  provenance). An ephemeral FastAPI app on loopback served the built web app;
  every non-loopback request was aborted. No persistent server, external
  request, outbound action, live data, or deployment was used.
- **Browser:** headless Chromium, device scale factor 1, light theme. Desktop
  `1440x900`; mobile `390x844`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `contacts-1440-top`, `contacts-1440-full` | Contacts at rest on desktop. Before shows linked-record and interaction forms permanently expanded; after keeps them on demand. |
| `before/`, `after/` | `contacts-390-top`, `contacts-390-full` | Contacts at rest on mobile. Before has horizontal overflow (`392px` scroll width at a `390px` viewport) and cramped contact/proposal table cells; after stacks cells and fits the viewport. |
| `after/` | `contacts-1440-history-open`, `contacts-390-history-open` | Native `Interaction history` summary opened with keyboard `Enter`, showing the visible `3px solid` focus outline, history list and add-to-history form. |

## Presentation scope and ownership

- **Mounted boundary verified:** `apps/web/src/main.tsx` mounts the dedicated
  Contacts surface under the `Contacts` tab as `ProfessionalContacts` plus
  `ContactProposals` when a profile is selected. `main.tsx` was not changed.
- **Reconciled ownership:** `#457` owns the evidence-bound contact proposal
  behavior and its mounted `ContactProposals` UI; its issue is closed and no
  open PR or active worktree edits touch `contact-proposals.tsx` or
  `professional-contacts.tsx`. The old `ui-profile-knowledge` branch is a
  stale, unmounted WIP restyle of the old Profile/Knowledge screens; it does
  not own the current mounted Contacts surface and no current edits overlap.
- **Files owned in this slice:** dedicated Contacts presentation JSX/CSS and
  direct tests/captures only:
  - `apps/web/src/professional-contacts.tsx`
  - `apps/web/src/contact-proposals.tsx`
  - `apps/web/src/professional-contacts.css`
  - `apps/web/src/contacts-presentation.test.tsx` (new)
  - `apps/web/src/professional-contacts.test.tsx` (direct disclosure assertions)
  - `tests/browser/test_contacts_layout_67.py` (new)
  - `tests/browser/test_professional_contacts_connected.py` (opens now-collapsed disclosures)
  - `tests/browser/test_public_contact_proposals_457.py` (opens public source results disclosure)
  - `docs/design/screenshots/67-contacts/` (sanitized captures and metrics)
- **Not changed:** `main.tsx`, shared UI components, `style.css`, navigation,
  i18n/locale catalogs, profile ledger, API/persistence/policy code, or any
  non-Contacts route. No PR, branch push, deploy, live data, or external
  submission was performed.

## Presentation changes

- **Visible at rest:** Professional contacts heading and `Add contact` /
  `Export contacts and history` actions, contact summary strip, saved-contact
  table and active contact identity, identity source URL, follow-up, duplicate
  review warning with its manual decisions, local-storage/deletion footnote,
  evidence-bound contact proposals heading and `Propose from public sources` /
  `Add evidence proposal` actions, and the full evidence table with attributed
  contact, source URL, observation time, origin, role evidence, uncertainty,
  scope, disposition, review reasons, `Review and save CRM candidate`, and
  `Dismiss proposal`.
- **Secondary views on demand:** `Linked companies, jobs, and applications`
  and `Interaction history` in the contact detail are native
  `<details>/<summary>` disclosures with visible counts, chevron indicators,
  keyboard focus outlines and 44px mobile touch targets. `Public source
  results` (after a bounded public-source request) is also a native disclosure
  below the visible evidence table. Disclosure open state is preserved across
  readback refreshes for the selected contact.
- **Mobile path:** inside the `<=780px` breakpoint, contact and proposal table
  cells stack full-width instead of being squeezed into desktop flex columns.
  Proposal action buttons wrap and fill the column; source results stack their
  status chip above the detail text.
- **Preserved safety and truthfulness:** Contact evidence provenance
  (source URL, observed time, origin, scope, uncertainty, review reasons) and
  manual review decisions remain visible. Public-source `Enable this source`
  consent remains explicit and unchecked by default in the dialog. Copy
  continues to state that saving never drafts or sends outreach, no contact
  details are invented, disabled/blocked/failed sources are not retried, and
  no outbound action occurs before review. Contacts presentation strings and
  the existing localized app-shell/navigation strings were not altered.

## Measured changes (`before-metrics.json` -> `after-metrics.json`)

- Full document scroll height: desktop `2418px` -> `1741px` (`-28.0%`);
  mobile `4090px` -> `3152px` (`-22.9%`).
- Active contact detail height: desktop `1154px` -> `477px` (`-58.7%`);
  mobile `1693px` -> `654px` (`-61.4%`).
- Evidence proposals section top: desktop `1886px` -> `1208px`
  (`-678px`); mobile `2970px` -> `2090px` (`-880px`).
- Horizontal overflow at `390px`: `true` (`392px` scroll width) -> `false`
  (`390px` scroll width). At `1440px`: `false` before and after.
- Disclosure summaries at rest: closed, bodies hidden; summary heights `40px`
  desktop and `44px` mobile.
- Keyboard check: focused `<summary>` opened and closed with `Enter`; computed
  focus outline `solid 3px`; body appeared only while open.
- Capture run safety: `0` external requests, `0` blocked outbound actions,
  `0` page errors.

## Checks executed (final working tree)

- `npm ci --prefix apps/web` (pinned `package-lock.json`; no lockfile edits).
- `npm --prefix apps/web run build` (TypeScript + Vite) PASS.
- Targeted ESLint on changed Contact TypeScript files PASS.
- Targeted Vitest, one file at a time: `contacts-presentation.test.tsx`
  (3 tests), `professional-contacts.test.tsx` (23 tests),
  `professional-contacts-client.test.ts` (8 tests),
  `contact-proposals-client.test.ts` (5 tests) — all PASS.
- Targeted headless Chromium browser tests, one at a time:
  `tests/browser/test_contacts_layout_67.py` PASS;
  `tests/browser/test_professional_contacts_connected.py` PASS;
  `tests/browser/test_public_contact_proposals_457.py` PASS.
- `git diff --check` PASS.

## Known limitations / notes

- Contacts presentation copy remains English as on baseline; only the existing
  app-shell/navigation localization was present and was left untouched.
- Full-page screenshots with the shared sticky shell top bar and bottom mobile
  navigation can show a sticky/nav seam at the viewport boundary; interactive
  disclosure captures use the real viewport so the sticky shell is visible as
  a user sees it.
- Existing browser tests were updated only to open the now-collapsed
  disclosures before interacting; their data, profile-scope, safety, readback,
  consent, and no-outbound-action assertions are unchanged.
