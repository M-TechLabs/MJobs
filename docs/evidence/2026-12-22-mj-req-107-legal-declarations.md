# MJ-REQ-107 (#108): legal declaration profile controls and paraphrase guards

Status: **PARTIAL**. #108 stays open. Local branch only: not pushed, no PR, no hosted checks, no independent review.

Base: `origin/main` `2254469b068561a6929b4ddad9d143f5d7f5d2ff`; merged current `origin/main`
`7bae7457ab1732f949973dc68f0306feb50549a5` into `MulattoTech/dsh-108` (merge commit `74ff2f3cb`,
no rebase or force), resolved the `planning/SESSION_HANDOFF.md` docs conflict by preserving both
sections, and then merged latest `origin/main` `c5c5fc3db35d793b6473cb1a5d98aa311a3b59e0` (merge
commit `f881e52fa`) without conflicts. Carried unpublished #108 commits `d426d0d63` and `29ab65218` from
`MulattoTech/finish-108-luna` onto `MulattoTech/dsh-108`, leaving the original branch and worktree
untouched. The tested source is the commit that updates this file.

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

## Review follow-up (NO-GO at `210445919`)
- Independent review found ordinary legal paraphrases bypassed the class-mismatch and answer-reuse
  gates: "Can you legally work in the United States?", "Are you older than 18?", "Have you ever been
  found guilty of a crime?", "Will you need immigration support?" and "Are you currently subject to
  any non-competition agreement?" were not recognized as sensitive and could self-match or map to
  `email`.
- Expanded the bounded category patterns in `services/answers/legal_question_patterns.py`
  (work-authorization wording, immigration/visa support, guilty/plea wording, non-competition,
  older-than/legal-age wording), mirrored them in the web matcher, and added corresponding
  single-class preflight paraphrases. Mismapped or unsupported legal wording now fails closed to
  UNKNOWN with no mappings, and answer matching/export rejects these prompts without value echo.
- Added regression tests for all five review examples plus additional paraphrases and ordinary
  numeric/confirmation/scheduling controls, in Python preflight/answer-reuse/export tests and web
  Vitest tests.

## Executed locally (Windows, Python 3.12.10)
- Focused legal, profile, preflight, answer matching/export/story-citation set (12 files) on the
  source tree at `7166af6ac`: 118 passed, 918 subtests.
- Broader affected unit/integration set (39 files) on fix commit `be0057431`: 342 passed, 34 skipped,
  960 subtests.
- `apps/web` on the source tree at `7166af6ac`: `npm test` 256 files, 2726 passed; `npm run build` (including
  `npm run typecheck`) passed; eslint on the changed TypeScript files passed.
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
- [x] Review NO-GO paraphrase bypasses fixed with fail-closed guards and regression tests.
- [ ] Connected browser run of the new inputs (save, reload, withdraw); API and component tests only.
- [ ] Independent non-author review, hosted CI, integration.

## NOT_RUN
Playwright/browser tests, PostgreSQL and Redis tests, Docker/containers, the full Python suite,
hosted CI, live ATS. External submission stays OFF.

## Known limitations
- The availability check is conservative: wording containing words such as "may", "could" or "should"
  (for example a non-compete that "expires in May") counts as not declared.
- There is no per-field "declared / not declared" indicator; the help text explains the rule.
- Paraphrase recognition is bounded and conservative; some ordinary wording containing legal-category
  cues may require review, which is the preferred fail-closed behavior.
