# Screenshots — #1855 Automation (Career Ledger)

All captures use only the sanitized fictional fixture (`Morgan Example`, `morgan@example.invalid`) served from a temporary copy of `H:\DEV\MJobs-campaign\design\screens\tools\fixture_data\mjobs-baseline-fixture.sqlite` on loopback (`MJOBS_OPERATION_MODE=FIXTURE`, `MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`), with all non-loopback requests aborted.

## Before (`2d933329d70057c9fcc43e17e81668d6d2da4170`)

- `before/light-desktop.png` — initial desktop (`1440×900`, light)
- `before/dark-desktop.png` — initial desktop (`1440×900`, dark)
- `before/content-light-desktop.png` — desktop after dismissing First-run setup (`1440×900`, light)
- `before/fullpage-light-desktop.png` — full-page desktop (`4,258px` tall)
- `before/light-mobile.png` — mobile (`390×844`, light)
- `before/dark-mobile.png` — mobile (`390×844`, dark)

## After (`MulattoTech/finish-1855-antigravity`)

- `after/light-desktop.png` — initial desktop (`1440×900`, light)
- `after/dark-desktop.png` — initial desktop (`1440×900`, dark)
- `after/content-light-desktop.png` — desktop after dismissing First-run setup (`1440×900`, light; all 5 runtime counts and all 6 switches above the fold)
- `after/content-dark-desktop.png` — desktop after dismissing First-run setup (`1440×900`, dark)
- `after/fullpage-light-desktop.png` — full-page desktop (`1,532px` tall — **64.0% reduction** from baseline `4,258px`)
- `after/no-profile-light-desktop.png` — no profile selected (`EmptyState`, workspace-scoped counts)
- `after/light-mobile.png` — initial mobile (`390×844`, light)
- `after/dark-mobile.png` — initial mobile (`390×844`, dark)
- `after/content-light-mobile.png` — mobile after dismissing First-run setup (`390×844`, light; zero horizontal overflow)
- `after/content-dark-mobile.png` — mobile after dismissing First-run setup (`390×844`, dark; zero horizontal overflow)

## Verified audit metrics

- Desktop `1440×900` content `scrollHeight`: `4,258px` → `1,532px` (`-64.0%`)
- Desktop/mobile horizontal overflow: `0` (`scrollWidth === innerWidth`)
- Console errors: `0` · External requests blocked: `0`
- Raw internal profile ID leaked: `false` · Contradictory `"Read-only status"` subtitle: `false`
- Legacy `.panel` containers inside `#automation`: `0` · Duplicate `#automation` IDs on Automation tab: `1`
- Keyboard `:focus-visible` ring on switch toggle (`Tab`): `solid 3px`
