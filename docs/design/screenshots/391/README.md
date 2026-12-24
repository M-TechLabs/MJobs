# #391 [MJ-REF-021] Company intelligence workspace screenshots

Before-and-after **element-crop** captures for PR #1911 (`MulattoTech/finish-391-luna`). All data is fictional (`Synthetic Workspace Systems`, `workspace-synthetic.example`, `Alex Fixture`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`)**: built from `dba1378a4` (`origin/main` before PR #1911).
- **After (`after/`)**: built from branch `MulattoTech/finish-391-luna` containing `2638dd0a2c36d5b307fccb967d2ccd06e1ad4803` (rendering unchanged in follow-up commits, which only make the browser test overflow check unconditional and add this archive + sanitized evidence JSON).

## Capture method and viewport context

- Isolated FastAPI `create_app` serving built `apps/web/dist` on loopback `http://127.0.0.1:<ephemeral>/` with an isolated temporary SQLite database (`PERSONAL` mode) and in-process synthetic first-party fetch + structured-output provider fakes. All non-loopback browser requests were aborted.
- Headless Chromium (device scale 1) using Playwright **`locator.screenshot()` element crops** (not full-viewport screenshots).
  - Desktop crops were captured while the browser viewport was `1365×1000` (light and dark themes); resulting PNGs reflect each element's rendered bounding box (`1031px` wide).
  - Mobile crops were captured while the browser viewport was `390×844` (light theme); resulting PNGs reflect each element's rendered bounding box (`318px` wide). Because the app shell uses a fixed mobile header and bottom navigation bar, tall element crops (`source-card-mobile-light.png` and `workspace-mobile-light.png`) include clipped fixed-chrome overlay artifacts stitched across the element. Horizontal overflow at `390×844` is verified separately and unconditionally in `tests/browser/test_company_intelligence_workspace_connected_391.py` (`document.documentElement.scrollWidth <= window.innerWidth + 1`).

## Files (exact PNG dimensions)

| Folder | Image | Dimensions (px) | Bytes | Capture type | Description |
|---|---|---:|---:|---|---|
| `before/` | `source-card-desktop-light.png` | `1031×2227` | 166948 | element crop (`1365×1000` viewport) | Enrolled `.company-source-card` at `dba1378a4` (light): no company intelligence workspace disclosure; legacy generated-context controls and no `employer_statement` provenance block. |
| `before/` | `source-card-desktop-dark.png` | `1031×2228` | 166879 | element crop (`1365×1000` viewport) | Same `.company-source-card` element crop at `dba1378a4` (dark). |
| `before/` | `source-card-mobile-light.png` | `318×3628` | 161815 | element crop (`390×844` viewport) | Same `.company-source-card` element crop at `dba1378a4` (light); includes clipped fixed mobile header/bottom-nav overlay artifact. |
| `after/` | `workspace-desktop-light.png` | `1031×1414` | 89248 | element crop (`1365×1000` viewport) | `CompanyIntelligenceWorkspace` region expanded (light): snapshot metadata, verified vs. unverified candidate domains, source health, relevant job fit breakdown + missing requirement, application milestone, discovery evidence, and notes snapshot. |
| `after/` | `workspace-desktop-dark.png` | `1031×1414` | 89848 | element crop (`1365×1000` viewport) | Same `CompanyIntelligenceWorkspace` element crop (dark). |
| `after/` | `workspace-mobile-light.png` | `318×1978` | 87355 | element crop (`390×844` viewport) | Same `CompanyIntelligenceWorkspace` element crop (light); includes clipped fixed mobile header/bottom-nav overlay artifact. |
| `after/` | `generated-context-desktop-light.png` | `1031×1047` | 96665 | element crop (`1365×1000` viewport) | `GeneratedCompanyContextPanel` region (light): Career Ledger buttons/chips, aligned review checkbox, and attributed `employer_statement` block labeled `(not independently verified)`. |
| `after/` | `generated-context-desktop-dark.png` | `1031×1047` | 97291 | element crop (`1365×1000` viewport) | Same `GeneratedCompanyContextPanel` element crop (dark). |

## Measured live WCAG contrast ratios (Chromium `getComputedStyle`)

Sampled from the live rendered `after/` DOM in a `1365×1000` viewport. All 12 sampled elements per theme pass WCAG 2.1 AA (`>= 4.5:1` normal text):

