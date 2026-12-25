# MJ-REF-053 (Refs #464): source-bound match rationale and retained brief versions

Status: implementation evidence for a draft PR; **no acceptance record is
changed**. #464 stays open and MJ-REF-053 acceptance is not promoted here.
Base: `origin/main` `3f484b8e0e41ec9ab6374abe10056f7f4edbeb3b` (includes PR #2052's
`20261223ak01`); decision-brief code/test revisions:
`48a5f710c039774bf4d602d1ea366879c2cb7984`, review fixes at `c0eda957b` and
`5c108383daa5fec02241a9e953d800e39cd59c7d`, migration chain update
`a336d34faecdfcaf38f6b3c36274eb49c4907e49`, and the sync merge of PR #2076's
review fixes at `5e0b90718f613ff8fb794462de7fabfd613478a0`. Synthetic fixtures only;
no live provider call, container, PostgreSQL instance, external submission or
GUI window was started.

## What changed

- `services/matching/job_decision_brief_match.py` completes the persisted brief
  without editing the files listed in open PR #2058. It verifies that the
  persisted ordinary match components equal the deterministic explanation for
  the current canonical job and profile snapshot, then cites each skill factor
  to its exact job source pointer and approved `career_facts:<id>` evidence.
  Unsupported, conflicting, denied/uncertain, zero-weight and legacy unbound
  rows stay explicit UNKNOWN/PARTIAL states and never become qualification
  claims. Existing selected-search contribution logic is reused once bound.
- `packages/persistence/job_decision_briefs.py` and migration
  `20261224jd01` add immutable `job_decision_brief_versions` rows keyed by
  profile, job, source version, profile version and `content_sha256`, with
  per-scope sequence. `services/matching/job_decision_brief_versions.py`
  validates hashes and scopes, appends idempotently, lists history and reads
  retained briefs.
- `apps/api/job_decision_brief.py` retains the current brief after a successful
  read and exposes `GET .../decision-brief/versions` and
  `GET .../decision-brief/versions/{sequence}`. The current endpoint keeps its
  schema-3 brief shape.
- New targeted tests:
  `tests/integration/test_job_decision_brief_rationale_versions_464.py` and
  `tests/browser/test_job_decision_brief_panel_464.py`. The existing API test
  snapshot helper now excludes only the append-only version ledger; its own
  new tests assert the ledger contents.

## Acceptance checklist (evidence only, not promotion)

| Criterion | Implementation evidence | Limits |
| --- | --- | --- |
| Concise brief with responsibilities, requirements, compensation, risks, unknowns and match rationale | Deterministic summary and decision support from #1933 plus persisted match factors now cite job fields and approved profile facts; tested through the mounted API and panel. | Free-text requirements remain listed, not judged; structured skill coverage only. |
| Separate source facts from inferences and cite job/profile snapshot evidence for pursue/skip reasons | Each factor states its inference, job source pointer and profile fact references; fit/gap rows keep their job/profile refs; prompt-injection text is not copied into a claim. | Education, experience years, location and pay preferences are not assessed; decision wording remains open for product review. |
| Retain brief versions when descriptions or profile facts change; no unsupported salary or qualification claims | Version 1/2/3 retained across description revision, profile fact change and recalculated match; old briefs read back byte-identical; repeated read is idempotent; missing/conflicting pay and non-evidenced skills stay explicit. | Legacy match rows without current source binding keep UNKNOWN rationale; version history is exposed by API, not a separate panel history list. |

## Executed on revision `48a5f710c039774bf4d602d1ea366879c2cb7984`

- `python -m pytest -q tests/integration/test_job_decision_brief_rationale_versions_464.py tests/integration/test_job_decision_brief_api_464.py tests/unit/test_job_decision_brief_464.py tests/unit/test_job_decision_support_464.py tests/browser/test_job_decision_brief_panel_464.py`
  -> `38 passed, 16 subtests passed` (includes headless Chromium at 1280x900
  against the built app and local SQLite).
- `npm --prefix apps/web run build` -> typecheck and Vite production build
  passed (only the existing large-chunk warning).
- `python -m alembic upgrade head` on a fresh temporary SQLite database ->
  reached `20261224jd01` successfully.
- `python -m tools.verification.commit_provenance --commit 48a5f710c` ->
  PASS.
- `python -m tools.ownership_index --check` -> current.
- `git diff --check` -> clean.

## NOT_RUN / limitations

- Full unit/integration/browser suites, PostgreSQL migration execution, Docker
  Compose, live providers and hosted `CI / required` were not run here.
- gitleaks was not run locally; it runs only through the pinned Docker image
  on a fresh temporary clone or in the CI secret-scan job.
- Browser history is verified via the API `versions` endpoints called inside
  the browser page; the existing panel files were left untouched to avoid open
  PR #2058.

## Review follow-up at `c0eda957b`

- Selected-search `scoring_contributions` no longer bypass source binding.
  Stored contributions are normalized and checked against deterministic
  recomposition from the stored search criteria when available, otherwise per
  dimension against the current job/profile snapshot; score, preferred-denial
  receipt and every contribution's raw score, weight, weighted contribution and
  provenance must reconcile. Real `match:*` refs now produce factors with exact
  `job_evidence_ref` pointers (for example `/canonical_job/title` and
  `/canonical_job/attributes/.../score`) and profile evidence fields/refs. A
  fabricated contribution is rejected as
  `MATCH_RATIONALE_CONTRIBUTIONS_INVALID` with `UNKNOWN`/no factors.
- Cross-fact conflicts (one approved fact supports a skill and another denies
  or conflicts with it) now cite both the supporting and conflicting fact
  references in `profile_fact_refs` and the inference text.
