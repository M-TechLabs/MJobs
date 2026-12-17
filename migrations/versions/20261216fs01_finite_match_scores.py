"""Reject non-finite match scores in the database.

Refuses, without rewriting data, to tighten the score CHECK constraints while any
existing score row is non-finite, non-numeric, or outside 0..100. SQLite cannot
store a REAL NaN (sqlite3 binds it as NULL), so the NaN-shaped rows it can hold
are non-numeric text values, which the scan counts.
"""

import math

import sqlalchemy as sa
from alembic import op


revision = "20261216fs01"
down_revision = "20261216vr01"
branch_labels = None
depends_on = None

SCORE_COLUMNS = (
    ("job_matches", "score"),
    ("selected_search_match_results", "score"),
    ("company_discovery_requests", "highest_match_score"),
)

OLD_RANGE = "score >= 0 AND score <= 100"
NEW_JOB_MATCH_RANGE = "score IS NULL OR (score >= 0 AND score <= 100 AND score = score)"
NEW_SEARCH_RANGE = "score >= 0 AND score <= 100 AND score = score"
NEW_DISCOVERY_RANGE = (
    "highest_match_score IS NULL OR (highest_match_score >= 0 AND highest_match_score <= 100 "
    "AND highest_match_score = highest_match_score)"
)


def _scan(connection, table, column):
    """Return (non-finite or non-numeric, out-of-range) counts for existing rows."""
    non_finite = 0
    out_of_range = 0
    values = connection.execute(
        sa.text(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL")
    ).scalars()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            non_finite += 1
        elif not math.isfinite(value):
            non_finite += 1
        elif not 0 <= value <= 100:
            out_of_range += 1
    return non_finite, out_of_range


def _refuse_invalid_rows(connection):
    problems = []
    for table, column in SCORE_COLUMNS:
        non_finite, out_of_range = _scan(connection, table, column)
        if non_finite or out_of_range:
            problems.append(
                f"{table}: {non_finite} non-finite or non-numeric, {out_of_range} out-of-range"
            )
    if problems:
        raise RuntimeError(
            "Refusing to tighten match score constraints; no rows were changed. "
            + "; ".join(problems)
        )


def upgrade():
    _refuse_invalid_rows(op.get_bind())

    with op.batch_alter_table("job_matches") as batch:
        batch.drop_constraint("ck_job_matches_score_range", type_="check")
        batch.create_check_constraint("ck_job_matches_score_range", NEW_JOB_MATCH_RANGE)
    with op.batch_alter_table("selected_search_match_results") as batch:
        batch.drop_constraint("ck_search_match_score", type_="check")
        batch.create_check_constraint("ck_search_match_score", NEW_SEARCH_RANGE)
    with op.batch_alter_table("company_discovery_requests") as batch:
        batch.create_check_constraint("ck_company_discovery_requests_score_range", NEW_DISCOVERY_RANGE)


def downgrade():
    with op.batch_alter_table("company_discovery_requests") as batch:
        batch.drop_constraint("ck_company_discovery_requests_score_range", type_="check")
    with op.batch_alter_table("selected_search_match_results") as batch:
        batch.drop_constraint("ck_search_match_score", type_="check")
        batch.create_check_constraint("ck_search_match_score", OLD_RANGE)
    with op.batch_alter_table("job_matches") as batch:
        batch.drop_constraint("ck_job_matches_score_range", type_="check")
        batch.create_check_constraint("ck_job_matches_score_range", OLD_RANGE)
