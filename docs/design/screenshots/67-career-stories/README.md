# UI/UX item 67 — Career Stories disclosure captures

Before and after captures for the bounded Career Stories presentation slice.
All data is sanitized fictional fixture data (`Morgan Example`,
`morgan@example.invalid`, `Synthetic fixture work history`). No real resume,
application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** clean `origin/main` baseline at `02cfbbf46`, built
  with pinned `apps/web` dependencies before the slice.
- **After (`after/`):** the Career Stories presentation changes in this
  worktree, built with `npm --prefix apps/web ci` and
  `npm --prefix apps/web run build` (typecheck plus Vite).
- **Fixture:** disposable temporary SQLite database seeded with three
  synthetic stories: a pending two-revision story (revision 1 approved,
  revision 2 pending) and two one-revision stories (one pending, one
  approved). No first-run setup, live provider, or external submission data.
- **Browser:** headless Chromium, device scale factor 1, light and dark themes.
  Desktop `1440x900`; mobile `390x844`. The loopback-only FastAPI app served
  the built web app and every non-loopback request was aborted.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `desktop-1440-light`, `desktop-1440-dark`, `mobile-390-light`, `mobile-390-dark` | Selected two-revision story viewport at the top of Career Stories. |
| `before/`, `after/` | `desktop-1440-light-full`, `desktop-1440-dark-full`, `mobile-390-light-full`, `mobile-390-dark-full` | Full-page comparable captures; before expands every revision, after keeps revision detail as native closed disclosures. |
| `after/` | `desktop-1440-light-focus`, `desktop-1440-light-expanded`, `desktop-1440-light-expanded-full`, `mobile-390-light-expanded` | Keyboard focus ring on the revision disclosure summary, and the disclosure opened on demand. |

## Measured changes

Computed from `before-metrics.json` / `after-metrics.json` on the same
synthetic fixture:

- Career story bank height: desktop `2493px` → `1936px` (`-22.3%`); mobile
  `4313px` → `3391px` (`-21.4%`).
- Full page height: desktop `3517px` → `2960px` (`-15.8%`); mobile
  `5915px` → `4992px` (`-15.6%`).
- Revision order: `Revision 1, Revision 2` → `Revision 2, Revision 1` so the
  current revision and its review action are first.
- Secondary revision detail: `0` native disclosures → `2`
  `details.career-story-revision-disclosure` elements, both closed by
  default. Each summary names the linked fact count, allowed-use count, and
  STAR/source/fingerprint content, while status chips, review confirmation,
  `Review this revision`, and `Edit Revision N as new revision` stay visible
  outside the disclosure.
- Visible current-state chips in the editor header: `0` → `2` (`Pending`,
  `Unavailable for reuse`).
- Primary action hierarchy: before, the selected-story view made
  `New career story` primary and `Save as new revision` secondary; after,
  `Save as new revision` is primary and `New career story` is secondary while
  editing an existing story.
- No horizontal overflow at `1440px` or `390px` in either theme; `0` external
  requests, `0` API writes, and `0` page errors during capture.
- Preserved contracts: verified/user-approved fact chips, stale/missing fact
  warnings, reuse availability, allowed uses, story provenance references,
  fact fingerprints, immutable revision review state, legacy unstructured text
  rendering, and source labels remain in the DOM and expandable detail.
  No API, deletion, answer-help, locale/catalog, route, navigation, theme, or
  shared-shell files were changed.

## Checks

- Pinned web dependencies: `npm --prefix apps/web ci`.
- Focused Vitest: `career-story-bank.test.tsx`,
  `career-story-bank-connected.test.tsx`, `career-story-bank-adapter.test.ts`,
  `profile-section-recommendations.test.tsx` (27 tests passed).
- `npm --prefix apps/web run build` (typecheck plus Vite) passed.
- Targeted ESLint on changed TypeScript/TSX files passed.
- Focused headless browser tests run one at a time:
  `tests/browser/test_career_story_bank.py` (1 passed) and
  `tests/browser/test_career_stories_disclosure_67.py` (1 passed; 1440/390,
  light/dark, keyboard disclosure and story-list focus, contrast, reduced
  motion, overflow, zero writes/external requests/page errors).
- `git diff --check` passed.
- Local capture harness (ignored): `test-tmp/item67-career-stories/capture.py`
  with `--phase before|after --out docs/design/screenshots/67-career-stories`.

## Reconciliation

The held `MulattoTech/ui-profile-knowledge` branch (`8d16a6ba3`) was inspected
without editing its worktree; its pre-Career-Ledger Career Stories WIP used
obsolete class names and selectors and was not carried over. Active item 67
and profile/knowledge worktrees had no dirty overlap on the Career Stories
component or its CSS. Shared route (`main.tsx`), navigation, theme/shared
tokens, Settings, Documents, kit and #2205 files were not edited.
