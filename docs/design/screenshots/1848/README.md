# #1848 Analytics (Career Ledger) screenshots

Before and after captures for the Analytics screen redesign (#1848), built on top of the merged Career Ledger design system (#1808 / PR #1829) and Dashboard conventions (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `Harborlight Systems`, `Example Systems Inc.`, `Fieldnote Studio`, `Cedar Labs`, `Juniper & Co`, `Northstar Metrics`, `Brightline Works`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1848\before`), 256-colour quantized PNG copies.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated loopback-only FastAPI app against a temporary copy of `mjobs-baseline-fixture.sqlite` (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). All non-loopback network requests were blocked.

## Verification summary

- **Horizontal overflow:** desktop `1440×900` `0px`; mobile `390×844` `0px` (baseline mobile overflow was `433px` / `+43px` from raw `<table>` lacking `.table-scroll`).
- **Page height (desktop):** baseline `5351px` → redesigned `3990px` (expanded setup) / `2554px` (setup dismissed).
- **WCAG 2.1 AA contrast:** `0` failures across all 8 views (lowest ratio: light `4.74:1`, dark `7.18:1`).
- **Heading outline & keyboard:** single `<h1>` per page, skip link present (`skipLink: true`), `tabIndex={0}` keyboard-scrollable `.table-scroll` wrappers, `0` console/page errors, `0` external requests.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop` | Main Analytics view after dismissing setup (`Set up later`). |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile`, `attribution-light-desktop` | Dark desktop, mobile content views confirming zero overflow at 390×844, and scrolled Source attribution / Salary distribution detail. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs to keep the folder compact.