- Version readback now compares the retained brief's scope `source_sha256`
  with the stored column and rejects tampering as
  `DECISION_BRIEF_VERSION_CORRUPT`.
- New regression coverage was added to
  `tests/integration/test_job_decision_brief_rationale_versions_464.py`.
- Targeted rerun on `c0eda957b`:
  `python -m pytest -q tests/integration/test_job_decision_brief_rationale_versions_464.py tests/integration/test_job_decision_brief_api_464.py tests/unit/test_job_decision_brief_464.py tests/unit/test_job_decision_support_464.py tests/browser/test_job_decision_brief_panel_464.py`
  -> `40 passed, 16 subtests passed`.
- Migration parent note at that revision: `origin/main` did not yet contain PR #2052's
  `20261223ak01` and PR #2076's `20261224ro01`, so the migration was parented on
  `20261222au01`; this is superseded by the migration reparent section below.

## Second review follow-up at `5c108383d`

- Selected-search validation now rebuilds the legacy skill baseline
  (`LEGACY_SCORING_METHOD_VERSION`) exactly as `recalculate(...,
  scoring_criteria=...)` does, composes the selected-search contributions, and
  applies the preferred-denial penalty once afterward. A valid selected-search
  match with an explicitly denied preferred skill now resolves its rationale
  (regression fixture: skills raw `66.67`, selected-score final `80.33`) with
  factors instead of `MATCH_RATIONALE_CONTRIBUTIONS_INVALID`.
- When saved search criteria exist for the stored scoring profile, any
  contribution mismatch fails closed. When no saved criteria exist, the
  fallback still validates each dimension against deterministic job/profile
  evidence and reconciles score arithmetic, but it cannot distinguish a
  uniform weight rescale (e.g. doubled weights) because normalized
  contributions are unchanged. The evidence claim is narrowed accordingly:
  that path now emits `MATCH_RATIONALE_SCORING_PROFILE_UNVERIFIED` and is never
  reported as `READY`; it does not claim independent verification of profile
  weights.
- New regression coverage was added to
  `tests/integration/test_job_decision_brief_rationale_versions_464.py`
  for the denied-preferred-skill baseline and the unverified-weights fallback.
- Targeted rerun on `5c108383d`:
  `python -m pytest -q tests/integration/test_job_decision_brief_rationale_versions_464.py tests/integration/test_job_decision_brief_api_464.py tests/unit/test_job_decision_brief_464.py tests/unit/test_job_decision_support_464.py tests/browser/test_job_decision_brief_panel_464.py`
  -> `41 passed, 16 subtests passed`.

## Migration reparent and sync with #2076 review fixes

- After PR #2052 merged (`origin/main` `3f484b8e0e41ec9ab6374abe10056f7f4edbeb3b`),
  revision `20261224jd01` was reparented from `20261222au01` onto `20261224ro01`,
  which chains onto `20261223ak01`; the branch includes the identical
  `20261224ro01` migration file and was synced by merging PR #2076's review-fix
  head `127b9062286595cc07e8ec391eec306946249ec7` (merge
  `5e0b90718f613ff8fb794462de7fabfd613478a0`). The graph has exactly one head:
  `20261224jd01`. **PR #2076 must merge first and PR #2087 second** so both
  migrations land in one chain.
- The stacked migration test
  `tests/integration/test_application_kit_manifest_migration_465.py` now derives
  the current single head dynamically and asserts `20261223ak01` remains an
  ancestor, keeping its populated-downgrade refusal and unchanged-version
  checks; no other test on this branch hardcodes an Alembic head.
- Targeted checks on the synced code/test revision
  `5e0b90718f613ff8fb794462de7fabfd613478a0`:
  - `python -m pytest -q tests/integration/test_application_kit_manifest_migration_465.py tests/integration/test_migration_graph.py tests/integration/test_job_decision_brief_rationale_versions_464.py tests/integration/test_job_decision_brief_api_464.py tests/integration/test_resume_outcome_backup_restore.py` -> `24 passed, 13 subtests passed`.
  - ScriptDirectory inspection -> single head `20261224jd01` with `20261223ak01 -> 20261224ro01 -> 20261224jd01`.
  - `git diff --check` -> clean.
- This evidence update is a documentation-only follow-up commit after the tested
  revision above.

## Sync onto merged #2076 / current main

- PR #2076 merged into main as `5eba5a843575bdbc38d56f26cc6561c0e963a9e1`;
  the branch merged current `origin/main` without rebase in merge
  `792cb8d85b168611b22b50df75e3e095f47e8b4d`.
- The old stacked copy of `20261224ro01_resume_outcome_history.py` (parented on
  `20261223ak01`) differed from main's merged copy (parented on
  `20261222sf01` and retaining its applied-date downgrade refusal); the merge
  dropped that old copy in favor of main's file, and main's `20261222sf01`
  migration is now present. `git diff origin/main -- migrations/versions`
  contains only the new `20261224jd01` migration.
- Alembic graph after the merge has exactly one head:
  `20261222au01 -> 20261223ak01 -> 20261222sf01 -> 20261224ro01 -> 20261224jd01`
  (`python -m alembic heads` -> `20261224jd01 (head)`).
- Targeted integration checks on the merged tree:
  - `python -m pytest -q tests/integration/test_migration_graph.py tests/integration/test_application_kit_manifest_migration_465.py tests/integration/test_job_decision_brief_rationale_versions_464.py tests/integration/test_job_decision_brief_api_464.py`
    -> `17 passed`.
  - `python -m pytest -q tests/integration/test_resume_outcome_backup_restore.py`
    -> `7 passed, 13 subtests passed`.
