# UI/UX item 67 — Documents screen refresh captures

Before and after captures for the Documents screen refresh. All data is
sanitized fictional fixture data (`Morgan Example`, `portfolio-notes.txt`,
`morgan-example-base-resume-v*.txt`, `harborlight-cover-letter.txt`). No real
resume, application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline working tree at `b864f4834`.
- **After (`after/`):** refreshed Documents-owned component and CSS in this
  worktree plus the corrective re-review commit on top of `b0f46afe3`, built to
  `apps/web/dist`.
- **Fixture:** an isolated temporary SQLite database seeded with the synthetic
  `fixture` profile, two base-resume revisions, one supporting document, and
  one archived cover letter. An ephemeral FastAPI app on loopback served the
  built web app; every non-loopback request was aborted. No persistent server
  or external submission was used.
- **Browser:** headless Chromium, device scale factor 1, light theme.
  Desktop `1440x900`; mobile `390x844`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `desktop-top`, `desktop-full`, `mobile-top`, `mobile-full` | Documents view with the first-run setup strip dismissed. |
| `before/`, `after/` | `desktop-upload-focus`, `mobile-upload-focus` | Focus state after choosing the primary `Upload document` action; focus lands on the `Document type` control with a 3px focus ring. |
| `after/` | `desktop-tools-open`, `mobile-tools-open` | Secondary compatibility settings opened on demand from the disclosure summary. |
| `after/` | `desktop-nested-evidence`, `mobile-390-nested-evidence`, `narrow-320-nested-evidence` | Expanded nested `Registered compatibility profiles, rules and evidence references` with synthetic long source paths and SHA-256 values; native disclosure markers remain visible and evidence wraps fully without ellipsis at `1440px`, `390px`, and `320px`. |
| `after/` | `mobile-390-upload-navigation`, `narrow-320-upload-navigation` | `Upload document` navigation under the actual sticky mobile top bar (`223px` in the fixture) with the Document library heading and focused `Document type` control visible below it. |

## Measured changes

- Documents section scroll height: desktop `2014px` → `1693px` (`-16.0%`),
  mobile `3480px` → `3013px` (`-13.4%`).
- Mobile Documents section horizontal overflow: `true` → `false`; document row
  actions now stay inside the column at `390px` and `320px`.
- Expanded nested compatibility profiles/rules/evidence no longer widen the
  Documents section: at `390px` and `320px` the section width stays `358px` and
  `288px` (no horizontal overflow), and the full long source URL and 64-character
  SHA-256 value remain present and wrap inside their row at `390px`, `320px`,
  and `1440px`.
- Native indicators are visible on both `File checksum` and the nested
  compatibility/evidence disclosures (`summary` computed display `list-item`).
- DOM, visual, and keyboard order now agree at `320px`, `390px`, and `1440px`:
  the primary action (`Upload document`) comes first, followed by the visible
  `Language` selector. The unscoped shared-shell `.documents-language-control`
  baseline styling is preserved for the app top bar.
- Mobile primary `Upload document` action is first in the header and meets the
  `44px` touch height; the language selector remains visible and functional.
- Secondary `Resume compatibility (MJobs' own parser)` settings are collapsed
  behind a native disclosure by default; no duplicate heading is rendered
  inside. Opening the disclosure keeps its description, evidence and controls.
- Empty `Generated application documents` heading is omitted when no generated
  revisions exist; it still renders with its provenance copy when present.
- Provenance contracts stay available: per-revision `File checksum` / SHA-256
  disclosure, original-version downloads, storage policy copy, archive scope
  labels, and compatibility evidence.
- Reduced motion: the primary action scrolls with `behavior: auto` and the
  disclosure reveal animation is removed; normal motion uses smooth scrolling
  and a `160ms` reveal.
- Upload navigation measures the actual rendered sticky shell height at click
  time (`223px` top bar + `12px` gap = `235px` scroll margin in the fixture), so
  the Document library heading starts below the sticky top bar and the focused
  control stays above the bottom navigation at `390px` and `320px`.
- Spanish locale: `select[aria-label="Idioma"]`, localized disclosure summary,
  checksum summary, storage policy, and localized compatibility content remain
  intact.
- Archive load failure warning (`Could not load the document archive` plus its
  retry action) remains visible and non-overflowing at `320px`.

## Checks

- Focused Vitest: `documents-screen`, `document-library`, `document-archive`,
  `ats-resume-compatibility`, `linkedin-profile-import` (39 tests passed).
- `npm run build` (typecheck plus Vite build) passed.
- Targeted ESLint on changed TypeScript files passed.
- Targeted isolated Chromium checks passed: `tests.browser.test_documents_layout_67`,
  `tests.browser.test_documents_locale_379`,
  `tests.browser.test_linkedin_profile_import_connected`,
  `tests.browser.test_document_archive_recovery`, `tests.browser.test_document_history`.

At `320px` the shared shell top-bar safety badge (`.persistent-safety`) extends
beyond the viewport; it is outside Documents ownership and was not changed.
