# #101 [MJ-REQ-100] Company-identity cover-letter UI screenshots

Before-and-after element-crop captures for PR #1924 (`codex/mj-req-100-company-name-confirm-20261223`). All data is fictional (`Example Systems Inc.`, `Example Public Employer`, `Synthetic Context Employer`, `Alex Fixture`). No real resume, application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`)**: `apps/web` built from `8908707e2d463174d47d6b23b78abc2804941170` (PR merge base on `main`).
- **After (`after/`)**: `apps/web` built from `fcc5fd29aaed82b8090ee1a80dc3d2a4ca778e9b` (PR head).

Both builds were served against identical synthetic fixture API states on an isolated loopback FastAPI app (`create_app` + temporary SQLite databases, `FIXTURE` and `PERSONAL` modes). No CSS or design-token changes are in this PR.

## Capture method and viewport context

- Headless Chromium (device scale 1, light theme, `headless=True`) using Playwright element screenshots (`locator.screenshot()`).
- Desktop captures: `1365×1000` viewport. Mobile captures: `390×844` viewport.
- Local URL: ephemeral loopback origin `http://127.0.0.1:<port>/` for each owned server (not `:18801`); all servers were stopped after capture.
- All non-loopback browser requests were aborted; the capture reported zero external requests and zero page errors.
- No real browser window or GUI was opened. Screenshots contain only synthetic fixture data.

## States captured

| Folder | Image | Dimensions (px) | Bytes | Description |
|---|---|---:|---:|---|
| `before/` | `cover-letter-review-omitted-desktop.png` | 478×455 | 30611 | Existing-application cover-letter review for an unverified company prepared resume-only: base UI still shows style/length selectors and Preview button with no explanation. |
| `before/` | `cover-letter-review-omitted-mobile.png` | 324×679 | 34371 | Same state at `390×844` (fixed mobile chrome overlay artifact). |
| `after/` | `cover-letter-review-omitted-desktop.png` | 478×455 | 29944 | Same state at PR head: shows "No cover letter was prepared for this application" and the company-domain identity reason; hides style/length and Preview controls. |
| `after/` | `cover-letter-review-omitted-mobile.png` | 324×555 | 27198 | Same state at `390×844`. |
| `before/` | `generated-context-unsupported-desktop.png` | 1031×848 | 82163 | Pending generated company-context revision whose claims are unsupported by its source snapshot: base UI shows normal pending review with enabled `Approve generated context` after acknowledgement. |
| `before/` | `generated-context-unsupported-mobile.png` | 318×1303 | 75872 | Same state at `390×844` (fixed mobile chrome overlay artifact). |
| `after/` | `generated-context-unsupported-desktop.png` | 1031×910 | 88791 | Same state at PR head: shows "This summary did not pass the source check, so it cannot be approved and is left out of cover letters." and disables `Approve generated context` even after acknowledgement. |
| `after/` | `generated-context-unsupported-mobile.png` | 318×1411 | 80667 | Same state at `390×844` (fixed mobile chrome overlay artifact). |
| `before/` | `company-discovery-request-copy-desktop.png` | 1031×705 | 47836 | Company discovery request review form: base copy ("This confirms the exact website above as a user-confirmed identity. Discovery can enroll a supported public job board for recurring collection; pause it in Sources. It is not independent verification. No application will be submitted."). |
| `before/` | `company-discovery-request-copy-mobile.png` | 358×921 | 44486 | Same state at `390×844` (fixed mobile chrome overlay artifact). |
| `after/` | `company-discovery-request-copy-desktop.png` | 1031×705 | 49490 | Same state at PR head: copy now explicitly requires the website to belong to the exact company name shown as a user-confirmed identity, not independent verification. |
| `after/` | `company-discovery-request-copy-mobile.png` | 358×946 | 45351 | Same state at `390×844` (fixed mobile chrome overlay artifact). |

Mobile element crops include clipped fixed-header/bottom-navigation overlay artifacts where the captured element crosses the fixed mobile chrome; this is the same documented capture behavior as `docs/design/screenshots/391/README.md`. The desktop crops show the full affected regions without that overlay.
