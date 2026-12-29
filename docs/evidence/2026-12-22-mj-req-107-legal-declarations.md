# MJ-REQ-107 (#108): legal declaration profile controls and paraphrase guards

Status: **PARTIAL**. #108 stays open. Draft PR #1969 tracks this slice; it remains
draft, is not ready for merge, and claims no acceptance promotion.

Branch `MulattoTech/dsh-108` includes current `origin/main`
`18df232475d8434bc1371013ba23842c6f72809d` merged without rebase or force-push
(merge `2a6d5316340ef86e144c902500b7dc1eaa99d833`, resolving `apps/api/main.py`
and `packages/persistence/store.py` by preserving both legal-declaration and
application-rules/automation behavior) plus JSON import attribute parity fix
`98db1617f3b7a318e1a936b08a057959d3cf936a`, salary fail-closed fix
`4011735176714a5483a86087b808703f01718b73`, restrictive-covenants reason fix
`1ffefec7cafc9aa0dd4dc625506bfdf200fe06bf`, and Docker web-stage fix
`6b0ae1d65007db51306e09c176d4c0f55f27e81a`. The latest follow-up fixed the
restrictive-covenants preflight reason and the Docker web-stage import copies; the
tested source commit is `6b0ae1d65007db51306e09c176d4c0f55f27e81a`; this docs-only
follow-up records that commit and its executed checks, and the PR body names the
pushed head.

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
  mismapped to an ordinary profile path (for example `email`, including visa, misdemeanor and
  non-compete wording) fail closed to UNKNOWN with no mappings. Ordinary numeric/confirmation
  questions ("over 18 years of experience", "Please confirm the information in your profile is
  current") stay ordinary.
- The shared age pattern accepts reached, turned and attained wording with or without
  "the age of" in both Python and the browser. Minor wording is sensitive only in age context
  (for example "Are you a minor?"), not in ordinary incident, bug or version wording.
  Current salary/compensation/pay wording fails closed for applicant or ambiguous questions while
  clear non-applicant pay-band and compensation-system questions stay ordinary.
  `services/answers/legal_question_classifier.json` names one shared `token_class` used by both
  languages before `experience`, so non-ASCII tokens such as "développement" classify identically.
  `tests/fixtures/legal_question_sensitivity.json` is the shared test table consumed by both
  languages.
- Answer matching, export and story-citation review gates share the same recognition rules; no saved
  answer is suggested or reused for these legal/salary questions. External submission stays OFF.

## Latest review follow-up (NO-GO at `98db1617f`)
- Independent review found salary-expectation wordings "What is your annual salary?",
  "expected annual salary", "base salary", "What salary are you looking for?" and
  "current annual salary" were non-sensitive in both Python and browser classifiers,
  self-matched saved answers and passed preflight.
- Expanded the shared salary rules in `services/answers/legal_question_classifier.json`
  for expected/desired/target/asking/annual/base/current salary, compensation and pay
  wording plus salary-looking-for phrasing. Python and browser compile the same rules;
  these ambiguous salary wordings stay out of the exact `preferences.salary_expectations`
  preflight class so mapped questions return UNKNOWN with no mappings, and answer
  reuse/export/story-citation gates reject them without echoing values. Ordinary salary
  benchmarking, current pay bands and compensation-system questions remain ordinary.
- Added the five review examples and variants to
  `tests/fixtures/legal_question_sensitivity.json` for shared Python/browser parity
  coverage, added a fail-closed preflight test covering required/optional and `email`/
  `preferences.salary_expectations` mappings, and added the five prompts to the API
  export sensitive-boundary regression test.

## Recent follow-ups (reason restoration and Docker web stage)
- Restored `ANSWER_REVIEW_SENSITIVE_QUESTION` for required
  "Do restrictive covenants limit your employment?" in preflight without weakening
  the test: `_is_unexpected_sensitive_question` strips only the restrictive-covenant
  cue before calling the shared classifier, so the question remains UNKNOWN/fail-closed,
  salary fail-closed behavior remains intact, and other unexpected categories on the
  same label are still detected.
- Fixed the Docker web stage failure at `1ffefec7c`: `apps/web/src/answer-matching.ts`
  and its test import repository-root `../../../services/answers/legal_question_classifier.json`
  and `../../../tests/fixtures/legal_question_sensitivity.json`, which resolve to
  `/services/answers/...` and `/tests/fixtures/...` inside the web container. The web
  stage now copies exactly those two single-source files to those container paths (no
  duplicate JSON is checked in), keeping Python/browser parity tests on the same files;
  a shared-classifier test asserts the Dockerfile copies.

## Prior review follow-up (NO-GO at `1bfa08fd5`)
- Independent review found bare `minor` in shared sensitive terms marked ordinary questions such as
  "Describe a minor production incident you resolved.", "How do you handle minor bugs during a
  release?" and "Have you worked with minor version upgrades?" sensitive. Removed bare `minor` from
  the shared terms and kept age-context minor patterns only.
- Independent review found current pay/current compensation matching was too broad. Narrowed the
  rule to applicant or ambiguous current salary/compensation/pay wording ("What is your current
  salary?", "current compensation?", "What is your current pay?") while ordinary non-applicant
  questions ("How do you ensure current pay bands are competitive?", "What current compensation
  systems have you used?") stay ordinary; unclear applicant wording fails closed.
- Independent review found Python `\w` (Unicode) and JavaScript `\w` (ASCII) disagreed on non-ASCII
  words before experience, e.g. "Do you have 18+ years of développement experience?". Added one
  shared `token_class` placeholder in the shared rules JSON compiled identically by both languages,
  plus shared parity cases (ordinary non-ASCII experience wording in the shared fixture).
- Merged current `origin/main` `d69867f0e78f5230c43e32532c6c1cd7e2717f75` into the branch without
  rebase or force-push; resolved `apps/api/main.py` and `packages/persistence/store.py` by preserving
  both sides' preference preservation behavior.

## Prior review follow-up (NO-GO at `2a8183b39`)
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

## Executed locally on tested commit `6b0ae1d65007db51306e09c176d4c0f55f27e81a` (Windows, Python 3.12.10)
- Targeted Python on the tested commit (`tests/unit/test_legal_question_shared_classifier.py`,
  `tests/unit/test_semantic_form_taxonomy.py`): 19 passed, 288 subtests.
- Targeted preflight reason/category suites (`tests/integration/test_fleet_t13_a_preflight_review.py`,
  `tests/integration/test_application_preflight.py`,
  `tests/integration/test_legal_question_preflight.py`,
  `tests/integration/test_legal_question_categories_107.py`,
  `tests/unit/test_legal_question_shared_classifier.py`) on the unchanged preflight source:
  57 passed, 669 subtests.
- Targeted Web Vitest (`npm test -- src/answer-matching.test.ts`): 25 tests passed.
- Web-relative import paths resolve to `/services/answers/legal_question_classifier.json`
  and `/tests/fixtures/legal_question_sensitivity.json`, matching the Dockerfile copies.
- `tools.verification.catalogue`, `progress validate`, `progress_dashboard --check`, `git diff --check`:
  passed; commit provenance passed on `6b0ae1d65007db51306e09c176d4c0f55f27e81a`.
- NOT_RUN: Docker build/containers (no Docker Desktop start; static path check only), full Python/web
  suites (targeted runs only), connected browser/Playwright, PostgreSQL, Redis, hosted CI, live ATS.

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
- [x] Second review NO-GO fixes: age-context-only minor, context-aware current pay/compensation,
      shared Unicode-safe experience token class with parity cases, and current main merged.
- [x] Latest review NO-GO fixes: annual/base/current/expected/looking-for salary paraphrases fail
      closed in shared Python/browser classifiers, preflight and answer gates with parity tests.
- [x] Restrictive-covenants preflight reason restored and Docker web stage copies the single-source
      shared classifier and parity fixture to the imported repository-root paths.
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
- Salary wording and minor rules are bounded wording heuristics; ambiguous wording still fails
  closed for review.
