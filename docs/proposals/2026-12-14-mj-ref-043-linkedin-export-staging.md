# MJ-REF-043 LinkedIn export staging schema proposal

Status: review proposal only. This is not an Alembic revision and has no assigned
`down_revision`. The migration must be reserved after protected #456 and retained
#385 ordering are reconciled by the integration owner. Do not run schema tooling
against this artifact.

## Tables

Add `linkedin_profile_imports`:

- `id VARCHAR(128) PRIMARY KEY` (deterministic profile-and-SHA identity)
- `profile_id VARCHAR(128) NOT NULL REFERENCES career_profiles(id) ON DELETE CASCADE`
- `filename VARCHAR(200) NOT NULL`
- `size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760)`
- `sha256 VARCHAR(64) NOT NULL CHECK (length(sha256) = 64)`
- `storage_key VARCHAR(128) NOT NULL`
- `created_at VARCHAR(64) NOT NULL`
- `UNIQUE(profile_id, sha256)`

Add `linkedin_profile_import_claims`:

- `id VARCHAR(128) PRIMARY KEY`
- `import_id VARCHAR(128) NOT NULL REFERENCES linkedin_profile_imports(id) ON DELETE CASCADE`
- `section VARCHAR(64) NOT NULL`, `source_file VARCHAR(200) NOT NULL`,
  `source_field VARCHAR(128) NOT NULL`, `source_row INTEGER NOT NULL CHECK (source_row >= 2)`
- `kind VARCHAR(32) NOT NULL`
- `original_text TEXT NOT NULL CHECK (length(original_text) BETWEEN 1 AND 4000)`
- `reviewed_text TEXT NULL CHECK (reviewed_text IS NULL OR length(reviewed_text) BETWEEN 1 AND 4000)`
- `state VARCHAR(16) NOT NULL CHECK (state IN ('PENDING','APPROVING','APPROVED','REJECTED'))`
- `fact_id VARCHAR(128) NULL`, `decision_token VARCHAR(64) NULL`,
  `expected_profile_version VARCHAR(64) NULL`
- `created_at VARCHAR(64) NOT NULL`, `reviewed_at VARCHAR(64) NULL`
- `UNIQUE(import_id, source_file, source_row, source_field)`
- State consistency check: `PENDING` has no `fact_id`, `decision_token`,
  `expected_profile_version`, or `reviewed_at`; `APPROVING` and `APPROVED` have
  non-null `fact_id`, `decision_token`, and `expected_profile_version`; only
  `APPROVED` has non-null `reviewed_at`; `REJECTED` has no `fact_id` and has a
  non-null `reviewed_at`.

Claims deliberately have no `profile_id`. Every claim query joins through its
`import_id` parent and filters `linkedin_profile_imports.profile_id`, so the
profile owner cannot disagree between parent and child rows.

## Approval fencing

Approval first changes a claim from `PENDING` to `APPROVING` while recording a
deterministic `decision_token`, the reviewed text, deterministic `fact_id`, and
the current expected profile version. `EDIT` and `REJECT` can only update
`PENDING`, so they cannot overtake an approval intent. Reads do not change claim
state. A retry resumes only that same intent; it accepts prior success only when
profile-scoped CareerFact history proves the exact fact ID, text, kind, source
lineage, and approved flags. Otherwise `Store.save_profile` uses the persisted
expected version as a compare-and-swap fence, then the receipt update requires
the same claim, import, `APPROVING` state, token, and fact ID. A moved profile
version fences an older save before the same token may rebase. No read expires or
resets an in-flight decision.

## Integration hooks

- `apps/api/main.py`: import `create_linkedin_profile_import_router` and include
  `create_linkedin_profile_import_router(store, output_dir)` near the other
  career-profile routers. This is the only API entrypoint change.
- `apps/web/src/main.tsx`: render `LinkedInProfileImport` in the selected profile's
  Documents section beside `DocumentLibrary`, passing the selected profile ID,
  whether that profile is saved, and the page busy state. The feature component
  and its tests are isolated in `linkedin-profile-import.tsx` and
  `linkedin-profile-import.test.tsx`.
- The migration and `packages/persistence/models.py` declarations are owned by
  integration and must use the reserved parent following #456/#385; neither is
  present in this worker's executable changes.

## Local checks and limits

Parser/service/router tests use bounded synthetic ZIP and CSV bytes, temporary
SQLite, and a temporary private uploads directory. The local service test fixture
declares the proposed tables only in test metadata; it does not register or run a
migration. The web test is dedicated but NOT_RUN in this checkout because React
and Vitest packages are unavailable and installs are outside the task limits.
