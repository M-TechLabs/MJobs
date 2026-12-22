# MJ-REQ-107 (#108): legal declaration profile controls

Status: **PARTIAL**. #108 stays open. Local branch only: not pushed, no PR, no hosted checks, no independent review.

Base: `origin/main` `76d927eb3d792ecc97b15ebdc501daddd99067ba`, merged into `MulattoTech/finish-108-luna`.
The tested source is the commit that adds this file.

## What this slice does
- Profile screen has optional text inputs for criminal history, minimum age, conflicts of interest,
  legal certifications and non-compete. Blank by default. Nothing is prefilled or suggested.
- Saved values are whitespace-normalized; control and hidden characters and values over 300 characters
  are rejected with a 422 that does not echo the input.
- A client that omits a field keeps the stored value. Sending an empty string withdraws it.
- Declaring or withdrawing creates a new profile version. It does not change job match inputs.
- Values do not appear in audit payloads or in any AI task profile projection.
- Preflight is unchanged: it reports only the field path and profile version, and types no legal answer.

## Executed locally (Windows, Python 3.12.10)
- Focused profile, preflight, access and restore set (9 files): 98 passed, 334 subtests.
- 27 unit/integration files that reference profile preference paths: 342 passed, 32 skipped, 473 subtests.
- `apps/web`: `npm test` 253 files, 2676 passed; `npm run build` passed; `npm run typecheck` passed;
  eslint on the three changed TypeScript sources passed.
- `tools.verification.catalogue`, `progress validate`, `progress_dashboard --check`, `git diff --check`: passed.

## Checklist
- [x] Work authorization, sponsorship, salary expectations: existing profile controls and preflight.
- [x] Criminal history, minimum age, conflicts, legal certifications, non-compete: profile controls,
      validation and preflight availability check.
- [x] No value is invented, inferred or auto-answered.
- [ ] Wider question paraphrases. Only the exact supported wording matches; everything else stops for review.
- [ ] Recorded age-regex and paraphrase gaps.
- [ ] Broader answer matching and export coverage.
- [ ] Connected browser run of the new inputs (save, reload, withdraw).
- [ ] Independent non-author review, hosted CI, integration.

## NOT_RUN
Playwright/browser tests, PostgreSQL and Redis tests (the 32 skips were not counted as passes), the full
Python suite, containers, hosted CI, live ATS. External submission stays OFF.

## Known limitations
- The availability check is conservative: wording containing words such as "may", "could" or "should"
  (for example a non-compete that "expires in May") counts as not declared.
- There is no per-field "declared / not declared" indicator; the help text explains the rule.
