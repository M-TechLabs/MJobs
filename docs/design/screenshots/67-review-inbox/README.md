# UI/UX item 67 — Daily Review Inbox presentation captures

Before and after captures for the bounded, display-only Daily Review Inbox
presentation slice. All data is sanitized fictional fixture data
(`Northstar Metrics`, `Cedar Labs`, `Harborlight Systems`, synthetic
`jobs.example.invalid` source URLs, `profile-morgan`). No real resume,
application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** clean `origin/main` baseline at `02cfbbf46`.
- **After (`after/`):** this worktree with the display-only changes in
  `apps/web/src/daily-review-inbox.tsx`, new scoped
  `apps/web/src/daily-review-inbox.css`, and `daily-review-inbox.test.tsx`.
- **Preview mount:** the real `DailyReviewInbox` React component mounted in a
  disposable loopback Vite preview entry with a three-item synthetic batch
  (new match, material change, needs attention). The wrapper caps content width
  at a Review Queue-like column; no API writes, no provider calls, no extra
  mock application flow.
- **Browser:** headless Chromium, device scale factor 1, light and dark themes.
  Desktop `1440x900`; mobile `390x844`. Non-loopback requests are aborted.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `desktop-1440-light`, `desktop-1440-dark`, `mobile-390-light`, `mobile-390-dark` | Full-page comparable captures. |
| `after/` | `mobile-390-light-focus` | Keyboard focus ring on the supporting-rationale disclosure control. |
| `after/` | `mobile-390-light-expanded` | First item's supporting rationale opened on demand with keyboard activation. |
| Root | `before-metrics.json`, `after-metrics.json` | Layout, disclosure, focus, request and page-error measurements. |

## Measured changes

Computed from `before-metrics.json` / `after-metrics.json` on the same
synthetic fixture:

- Mobile inbox height: `1429px` → `1128px` (`-21.1%`); full page
  `1513px` → `1212px` (`-19.9%`). Item heights
  `393 / 338 / 338px` → `218 / 218 / 218px`.
- Mobile supporting rationale: `0` → `3` keyboard-operable disclosure buttons;
  all three evidence regions stay in the DOM with their text and safe source
  href retained, closed by default (`hidden` + `aria-expanded="false"`). Opening
  the first item shows one evidence panel and leaves the other two closed
  (`regionHeight 1390px`, `evidenceVisibleCount 1`, `evidenceHiddenCount 2`).
- Keyboard disclosure: focus stays on the toggle after activation;
  computed focus ring is `3px solid`; label changes between
  `Show supporting rationale` and `Hide supporting rationale`.
- Desktop supporting rationale: all `3` evidence columns stay visible with
  `0` disclosure controls; hierarchy is separated by a labeled review-window
  strip, framed evidence panels, and a framed footer note
  (inbox height `824px` → `938px`, an intentional hierarchy/padding change).
- Evidence contract preserved on both viewports: day and IANA timezone
  (`For 2026-12-14 · America/Chicago`), cutoff start/end timestamps, profile
  and batch version, kind mix, why-matched rationale, source/date evidence
  (including null URL rendered as plain text), unknowns, bounded-batch and
  candidate-scan notes, and the visible manual-only statement
  `Reviewing this inbox never submits an application.`
- Zero horizontal overflow at `1440px` and `390px` in light and dark themes;
  `0` external requests, `0` page errors, `0` API writes during capture.

## Preserved behavior and ownership

- The display-only `DailyReviewInbox` contract is unchanged: exact
  `REVIEWED` / `SNOOZED` payloads with `request_id`, profile version, day,
  timezone and next-local-midnight `snooze_until`; focus stays on acted
  controls while saving or after failure; saved decisions still move focus to
  the next item or heading; stale-profile/conflict/timeout recovery and
  `Reload batch` are unchanged.
- New styles live only in `daily-review-inbox.css` and every selector is scoped
  under `.daily-review-inbox`; semantic tokens only, no raw colors, no changes
  to shared `review-queue.css`.
- Not edited: `apps/web/src/review-queue.css`,
  `apps/web/src/application-review-queue.tsx` and its tests,
  `apps/web/src/main.tsx`, `apps/web/src/daily-review-inbox-connected.tsx`,
  locale catalogs, theme/navigation/shared tokens, approval UI, `#2283`
  collector/backend files, or the `b99a0b3` browser fixture correction file
  `tests/browser/test_daily_review_inbox_connected_461.py`.
- Open PR `#2205` files (`application-review-queue.tsx`/test, `main.tsx`,
  approval/backend/browser files) and held `#465` kit files
  (`application-kit-review.tsx`, kit manifest backend) were checked for
  overlap and not edited.

## Checks

- Pinned web dependencies: `npm --prefix apps/web ci`.
- Focused Vitest run one file at a time:
  `src/daily-review-inbox.test.tsx` (18 passed),
  `src/daily-review-inbox-connected.test.tsx` (8 passed),
  `src/review-queue-ledger.test.tsx` (5 passed).
- Targeted ESLint on changed TS/TSX files passed.
- `npm --prefix apps/web run build` (typecheck plus Vite) passed.
- Targeted headless mounted browser test one at a time:
  `tests/browser/test_daily_review_inbox_connected_461.py::DailyReviewInboxConnectedBrowserTests::test_desktop_mobile_wcag_aa_keyboard_and_screenshots`
  (1 passed, 6 subtests; 1440/390 light/dark, WCAG AA, no overflow, keyboard
  focus, touch targets).
- Synthetic mounted preview harness (ignored, not committed):
  `test-tmp/item67-review-inbox/capture.py --phase before|after`.
- `git diff --check` passed.
