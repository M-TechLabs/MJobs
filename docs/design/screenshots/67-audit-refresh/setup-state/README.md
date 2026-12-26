# Fresh mounted setup, More and degraded-service captures (ctx_f55f22ec3854)

Representative sanitized captures from the authorized fresh synthetic mounted
app run by dispatch `ctx_f55f22ec3854` on exactly `base 4657d5ec`:

- **Exact preview HEAD:** `4657d5ec95800969523dab88a7f5960cb463bb0a`
- **Exact preview tree:** `606457eca21748e836be9f72447443fbbc536a55`
- **Web tree at candidate:** `a27617b15f1330219aeba64ca3e73b7294ce3162`
- **Source evidence:** `H:/DEV/Orca/workspaces/MJobs/ui67-setup-state-evidence/outputs/ui67-setup-state-evidence-4657d5ec`
- **Verbatim source summary:** [source-summary.md](source-summary.md)
  (source SHA-256 matches tracked copy); **full hashes/provenance:** [manifest.json](manifest.json)
- **Source worker checks:** 55 real mounted-app PNGs, 0 issues, exact
  head/tree, tracked tree clean before/after, no app/docs/source edits;
  pinned `npm --prefix apps/web ci --no-audit --no-fund` (232 packages, exit
  0) and `npm --prefix apps/web run build` (typecheck + Vite build, exit 0),
  built assets `index-DGbi0Q2c.js` SHA-256
  `04128ebae69e0c9a463dc1d84d923b4663e3a51b3b40c343b3269196eaaaefad`
  and `index-DZda8VuT.css` SHA-256
  `c31282b866f4f283949ff2bca0dab6083cd1b4e797e1ba5f8f51e7b892123378`.

**Base note:** every capture here is on exact preview `4657d5ec`; later
focus-clearance and M10 graph patches/branches are **not** included, and this
refresh changes only `docs/design/` documentation/evidence.

## What was captured and verified

