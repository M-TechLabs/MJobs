# Item 67 Profile management screenshots

Synthetic fictional fixture only (`Morgan Example` / `morgan@example.invalid`). No real data, accounts, resumes, contacts, or credentials appear.

## Revisions

- Baseline (`before/`): `02cfbbf46e6c8a5c927a4c238925e55d6155051b`, fresh `origin/main` before the Item 67 Profile management layout changes.
- Review head (`after/`): `b5bfaa8699624bc85b0dc56462ab7507f05174f2`, including the mobile NO-GO correction after `82dcadcea28b185080c326cce912e21d81e5e0cd`.
- Docs-only evidence branch; no source changes.

## Captures

Headless Chromium, device scale 1, loopback-only isolated app against a temporary synthetic SQLite fixture; every non-loopback request aborted; zero page errors and zero horizontal overflow.

| View | Baseline `before/` | Review head `after/` |
|---|---|---|
| 1440x900 light | `before/light-desktop.png` | `after/light-desktop.png` |
| 1440x900 dark | `before/dark-desktop.png` | `after/dark-desktop.png` |
| 390x844 light | `before/light-mobile.png` | `after/light-mobile.png` |
| 390x844 dark | `before/dark-mobile.png` | `after/dark-mobile.png` |

## Validated results at review head

- Mobile 390x844 light and dark: all six Profile section nav buttons pass real `elementFromPoint` hit-testing at initial view above the fixed bottom nav (nav `y=534..639`, bottom nav top `779`, buttons 44px high). After each section jump, focus lands on the target section, sticky top-bar clearance holds (target top `209`, top-bar bottom `193`), and exactly one `aria-current="location"` remains on the jumped section. Reduced-motion jump, 3px keyboard focus ring, and Enter activation also pass.
- Desktop 1440x900: two-column management rail beside the editor, sticky rail while scrolling, one `Save profile` action associated with the profile form, and edit -> `Unsaved changes` -> `PUT /profiles` 200 -> `Saved profile` readback with the synthetic store name updated. Profile save/version readback, import review, restore history, resume version/file controls, contact privacy copy, and the seven open policy disclosures remain intact.

## Verified file SHA-256 (byte-identical copies from the worktree `.ui67-evidence` checkpoint)

```text
before/light-desktop.png d7e7e9b8176971ef65ba02721a342788c20614effce92cfaaf61759ddf6ed465
before/dark-desktop.png  491b2944c02c13d14c3088b325577c11ba7fec8aaa74845ba5ceb5c0c78695f5
before/light-mobile.png  27cc460f2fac30302dffdf81791e86d193375cc63523543986a3f24eb8b2226e
before/dark-mobile.png   ca5940d04fa1dd407270f0f74e98e1ef1ccb108107682699719927b6c3adb9d4
after/light-desktop.png  532a1fd0eb1a7a2c830b5b5145f1cab918786b0a00c481e1fcc73efd3ec36042
after/dark-desktop.png   7b04c384fcf6a3bc18886d811e7a3faff3dbb07f71bbda5732bcfed091e6ee96
after/light-mobile.png   ace1fc24894abd7921c6698d2bb65ad3a9c1ddd8b0121fceeecca4a8970fca6a
after/dark-mobile.png    e950020198ef31672732ac470bbd0c4f52224d4ec9c7bf44c524693c4f170217
```

## Retained fixture limitations

- Only the synthetic temporary fixture is used (two fictional profiles and two fictional resume versions); no real accounts, resumes, contacts, jobs, or submissions.
- The isolated loopback app has no Redis/Postgres or external services, so the shell shows `Services degraded`; the first-run setup strip is retained at `4/10`. No external network requests, deployment, or publication occurred.
- Screenshots are viewport captures only (`1440x900` and `390x844`) at scale 1; full-page captures, metrics, and logs remain in the untracked `.ui67-evidence/` worktree folder.
