# Fresh synthetic setup-state evidence on exact preview base 4657d5ec

Generated from the actual mounted built app only on the exact reviewed preview base:

- Base HEAD: `4657d5ec95800969523dab88a7f5960cb463bb0a`
- Base tree: `606457eca21748e836be9f72447443fbbc536a55`
- Tracked tree clean before/after: `True`; `git diff --check` clean; no app/docs/source edits.
- Runtime: Windows Python 3.12.10; Playwright 1.66.1; headless Chromium 161.0.8219.4; device scale 1; reduced motion reduce; Node v27.0.0-alpha.0.0.0; npm 12.2.3.
- Build provenance: pinned `npm --prefix apps/web ci --no-audit --no-fund` (232 packages, exit 0) and `npm --prefix apps/web run build` (typecheck + Vite build, exit 0), logs in `npm-ci.log` / `npm-build.log`. Served assets: `index-DGbi0Q2c.js` SHA-256 `04128ebae69e0c9a463dc1d84d923b4663e3a51b3b40c343b3269196eaaaefad`, `index-DZda8VuT.css` SHA-256 `c31282b866f4f283949ff2bca0dab6083cd1b4e797e1ba5f8f51e7b892123378`.

## Real captures

**55 real PNG captures** under `screenshots/` (total ~3475 KiB), with full dimensions, byte sizes, SHA-256 hashes, DOM/state observations, request logs and checks in `provenance.json` and the compact `manifest.json`.

- Setup-zero: Dashboard and Jobs at 320x800, 390x844, 1440x900 in light and dark (12 images).
- Expanded setup disclosure: Dashboard 320/390/1440 light+dark viewport captures plus 320/390/1440 light full-page captures (9 images, 10 steps, safety disclosure, opened by clicking the real mounted disclosure).
- More sheet: Dashboard sheet open and More-active Sources after real sheet navigation, 320x800 and 390x844 in light and dark (8 images; 18 visible destination items, Current page marker and active More trigger verified).
- Setup-blocked: pending unapproved extracted fact with synthetic resume, Dashboard 320/390/1440 light+dark collapsed and expanded 320/390/1440 light + 390 dark (10 images; actual mounted count 3/10, Next: Review extracted facts, step 3 Needs attention).
- Local services degraded: real isolated loopback API returning 503 /readiness with unreachable Redis/workers; Dashboard 320/390/1440 light+dark and Jobs at 320 light, 390 light+dark, 1440 light (10 images). Desktop shows topbar + sidebar status; mobile captures open the real Appearance and service status disclosure to reveal the status.
- Local services unavailable/blocked: same mounted app with only the local /readiness request aborted in the browser route (labeled simulated); Dashboard 320 light, 390 light+dark, 1440 light and Jobs 390 light, 1440 light (6 images).

Representative real files:
- `screenshots/dashboard-setup-zero-390-light.png`
- `screenshots/dashboard-setup-expanded-fullpage-390-light.png`
- `screenshots/dashboard-more-sheet-390-light.png` and `screenshots/dashboard-more-active-sources-390-light.png`
- `screenshots/dashboard-setup-blocked-expanded-390-dark.png`
- `screenshots/dashboard-local-services-degraded-1440-light.png`
- `screenshots/dashboard-local-services-unavailable-390-dark.png`
- `screenshots/jobs-local-services-degraded-1440-light.png`

## Executed verification

- All captures loaded the mounted loopback FastAPI app serving built `apps/web/dist` assets; no mockup HTML or file:// source was used.
- `checks` in `provenance.json`: exact head/tree true; tracked tree clean after; all files hashed; all PNG dimensions recorded; all requests same loopback origin; all browser requests read-only (0 POST/PUT/PATCH/DELETE); all three fixture SQLite files byte-identical before/after and table counts unchanged; 0 page errors; persistent Manual review only / External submission OFF visible in every capture; built JS/CSS assets loaded from the mounted origin.
- 0 horizontal overflow across all captures (320/390/1440 and expanded full-page).
- Observed More sheet behavior on the actual mounted app: 18 visible destination buttons with `Current page` marker and active `More · Sources` trigger after real dialog navigation; `Settings` maps to the AI Settings surface and `AI Settings` is not a separate button (the documented alias), so no separate 19th button exists.
- Fixtures: fresh empty fictional workspace; blocked synthetic profile with one pending claim + uploaded synthetic resume; degraded populated minimal profile with two fictional jobs (Cedar Labs / Brightline Works). All fictional `.example.test`/`example.test` data only; no external requests.
- No edits to app/docs, no commit/push/PR/publication, no prior populated/empty/no-profile Dashboard/Jobs matrix or M10 graph recapture.

## Residual gaps and limits

- Headless Chromium mounted loopback captures only; no real device, touch, screen reader or full WCAG/Impeccable audit.
- Local-service degraded state uses an isolated loopback API with intentionally unreachable Redis/workers (real 503 /readiness); the unavailable/blocked state is simulated by aborting the local /readiness request in the browser route and is labeled as such.
- Setup-blocked state uses actual mounted setup rules with one unverified/unapproved pending fact and one uploaded synthetic resume; mounted completion count is 3/10 with Next: Review extracted facts (create profile, upload resume and the stored default application route preference count as complete), not the historical mockup's illustrative 1/10 value.
- On mobile widths the mounted app hides the topbar .service-state status; local-service status is disclosed by opening the real Appearance and service status utilities disclosure (captured open for mobile degraded/unavailable evidence), while desktop shows it in the topbar and sidebar.
- More sheet is mobile-only (320/390 here); desktop 1440 has the persistent sidebar/Workspace tools surface rather than the More dialog.
- Expanded setup tall content is captured at viewport top plus selected full-page images; not every theme/width has a full-page image.
- Prior populated/empty/no-profile Dashboard/Jobs captures and M10 graph captures were intentionally not repeated; no publication, PR, commit, merge, deployment or acceptance closure is claimed.

Full-page captures include Playwright's fixed bottom navigation at its original viewport edge; use viewport captures for layout judgment. More sheet is mobile-only (320/390); desktop 1440 uses the sidebar/Workspace tools surface. Local-service unavailable/blocked is a browser-level abort of the local /readiness request, not a real service shutdown. No final Impeccable, screen-reader, WCAG, deployment or acceptance closure is claimed.