The source run used the actual mounted built app served by a loopback FastAPI
app (no mockup HTML/file:// source), headless Chromium `161.0.8219.4` via
Playwright `1.66.1`, device scale 1, reduced-motion reduce, 320/390/1440 in
light/dark where applicable. All 55 captures passed: all requests same
loopback origin, all browser requests read-only (0 non-GET), all three
fixture SQLite files byte-identical before/after with unchanged table counts,
0 page errors, 0 horizontal overflow, and persistent
`Manual review only / External submission OFF` visible in every capture.

- **Setup-zero:** Dashboard and Jobs at 320×800, 390×844, 1440×900 light/dark
  (12 source images); mounted `Setup 0/10`, `Next: Create profile`.
- **Expanded setup:** real mounted disclosure opened; 10 steps, safety
  disclosure and inline actions at 320/390/1440 light/dark viewport plus
  320/390/1440 light full-page images. Playwright full-page captures include
  the fixed bottom navigation at its original viewport seam (artifact; use
  viewport captures for fixed-overlay layout judgment).
- **More sheet:** Dashboard sheet open and More-active Sources after real
  dialog navigation at 320/390 light/dark (8 source images). Actual mounted
  More exposes **18 visible destination buttons** with `Current page` marker
  and active `More · Sources` trigger; `Settings` maps to the AI Settings
  surface alias, so no separate 19th `AI Settings` button exists. More is
  mobile-only; desktop 1440 uses the sidebar/Workspace tools surface.
- **Setup-blocked:** pending unapproved extracted fact with synthetic resume
  at 320/390/1440 light/dark collapsed and expanded (10 source images).
  Actual mounted completion count is **3/10** with
  `Next: Review extracted facts` and step 3 `Needs attention` (create
  profile, upload resume and the stored default application route preference
  count as complete) — **not** the historical mockup's illustrative `1/10`
  value.
- **Local services degraded (real 503):** an isolated loopback API with
  intentionally unreachable Redis/workers returned a **real HTTP 503 from
  `/readiness`**; Dashboard 320/390/1440 light/dark and Jobs 320 light,
  390 light/dark, 1440 light (10 source images). Desktop shows topbar and
  sidebar statuses; on mobile the mounted app hides the topbar
  `.service-state`, so the real Appearance and service status utilities
  disclosure is opened to reveal `Local services degraded`.
- **Local services unavailable/blocked (browser-aborted, simulated):** same
  mounted app with **only the local `/readiness` request aborted in the
  browser route** and labeled simulated (not a real service shutdown):
  Dashboard 320 light, 390 light/dark, 1440 light and Jobs 390 light, 1440
  light (6 source images).

## Representative tracked captures (11 of 55 verified source captures)

All 11 tracked copies matched their source SHA-256; all 11 representative
source captures were visually inspected and selected tracked copies were
re-inspected byte-identically. All 55 source captures were hash-verified
against the source manifest (55/55). The remaining 44 source images remain in
the authorized `ctx_f55f22ec3854` output folder and their full names/hashes
are in its source manifest/provenance recorded in [manifest.json](manifest.json).

| Capture | Viewport / theme | Purpose |
|---|---|---|
| [dashboard-setup-zero-390-light.png](dashboard-setup-zero-390-light.png) | 390×844 light | Mounted setup `0/10`, `Next: Create profile`, no profile |
| [jobs-setup-zero-1440-dark.png](jobs-setup-zero-1440-dark.png) | 1440×900 dark | Jobs setup `0/10` at exact base |
| [dashboard-setup-expanded-fullpage-390-light.png](dashboard-setup-expanded-fullpage-390-light.png) | 390×4046 light full-page | All 10 setup steps opened by real disclosure (fixed-nav seam artifact noted) |
| [dashboard-setup-blocked-390-light.png](dashboard-setup-blocked-390-light.png) | 390×844 light | Mounted blocked state shows actual **3/10**, `Next: Review extracted facts` |
| [dashboard-setup-blocked-expanded-390-dark.png](dashboard-setup-blocked-expanded-390-dark.png) | 390×844 dark | Blocked expanded: steps 1–2 complete, step 3 `Needs attention` |
| [dashboard-more-sheet-390-light.png](dashboard-more-sheet-390-light.png) | 390×844 light | Real More sheet with `Current page` Dashboard marker |
| [dashboard-more-active-sources-390-light.png](dashboard-more-active-sources-390-light.png) | 390×844 light | More sheet with `Current page` Sources marker (18 visible destinations; Settings alias) |
| [dashboard-local-services-degraded-1440-light.png](dashboard-local-services-degraded-1440-light.png) | 1440×900 light | Real 503 `/readiness`; desktop topbar + sidebar `Local services degraded` |
| [dashboard-local-services-degraded-320-light.png](dashboard-local-services-degraded-320-light.png) | 320×800 light | Real 503; mobile disclosure open shows `Local services degraded` |
| [dashboard-local-services-unavailable-390-dark.png](dashboard-local-services-unavailable-390-dark.png) | 390×844 dark | Browser-aborted `/readiness` (simulated); mobile disclosure open shows `Local services unavailable` |
| [jobs-local-services-degraded-1440-light.png](jobs-local-services-degraded-1440-light.png) | 1440×900 light | Jobs route with real 503 degraded status |

Visual inspection notes: setup-zero shows `Setup 0/10` collapsed; expanded
full-page shows all ten numbered steps, inline actions and safety callout;
blocked collapsed shows `Setup 3/10` with `Next: Review extracted facts` and
the expanded dark capture shows step 3 `Needs attention`; More captures show
the dialog and current-page markers; degraded/unavailable captures show
desktop status/chips or the mobile disclosure-open status, with persistent
safety text visible. All data is fictional fixture data (`.example.test`).

## Limits and non-claims

- Headless Chromium mounted loopback captures only; no real device, touch,
  screen reader, or full WCAG/Impeccable audit.
- Degraded is a real loopback 503 `/readiness` with unreachable Redis/workers;
  unavailable/blocked is simulated by aborting only the local `/readiness`
  request in the browser route and is labeled simulated.
- Setup-blocked mounted count is **3/10** (not the historical mockup's
  illustrative `1/10`); mobile topbar hides `.service-state` until the real
  Appearance/service disclosure opens; More sheet is mobile-only and shows 18
  visible destinations with Settings as the AI Settings alias; full-page
  expanded captures contain the fixed bottom nav at the viewport seam.
- Prior populated/empty/no-profile Dashboard/Jobs captures and M10 graph
  captures were intentionally not repeated; no publication, PR, commit,
  merge, deployment, acceptance closure, or new focus/graph patch is claimed.
