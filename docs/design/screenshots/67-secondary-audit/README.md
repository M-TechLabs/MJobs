# Secondary-route evidence — exact `cc616f5a` deferred setup

Tracked primary captures for the shipped secondary routes **Profile, Pipeline,
Analytics and Activity** at exact redesign-only candidate
`cc616f5a4b1654774a175e641bd7db53af648db0` (tree
`fdd9d2196d28efdcccc53f22ed36b47bcdf2beab`, web tree
`8128e7bcdce33e1b8d13ddde867319539076ad1a`). This is a docs-only preservation
from the authorized local synthetic report; no capture rerun, product/docs
history edit, runtime claim or acceptance promotion was performed.

- **Authorized source root:** `H:/MJobs-Local/reports/ui67-secondary-cc616f5a-20261226`
  (only source used; no old external evidence folders).
- **Source capture time (UTC):** `2026-12-26T11:50:36.299053+00:00`.
- **Source provenance hashes:** source `manifest.json` 435,359 bytes SHA-256
  `5084a16e56901c936bd1334a6e38bd5bdeb2572104498ffd419d3178810bef8e`;
  source `README.md` 14,322 bytes SHA-256
  `bb97d430d4b619425989aed716fcec8c07fa72dcb61da3f4ff08fc30fd267752`;
  source `capture_harness.py` 82,339 bytes SHA-256
  `746ac9d00bb494a9bd190cc46f3053b81c081e5b03a0371d96e941c91870bb31`.
- **Bound manifest:** [manifest.json](manifest.json) binds every source file,
  all 30 source captures and all 16 tracked copies with exact bytes and
  SHA-256 values (all 30 source capture hashes and 16 tracked copy hashes
  verified).
- **Capture environment (source report):** Node `v24.18.1` offline
  `npm ci`/build at exact `cc616f5a` (`dist/index.html` SHA-256
  `6790c6429a0cbf4ad4a952d13f17c9fafb5cb726e22167789151e332509a6fd5`);
  pinned worktree-local Python `3.12.10` / Playwright `1.63.0` / Chromium
  `153.0.8010.12`; FIXTURE synthetic SQLite loopback.
- **Counts:** **30 source captures** (Profile 7, Pipeline 8, Analytics 7,
  Activity 8) → **16 tracked byte-identical primary copies** (4 per route:
  390×844 / 1440×900 × light/dark). The 14 keyboard/control/scrolled source
  captures are not copied; all 30 source hashes remain bound in `manifest.json`.

## Scope, setup and caveats

- These captures are **exact `cc616f5a` deferred-setup captures only**:
  `localStorage['mjobs-first-run-wizard-hidden:fixture']='1'`, setup strip
  absent, “Resume first-run setup (n/10)” control visible. They are **not**
  exact `b99836c1` captures or runtime and do not claim protected-main
  runtime; no 320px or setup-state captures were taken (that setup fix is
  owned elsewhere).
- Only directly relevant older tracked references (`docs/design/screenshots/1851`,
  `1850`, `1848`, `1856` READMEs at the base tree) were read as prior redesign
  context; those older captures are earlier-revision references, not
  exact-candidate proof.
- Profile, Pipeline and Analytics used the real isolated loopback FIXTURE app
  with synthetic SQLite. Activity panel GETs used deterministic fictional
  localhost JSON plus a controlled local `GET /profiles/fixture/operations/progress/events`
  abort so the component fell back to the fulfilled progress GET; that is the
  only console entry (`Failed to load resource: net::ERR_FAILED`) and the only
  aborted local request. All routes used deterministic synthetic degraded
  `/readiness` JSON (`3 unavailable`: queue/worker/scheduler), **not** a real
  local-service health claim.
- Source checks recorded: 30/30 captures pass route/state/overflow/keyboard/
  safety checks, 0px document and owned horizontal overflow, 0 external or
  non-GET requests, 0 page/HTTP errors, unchanged SQLite fixture hashes and
  row counts, visible persistent `Manual review only / External submission OFF`,
  and real keyboard Tab/Enter entry with `main#main-content` focus.
