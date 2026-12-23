# MJ-REQ-107 (#108): legal declaration profile controls and paraphrase guards

Status: **PARTIAL**. #108 stays open. Local branch only: not pushed, no PR, no hosted checks, no independent review.

Base: `origin/main` `2254469b068561a6929b4ddad9d143f5d7f5d2ff`. Carried unpublished #108 commits
`d426d0d63` and `29ab65218` from `MulattoTech/finish-108-luna` onto `MulattoTech/dsh-108`, leaving
the original branch and worktree untouched. The tested source is the commit that updates this file.

## What this slice does
- Profile screen has optional text inputs for criminal history, minimum age, conflicts of interest,
  legal certifications and non-compete. Blank by default. Nothing is prefilled or suggested.
- Saved values are whitespace-normalized; control and hidden characters and values over 300 characters
  are rejected with a 422 that does not echo the input.
- A client that omits a field keeps the stored value. Sending an empty string withdraws it.
- Declaring or withdrawing creates a new profile version. It does not change job match inputs.
- Values do not appear in audit payloads or in any AI task profile projection.
- Preflight recognizes a bounded wider set of single-class paraphrases across all eight legally
  significant categories. It still requires the exact structured mapping and an explicit,
  unambiguous profile value, reports only the field path and profile version, and types no answer.
- Age, truthfulness-attestation and related legal wording is recognized when mismapped to ordinary
  fields or reused in saved answers/exports/story citations. Optional legal-class mismappings also
  fail closed. Ordinary numeric/confirmation questions ("over 18 years of experience", "Please
  confirm the information in your profile is current") stay ordinary.
- Answer matching, export and story-citation review gates share the same recognition rules; no saved
  answer is suggested or reused for these legal questions. External submission stays OFF.

## Executed locally (Windows, Python 3.12.10)
- Focused legal, profile, preflight, answer matching/export/story-citation set (10 files):
  85 passed, 835 subtests.
- Broader affected unit/integration set (39 files): 341 passed, 34 skipped, 902 subtests.
- `apps/web`: `npm test` 254 files, 2701 passed; `npm run typecheck` passed; `npm run build` passed;
  eslint on the four changed TypeScript files passed.
- `tools.verification.catalogue`, `progress validate`, `progress_dashboard --check`, `py_compile`,
  `git diff --check`: passed.

## Checklist
- [x] Work authorization, sponsorship, salary expectations: existing profile controls and preflight.
- [x] Criminal history, minimum age, conflicts, legal certifications, non-compete: profile controls,
      validation and preflight availability check.
- [x] No value is invented, inferred or auto-answered.
- [x] Wider single-class question paraphrases for all eight categories; compound, mismapped and
      unsupported wording still stops for review.
- [x] Recorded age-regex/attestation paraphrase gaps closed, including optional legal-class
      mismapping and overbroad confirmation/experience wording.
- [x] Broader answer matching, export and story-citation coverage for the new legal paraphrases.
- [ ] Connected browser run of the new inputs (save, reload, withdraw); API and component tests only.
- [ ] Independent non-author review, hosted CI, integration.

## NOT_RUN
Playwright/browser tests, PostgreSQL and Redis tests, Docker/containers, the full Python suite,
hosted CI, live ATS. External submission stays OFF.

## Known limitations
- The availability check is conservative: wording containing words such as "may", "could" or "should"
  (for example a non-compete that "expires in May") counts as not declared.
- There is no per-field "declared / not declared" indicator; the help text explains the rule.
- Preflight paraphrase recognition is a bounded list; unrecognized wording remains UNKNOWN for review.
