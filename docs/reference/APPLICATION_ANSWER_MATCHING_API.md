# Maintainer reference: application answer matching API

**Source:** apps/api/application_answer_matching.py
**Current main source commit:** 258882f2bb0a828932d2f86093dde99bbd8cd244
**Source blob:** 4898523b93ada1298400120922add04e881989ae

## Purpose and route

`create_application_answer_matching_router(store)` builds a FastAPI router over the supplied local persistence store. `apps/api/main.py` mounts that router with `include_router`. Its route is:

    POST /profiles/{profile_id}/applications/{application_id}/answers/match

The request body must contain only question, or question plus expected_fingerprint. This is advisory retrieval: it returns eligible saved-answer candidates and approved story references, but does not select, approve, export, or submit an answer. Existing integration coverage asserts that matching does not alter stored database/files and that conflicting answers are not returned.

## Inputs and validation

- question must be a nonblank string of at most 2,000 characters; surrounding whitespace is stripped before matching.
- expected_fingerprint is optional and, when present, must be exactly 64 lowercase hexadecimal characters.
- Unknown/missing keys, invalid body shape, empty question, or overlong question return 422 ANSWER_MATCH_INVALID_REQUEST. Invalid fingerprint returns 422 ANSWER_MATCH_INVALID_REVIEW_FINGERPRINT before profile/application lookup (`match_application_answers` in the pinned API source).
- The exact recognized question "Are you legally authorized to work in the United States?", with no `expected_fingerprint` and a valid unchanged profile/application/job/story context, is the narrow exception to early sensitive-question rejection. It proceeds through normal answer review and returns 200 with `review_gate.review_required=true`, reason `SENSITIVE_QUESTION`, a review fingerprint, and no saved-answer candidates. `recognize_explicit_question` in `services/answers/explicit_value_policy.py` is routing only: it does not establish the user's authorization or approve/reuse an answer. Other disallowed sensitive questions still return 422 ANSWER_MATCH_SENSITIVE_QUESTION with reason SENSITIVE_QUESTION before profile/application lookup; other fingerprint states can require different review (`match_application_answers` and `assess_answer_review`).

Safe synthetic test pattern:

    response = client.post(
        "/profiles/fixture/applications/fixture-app/answers/match",
        json={"question": "Which IT service management tools have you used?"},
    )

Use a local fixture app/store and synthetic profile answers only. This is an example request shape, not a command to contact any employer. The returned candidates may contain the saved answer text and story reference text; treat them as profile data and do not log real answers.

## Matching and eligibility flow

The handler loads the profile and application, concealing an application owned by another profile as 404. It resolves the application job through the profile-scoped store lookup, then fingerprints that job (`match_application_answers`, `_application_job`).

The endpoint reads the profile's saved-answer confidence policy and asks `assess_answer_review` to assess this question, including the optional expected fingerprint. It separately builds possible candidates, then intersects candidate IDs with the review assessment's matching IDs; if review is required, it returns no candidates (`match_application_answers`).

A candidate is emitted only when its saved answer has a nonblank id, question, answer text and source; verified and user_approved are exactly true; confidence is a finite non-boolean number from 0 to 100 and meets the configured minimum; and the saved question is not sensitive. Question matching delegates to `answer_service.match_answer_question` using the policy threshold. Results are sorted by descending score then answer_id and capped at three. Candidate records include the original saved question/text/source, confidence, verification/approval flags, method, score and fixed explanation (`_candidate_matches`).

Story references are independently filtered to current, APPROVED, reusable stories that explicitly allow APPLICATION_ANSWER and carry valid fact IDs/fingerprints. They are handled separately from answer review; the endpoint returns reference text and fact provenance, not a new generated answer (`_story_reference_rows`).

Before returning, it rereads profile/application/job state. A `NoResultFound` from the final profile or application read, a changed profile version, a changed application-job binding, or a changed target-job fingerprint returns 409 ANSWER_MATCH_CONTEXT_STALE. If the final `_application_job` lookup cannot find the target job, that helper returns 404 ANSWER_MATCH_JOB_NOT_FOUND. It then reruns the answer review with the original fingerprint; a `CHANGED_ANSWER` result returns the same 409. It also rereads story references before return and returns the same 409 if their `(story_id, revision)` binding changed (`match_application_answers`, `_application_job`, `_story_revision_binding`).

## Response shape

A successful response has profile_id, application_id, the stripped question, candidates, review_gate, and story_references. Candidate method/explanation pairs are:
- EXACT_NORMALIZATION: exact question match after case/punctuation normalization.
- CURATED_SEMANTIC: curated ordinary paraphrase match.
- FUZZY: wording meets configured high-confidence threshold.

The code fixes the corresponding explanation strings (`_candidate_matches`). The `review_gate` contains `review_required`, `reason`, and `fingerprint`. The response also includes story references, filtered as described above. Existing integration tests demonstrate exact and fuzzy candidates, advisory review metadata, and the absence of selection/approval/export fields (`test_application_answer_matching_api`).

## Error behavior and dependencies

- 422 ANSWER_MATCH_INVALID_REQUEST or ANSWER_MATCH_INVALID_REVIEW_FINGERPRINT for malformed request validation; 422 ANSWER_MATCH_SENSITIVE_QUESTION for other disallowed sensitive questions. The recognized explicit work-authorization family follows the 200 review-required path described above (`match_application_answers`, `assess_answer_review`).
- 404 ANSWER_MATCH_PROFILE_NOT_FOUND, ANSWER_MATCH_APPLICATION_NOT_FOUND, or ANSWER_MATCH_JOB_NOT_FOUND for missing or cross-profile context (`match_application_answers`, `_application_job`).
- 409 ANSWER_MATCH_CONTEXT_STALE when a final profile/application read raises `NoResultFound`, when profile/application/job bindings or fingerprints change, for a `CHANGED_ANSWER` review, or when the story-revision binding changes before return (`match_application_answers`, `_application_job`, `_story_revision_binding`).
- 503 ANSWER_MATCH_STORY_REFERENCES_UNAVAILABLE when story-bank lookup raises StoryBankError (`_story_reference_rows`).
- Other store/service errors are not all converted by this router; the listed statuses are the explicit mappings in this source.

Dependencies are FastAPI request/router/error types, SQLAlchemy NoResultFound, the local answer review and answer-matching services, career-profile story bank, document answer service/policy, and target fingerprinting (imports in `apps/api/application_answer_matching.py`). The route itself does not call a network client.

## Existing documentation and coverage

The API area guide does not list this endpoint (`apps/api/AREA.md`). The integration test is the detailed executable contract for API behavior (`test_application_answer_matching_api`). The explicit work-authorization 200 review assertions in test-only commit `d60789dce8899bd527ad4a9b923bd16f758a68f3` are proposed coverage, separate from the pinned implementation; that commit is not in the pinned current main and establishes no current-main run result. This reference describes the route contract; it does not establish broader application-workflow acceptance or runtime behavior.

## Evidence index

- API source pinned at commit `258882f2bb0a828932d2f86093dde99bbd8cd244`, blob `4898523b93ada1298400120922add04e881989ae`; see `match_application_answers`, `_candidate_matches`, `_application_job`, and `_story_reference_rows`.
- Work-authorization recognition: `recognize_explicit_question` in `services/answers/explicit_value_policy.py`; review fingerprint and sensitive gate: `assess_answer_review` in `services/answers/review.py`.
- Router mount: `create_application_answer_matching_router` is included by `apps/api/main.py`.
- Integration tests: `test_application_answer_matching_api`.
- API area documentation: `apps/api/AREA.md`.
- Runtime behavior and test acceptance are not established by this reference.
