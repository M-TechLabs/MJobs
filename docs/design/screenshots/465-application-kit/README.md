# #465 [MJ-REF-054] Application Kit prepare/review/download screenshots

Element and viewport captures of the mounted **Application kit** review panel
for `M-TechLabs/MJobs` issue #465. All data is fictional (`Synthetic Kit
Applicant`, `Synthetic Kit Systems`, `Synthetic Kit Review Engineer`); no real
resume, application, answer, account, token or personal data appears in any
image or manifest.

## Source and capture method

- Captured from this branch (`origin/main` `5da895f51` merged with the queued
  PR #2052 head `b0febeb62`, which carries PR #2004) while adding
  `tests/browser/test_application_kit_manifest_465.py`.
- Isolated FastAPI `create_app` serving the locally built `apps/web/dist` on a
  loopback `http://127.0.0.1:<ephemeral>/` socket with an isolated temporary
  SQLite database (`FIXTURE` mode). All non-loopback browser requests were
  aborted; the run recorded zero external requests and zero page errors.
- Headless Chromium (Playwright, device scale 1). Desktop images are
  `locator.screenshot()` element crops of `region "Application kit review"` at
  a `1440×900` viewport. Mobile images are `390×1100` viewport screenshots
  scrolled so the whole review panel sits below the fixed mobile header; they
  show the fixed header, the panel and the bottom navigation.
- Regenerate with:

  ```powershell
  $env:MJOBS_465_SCREENSHOT_DIR = (Join-Path (Get-Location) 'docs/design/screenshots/465-application-kit')
  python -m pytest -q tests/browser/test_application_kit_manifest_465.py
  ```

  Without `MJOBS_465_SCREENSHOT_DIR` set, the test writes no files.

## Files (exact PNG dimensions)

| Image | Dimensions (px) | Bytes | Capture | Description |
|---|---|---:|---|---|
| `before-prepare-light-desktop.png` | `514×182` | 9768 | element crop | Before first prepare: review-only copy and enabled **Prepare kit for review** button; no saved version yet. |
| `after-prepare-v1-light-desktop.png` | `514×600` | 41072 | element crop | After one-click prepare: `Saved kit version 1`, tailored resume `Needs your review` with `Pending fact approval`, cover letter `Ready for your review`, draft answers `Unsupported artifact` + `Sensitive answer review required` + `Sensitive answer — review required (kit-465-answers#1)`, follow-up `Not prepared yet (missing)`, explicit non-submission wording and **Download kit manifest** button. |
| `after-prepare-v1-dark-desktop.png` | `514×600` | 41743 | element crop | Same prepared version 1 review state in dark theme. |
| `after-prepare-v1-light-mobile.png` | `390×1100` | 57450 | viewport screenshot | Prepared version 1 review panel in the mobile layout (light). |
| `after-prepare-v1-dark-mobile.png` | `390×1100` | 58367 | viewport screenshot | Prepared version 1 review panel in the mobile layout (dark). |
| `after-prepare-v2-light-desktop.png` | `514×645` | 43992 | element crop | After the job title changed and Prepare was clicked again: `Saved kit version 2` with `Stale profile or job input` on prior artifacts; version 1 remains readable and immutable. |

## What the same Chromium test asserts

- One click on **Prepare kit for review** sends exactly one `POST
  /profiles/fixture/applications/kit-465-app/application-kit-manifest`, returns
  `200`, and renders `Saved kit version 1` with
  `mode: PREPARATION_ONLY`, `submission_authorized: false`,
  `send_authorized: false`.
- Review states are surfaced: `pending_fact` on the tailored resume,
  `ready` on the cover letter, `sensitive_review` + `unsupported` on the
  reviewed answer export, and `missing` on the follow-up draft.
- **Download kit manifest** produces `application-kit-manifest-v1.json` whose
  parsed content equals the persisted `POST` response exactly, then
  `application-kit-manifest-v2.json` after the second version. Sensitive answer
  text, the raw sensitive question, and unapproved fact text canaries never
  appear in the rendered panel, the downloaded JSON, or the stored manifest
  rows.
- Repeating Prepare without input changes reuses version 1 (same manifest ID
  and `created_at`, one persisted row, one audit event). Changing the job
  snapshot appends immutable version 2 (new manifest ID and job fingerprint,
  `stale` artifact states); `/application-kit-manifests/1`, `/2` and `/latest`
  return the exact matching versions.
- Submission gates are exercised: no `submit`/`send`/`apply` control exists in
  the panel, no such request is made, the only non-GET write is the kit
  prepare `POST` (three times: v1, idempotent retry, v2), application state
  stays `PREPARED`, `submitted_at` stays null, and no document is generated.

## Scope and limitations

- This browser test runs against local SQLite in `FIXTURE` mode with a headless
  Chromium loopback server; it does not exercise PostgreSQL/Redis runtime lock
  semantics, hosted CI, live providers, or external application submission
  (which remains OFF).
- Screenshots are evidence of the local rendered review panel and states only;
  canonical acceptance matrices and issue closure state were not changed by
  this capture.