| Element | Light FG / BG | Light ratio | Dark FG / BG | Dark ratio |
|---|---|---:|---|---:|
| Workspace heading (`h4`, 14px) | `rgb(22,38,46)` / `rgb(242,244,243)` | 14.07:1 | `rgb(232,240,237)` / `rgb(16,28,32)` | 14.99:1 |
| Workspace body note (12px) | `rgb(79,97,104)` / `rgb(242,244,243)` | 5.86:1 | `rgb(179,195,191)` / `rgb(16,28,32)` | 9.49:1 |
| Verified chip (12px) | `rgb(20,92,78)` / `rgb(227,241,236)` | 6.76:1 | `rgb(118,208,177)` / `rgb(36,66,58)` | 5.97:1 |
| Unverified candidate chip (12px) | `rgb(122,75,0)` / `rgb(251,239,213)` | 6.50:1 | `rgb(245,200,117)` / `rgb(76,55,13)` | 7.21:1 |
| Source health chip (12px) | `rgb(79,97,104)` / `rgb(242,244,243)` | 5.86:1 | `rgb(179,195,191)` / `rgb(16,28,32)` | 9.49:1 |
| Missing requirement warning (14px) | `rgb(122,75,0)` / `rgb(242,244,243)` | 6.71:1 | `rgb(245,200,117)` / `rgb(16,28,32)` | 11.08:1 |
| Career URL link (14px) | `rgb(36,89,196)` / `rgb(242,244,243)` | 5.76:1 | `rgb(167,199,243)` / `rgb(16,28,32)` | 10.01:1 |
| Employer statement heading (14px) | `rgb(122,75,0)` / `rgb(251,239,213)` | 6.50:1 | `rgb(245,200,117)` / `rgb(76,55,13)` | 7.21:1 |
| Employer statement quote (14px) | `rgb(22,38,46)` / `rgb(251,239,213)` | 13.63:1 | `rgb(232,240,237)` / `rgb(76,55,13)` | 9.74:1 |
| Employer statement meta (14px) | `rgb(122,75,0)` / `rgb(251,239,213)` | 6.50:1 | `rgb(245,200,117)` / `rgb(76,55,13)` | 7.21:1 |
| Pending review chip (12px) | `rgb(122,75,0)` / `rgb(251,239,213)` | 6.50:1 | `rgb(245,200,117)` / `rgb(76,55,13)` | 7.21:1 |
| Generated revision heading (15px) | `rgb(22,38,46)` / `rgb(255,255,255)` | 15.55:1 | `rgb(232,240,237)` / `rgb(27,46,49)` | 12.23:1 |

## Generated-context restore follow-up (issue #391)

Before-and-after **element-crop** captures for the generated-context restore-as-new-proposal control on branch `MulattoTech/refill2-391`. All data is fictional (`Synthetic Context Employer`, `synthetic-context.example`, `Alex Fixture`); no real resume, job application, account, token, or personal data appears in any image.

- **Before (`restore-before/`)**: built from `2ae6f35d8` (`origin/main` before this slice): two approved generated revisions with no restore control.
- **After (`restore-after/`)**: built from `MulattoTech/refill2-391`: the same two approved revisions, with `Restore revision 1 as new proposal` on the older revision and copy stating that restore creates a new pending proposal from its saved source snapshot without fetching the source. The connected browser test confirms restore appends revision 3 as `PENDING` without a first-party fetch or provider call.
- Captured with the same isolated loopback FastAPI/SQLite fixture, headless Chromium element-crop method, and `1365×1000` desktop / `390×844` mobile viewports as above.

| Folder | Image | Dimensions (px) | Bytes | Capture type | Description |
|---|---|---:|---:|---|---|
| `restore-before/` | `generated-context-desktop-light.png` | `1031×1407` | 128186 | element crop (`1365×1000` viewport) | `GeneratedCompanyContextPanel` at `2ae6f35d8` (light): two approved revisions, no restore action. |
| `restore-before/` | `generated-context-desktop-dark.png` | `1031×1407` | 129089 | element crop (`1365×1000` viewport) | Same panel crop (dark). |
| `restore-before/` | `generated-context-mobile-light.png` | `318×2179` | 120785 | element crop (`390×844` viewport) | Same panel crop (light); includes clipped fixed mobile chrome overlay artifact. |
| `restore-after/` | `generated-context-desktop-light.png` | `1031×1455` | 134821 | element crop (`1365×1000` viewport) | Same state at `MulattoTech/refill2-391` (light): older revision shows `Restore revision 1 as new proposal`; intro explains restore creates a new pending proposal from the saved snapshot without fetching. |
| `restore-after/` | `generated-context-desktop-dark.png` | `1031×1455` | 135717 | element crop (`1365×1000` viewport) | Same panel crop (dark). |
| `restore-after/` | `generated-context-mobile-light.png` | `318×2296` | 125600 | element crop (`390×844` viewport) | Same panel crop (light); includes clipped fixed mobile chrome overlay artifact. |
