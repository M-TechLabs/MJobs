# MJ-REQ-231 / #232: company-source page scale slice (PARTIAL)

Base: `origin/main` 76d927eb3. Database: SQLite only. No timings were measured or are claimed.

## Fixture

`tests/integration/test_company_source_view_scale_232.py`: 500 companies, 3,000 company
sources, 25 counted history events per source (plus one uncounted), 30 enrollment events per
company per profile, and six latest-availability cases repeated across every company.
The same first page is measured with 42 stored sources and again with 3,000.

## Before and after

`list_company_source_view_page`, page size 40. Values are identical with 42 and with 3,000
stored sources in every version. "Rows" means rows returned by the statement, counted by
replaying it under `SELECT COUNT(*)`.

| Measure | main 76d927eb3 | 6206f028b (SQL LIMITs) | this change |
|---|---|---|---|
| SELECT statements, page 40 | 95 | 95 | 95 |
| SELECT statements, page 10 | 35 | 35 | 35 |
| History rows (latest 20 per source) | 800, no LIMIT | 800, LIMIT 800 | 800, LIMIT 800 |
| Latest-availability rows | 34, no LIMIT | 34, LIMIT 40 | 34, LIMIT 40 |
| Profile-company rows, page 40 | 210 | 210 | 7 |
| Profile-company rows, page 10 | 60 | 60 | 2 |

- The two SQL LIMITs return the same rows as before. The existing rank filters already
  bounded them; the LIMITs are a backstop only.
- `.distinct()` is the change that removes rows. The profile-company lookup returned one row per
  discovery or enrollment event, so it grew with history.
- Statement count is two per source on the page plus a fixed 15. It does not depend on the
  stored source count.

The script that produced the three-version comparison was a throwaway probe and is not committed.
The committed test asserts the "this change" column's row limits and the 42-versus-3,000 equality.

## Still open for MJ-REQ-231

- **Database work still grows with history.** SQLite `EXPLAIN QUERY PLAN` shows a full
  `SCAN audit_events` for the history query and for the profile-company query. `audit_events`
  has no index for either lookup. No index was added without timing evidence.
- PostgreSQL run and large-volume timing: NOT_RUN.
- The other stated volumes (hundreds of thousands of postings, tens of thousands of jobs,
  thousands of applications) are not covered by this fixture.
- Not covered or bounded here: `GET /company-sources/view` without `limit`/`cursor` still returns
  every source; the company workspace lists all sources of one company; each page row loads all
  saved context versions for its source.
- Browser memory and browser checks: NOT_RUN.
- Ruff: NOT_RUN (not installed on this workstation).

Keep #232 open. Any PR uses `Refs #232`.
