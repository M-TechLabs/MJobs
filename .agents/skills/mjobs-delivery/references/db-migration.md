> **Current workflow policy:** reviewed public GitHub Actions run read-only CI
> and synthetic integration checks. Paid hosted AI review is unavailable (DeepSeek Flash High is the accepted independent reviewer); real
> applicant submission remains disabled. Count PASS only from executed, matching
> source revisions; missing/failed checks are never assumed PASS.

# Database migration playbook

Use for schema, migration, persistence-model, or durable-history changes.

## Boundaries
- Read the persistence AREA contract and adjacent migration history.
- Prefer additive, reversible migrations.
- Never fabricate historical rows merely to make new history tables look complete.
- Preserve downgrade safety; if data loss would occur, refuse downgrade explicitly.

## Required verification
- migration upgrade and downgrade on the repository's normal local database;
- focused persistence tests and affected integration tests;
- PostgreSQL runtime validation when behavior depends on PostgreSQL semantics;
- offline generated SQL is evidence of SQL generation only, not runtime PASS;
- restart/readback for durable state when relevant.

## Evidence
Record revision id, parent revision, tables/columns changed, upgrade/downgrade result, runtime database used, tests, limitations, commit SHA, PR head, and exact-head CI.