- Limits: local synthetic preview evidence only; no full suite, screen reader,
  physical device, 200% zoom, final Impeccable/WCAG acceptance, release, merge,
  publication or promotion. Existing open keyboard-focus, M10, Jobs or setup
  findings were not re-tested, closed or promoted; no GUI, Docker or provider
  call was used. No changes were made to parent docs references or any pending
  composition; the only other edit is an additive pointer in
  [ui-audit.md](../../ui-audit.md).

## Tracked copies (16 of 30 verified source captures)

All 16 copies are byte-identical to their authorized source files (matching
bytes and SHA-256, 16 unique hashes). Full source and tracked hashes, roles,
viewport/theme metadata and non-copied source inventory are in
[manifest.json](manifest.json).

| Route / viewport / theme | Tracked capture | Source capture |
|---|---|---|
| Profile 1440×900 light | [captures/profile-1440-light.png](captures/profile-1440-light.png) | `profile/profile-primary-1440-light.png` |
| Profile 1440×900 dark | [captures/profile-1440-dark.png](captures/profile-1440-dark.png) | `profile/profile-primary-1440-dark.png` |
| Profile 390×844 light | [captures/profile-390-light.png](captures/profile-390-light.png) | `profile/profile-primary-390-light.png` |
| Profile 390×844 dark | [captures/profile-390-dark.png](captures/profile-390-dark.png) | `profile/profile-primary-390-dark.png` |
| Pipeline 1440×900 light | [captures/pipeline-1440-light.png](captures/pipeline-1440-light.png) | `pipeline/pipeline-primary-1440-light.png` |
| Pipeline 1440×900 dark | [captures/pipeline-1440-dark.png](captures/pipeline-1440-dark.png) | `pipeline/pipeline-primary-1440-dark.png` |
| Pipeline 390×844 light | [captures/pipeline-390-light.png](captures/pipeline-390-light.png) | `pipeline/pipeline-primary-390-light.png` |
| Pipeline 390×844 dark | [captures/pipeline-390-dark.png](captures/pipeline-390-dark.png) | `pipeline/pipeline-primary-390-dark.png` |
| Analytics 1440×900 light | [captures/analytics-1440-light.png](captures/analytics-1440-light.png) | `analytics/analytics-primary-1440-light.png` |
| Analytics 1440×900 dark | [captures/analytics-1440-dark.png](captures/analytics-1440-dark.png) | `analytics/analytics-primary-1440-dark.png` |
| Analytics 390×844 light | [captures/analytics-390-light.png](captures/analytics-390-light.png) | `analytics/analytics-primary-390-light.png` |
| Analytics 390×844 dark | [captures/analytics-390-dark.png](captures/analytics-390-dark.png) | `analytics/analytics-primary-390-dark.png` |
| Activity 1440×900 light | [captures/activity-1440-light.png](captures/activity-1440-light.png) | `activity/activity-primary-1440-light.png` |
| Activity 1440×900 dark | [captures/activity-1440-dark.png](captures/activity-1440-dark.png) | `activity/activity-primary-1440-dark.png` |
| Activity 390×844 light | [captures/activity-390-light.png](captures/activity-390-light.png) | `activity/activity-primary-390-light.png` |
| Activity 390×844 dark | [captures/activity-390-dark.png](captures/activity-390-dark.png) | `activity/activity-primary-390-dark.png` |

## Validation

- 30/30 source PNG sizes and SHA-256 values verified against the source
  manifest before copying; 16/16 tracked copies match source bytes/SHA-256;
  16 copy hashes are unique; 14 non-tracked source captures are listed with
  hashes in `manifest.json`.
- Relative README manifest/capture links and the additive `ui-audit.md` link
  resolve; only `docs/design/screenshots/67-secondary-audit/` and the additive
  pointer in `docs/design/ui-audit.md` differ from base
  `f2b39c76f1f4d4d7eb5a648d309e3fbb511c6ae2`; `git diff --check` passes and
  no product, test or historical docs paths changed.
