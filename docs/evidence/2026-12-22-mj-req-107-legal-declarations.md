# MJ-REQ-107 (#108): legal declaration profile controls and paraphrase guards

Status: **PARTIAL**. #108 stays open. Draft PR #1969 tracks this slice; it remains
draft, is not ready for merge, and claims no acceptance promotion.

Branch `MulattoTech/dsh-108` includes current `origin/main`
`891919b41bd76d7ba988254e5332956ef25a5582` merged without rebase or force-push
(merge `2a8183b39`). This follow-up addresses the independent review NO-GO at
`2a8183b39`. The tested source is the commit that updates this file; the PR body
names the pushed head.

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
- `services/answers/legal_question_classifier.json` is the shared legal/salary wording source used
  by Python preflight and `services.answers.question_sensitivity.is_sensitive_question`, and
  mirrored by the browser `answer-matching` classifier. Python answer reuse, export, review, API
  matching and story-citation gates all call that one classifier; anything preflight maps to a
  legal or salary class is sensitive everywhere.
- Age, truthfulness-attestation and related legal wording is recognized when mismapped to ordinary
  fields or reused in saved answers/exports/story citations. Optional legal or sensitive questions
  mismapped to an ordinary profile path (for example `email`, including visa, misdemeanor,
  non-compete and minor wording) now fail closed to UNKNOWN with no mappings. Ordinary
  numeric/confirmation questions ("over 18 years of experience", "Please confirm the information
  in your profile is current") stay ordinary.
- The shared age pattern accepts reached, turned and attained wording with or without
  "the age of" in both Python and the browser. `tests/fixtures/legal_question_sensitivity.json`
  is the shared test table consumed by both languages.
- Answer matching, export and story-citation review gates share the same recognition rules; no saved
  answer is suggested or reused for these legal/salary questions. External submission stays OFF.

## Review follow-up (NO-GO at `2a8183b39`)
- Independent review found preflight-accepted work-authorization and salary wordings such as
  "Can you work in the United States?", "What is your salary?", "What is your desired salary?" and
  "What compensation are you targeting?" were not sensitive in Python and browser answer-reuse,
  export, review and story-citation gates, so saved answers could be suggested. Fixed by moving the
  preflight class patterns and legal/salary wording rules into the shared classifier JSON compiled
  by Python and browser gates, plus a shared Python/browser test table fixture.
- Independent review found optional legal or sensitive questions mapped to an ordinary profile
  path such as `email` (visa, misdemeanor, noncompete, minor) still returned PASS. Preflight now
  rejects any mapped sensitive/legal question unless it is the exact single legal class mapping.
- Independent review found Python `AGE_QUESTION` had a whitespace bug disabling reached, turned and
  attained. Fixed the shared age rule so both Python and the browser use the same pattern and
  added shared reached/turned/attained and "the age of" parity cases.

## Prior review follow-up (NO-GO at `210445919`)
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
- Targeted classifier and gate regression set on the source tree in this follow-up:
  `python -m pytest -q tests/unit/test_legal_question_shared_classifier.py
  tests/unit/test_answer_reuse_sensitive_boundary.py
  tests/integration/test_legal_question_categories_107.py
  tests/integration/test_answer_export_sensitive_boundary.py
  tests/integration/test_application_answer_story_citation_export.py
  tests/unit/test_fleet_t13_answer_review.py`: 41 passed, 972 subtests.
- Earlier targeted preflight/export/policy set on the same classifier code, before the final
  regression-list additions: 50 passed, 268 subtests.
- Web on the changed matcher/tests: `npx vitest run src/answer-matching.test.ts
  src/fleet_t13_answer_matching.test.ts src/application-answer-matching.test.tsx
  src/application-answer-matching-saved-prompts.test.tsx
  src/application-story-reference-workspace.test.tsx
  src/application-answer-matching-client.test.ts`: 6 files, 164 tests passed;
  `npm run build` (including `npm run typecheck`) passed; targeted eslint passed.
- `tools.verification.catalogue`, `progress validate`, `progress_dashboard --check`, `py_compile`,
  `git diff --check`: passed; commit provenance checked on the published commit.
- NOT_RUN: full Python/web suites (CPU-constrained targeted run only), connected browser/Playwright,
  PostgreSQL, Redis, Docker/containers, hosted CI, live ATS.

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
- [x] Shared legal/salary classifier and shared Python/browser test table added; optional sensitive
      mismappings fail closed; reached/turned/attained age parity fixed.
- [ ] Connected browser run of the new inputs (save, reload, withdraw); API and component tests only.
- [ ] Independent non-author review, hosted CI, integration.

## NOT_RUN
Playwright/browser tests, PostgreSQL and Redis tests, Docker/containers, the full Python and web
suites, hosted CI, live ATS. External submission stays OFF.

## Known limitations
- The availability check is conservative: wording containing words such as "may", "could" or "should"
  (for example a non-compete that "expires in May") counts as not declared.
- There is no per-field "declared / not declared" indicator; the help text explains the rule.
- Paraphrase recognition is bounded and conservative; some ordinary wording containing legal-category
  cues may require review, which is the preferred fail-closed behavior.
