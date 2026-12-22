# #391 [MJ-REF-021] Company intelligence workspace screenshots

Before-and-after captures for PR #1911 (`MulattoTech/finish-391-luna`). All data is fictional (`Synthetic Workspace Systems`, `workspace-synthetic.example`, `Alex Fixture`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`)**: built from `dba1378a4` (`origin/main` before PR #1911).
- **After (`after/`)**: built from branch `MulattoTech/finish-391-luna` containing `2638dd0a2c36d5b307fccb967d2ccd06e1ad4803` (rendering unchanged in the follow-up audit-fix commit; only the browser test overflow guard, screenshot archive, and sanitized evidence JSON were added).

## Capture environment

- Isolated FastAPI `create_app` serving built `apps/web/dist` on loopback `http://127.0.0.1:<ephemeral>/` with an isolated temporary SQLite database (`PERSONAL` mode) and in-process synthetic first-party fetch + structured-output provider fakes.
- All non-loopback browser requests were aborted.
- Headless Chromium (device scale 1). Desktop: `1365×1000` (light and dark themes). Mobile: `390×844` (light theme; `scrollWidth <= innerWidth + 1` verified unconditionally in `tests/browser/test_company_intelligence_workspace_connected_391.py`).

## Files

| Folder | Image | Description |
|---|---|---|
| `before/` | `source-card-desktop-light.png` | Enrolled company source card at `dba1378a4` (1365×1000, light): no company intelligence workspace disclosure; legacy generated-context controls and no `employer_statement` provenance block. |
| `before/` | `source-card-desktop-dark.png` | Same card at `dba1378a4` (1365×1000, dark). |
| `before/` | `source-card-mobile-light.png` | Same card at `dba1378a4` (390×844, light). |
| `after/` | `workspace-desktop-light.png` | New read-only `CompanyIntelligenceWorkspace` panel expanded (1365×1000, light): snapshot metadata, verified vs. unverified candidate domains, source health, relevant job fit breakdown + missing requirement, application milestone, discovery evidence, and notes snapshot. |
| `after/` | `workspace-desktop-dark.png` | Same workspace panel (1365×1000, dark). |
| `after/` | `workspace-mobile-light.png` | Same workspace panel (390×844, light; zero horizontal overflow). |
| `after/` | `generated-context-desktop-light.png` | Upgraded `GeneratedCompanyContextPanel` (1365×1000, light): Career Ledger buttons/chips, aligned review checkbox, and attributed `employer_statement` block labeled `(not independently verified)`. |
| `after/` | `generated-context-desktop-dark.png` | Same generated-context panel (1365×1000, dark). |

## Measured live WCAG contrast ratios (Chromium `getComputedStyle`)

All measured elements pass WCAG 2.1 AA (`>= 4.5:1` normal text):

| Element | Light FG / BG | Light ratio | Dark FG / BG | Dark ratio |
|---|---|---|---|---|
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
