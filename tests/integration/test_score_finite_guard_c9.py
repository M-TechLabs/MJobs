"""C9: non-finite match scores are rejected before any product write reaches the database.

SQLite stores NaN as NULL, so a NaN score would otherwise bypass the score CHECK
on nullable columns, and PostgreSQL rejects NaN with a different error. The
column type `FiniteFloat` (main) refuses them at bind time on every backend, raising
`InvalidMatchScoreError` wrapped in a SQLAlchemy `StatementError`.
"""

from copy import deepcopy
from contextlib import contextmanager
import math
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, StatementError

from packages.persistence import models as m
from packages.persistence.models import InvalidMatchScoreError
from packages.persistence.store import Store, upsert
from tests.integration.test_spine import PROFILE




TIMESTAMP = "2026-12-16T12:00:00Z"
NON_FINITE = (float("nan"), float("inf"), float("-inf"))


class ScoreFiniteGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-score-finite-")
        self.addCleanup(self.temp.cleanup)
        self.database_url = f"sqlite:///{(Path(self.temp.name) / 'scores.db').as_posix()}"
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company", name="Fixture Company", domain="fixture.example.test",
            ))
            connection.execute(m.jobs.insert().values(
                id="job", company_id="company", requisition="REQ-1", title="Fixture Engineer",
                description="Controlled fixture description", skills=[], location="Remote",
                remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.jobs.insert().values(
                id="job-2", company_id="company", requisition="REQ-2", title="Fixture Engineer",
                description="Controlled fixture description", skills=[], location="Remote",
                remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.selected_search_match_snapshots.insert().values(
                id="snapshot", profile_id="fixture", search_profile_id="search",
                profile_version="v1", context={}, context_sha256="0" * 64, request_id="request",
                sequence=1, evaluated_at=TIMESTAMP, batch_sha256="0" * 64, result_count=1,
                created_at=TIMESTAMP,
            ))

    def _match_row(self, identifier, score):
        return dict(
            id=identifier, job_id="job", profile_id="fixture", profile_version="v1",
            score=score, missing=[], components={},
        )

    @contextmanager
    def assertNonFiniteRejected(self):
        with self.assertRaises(StatementError) as raised:
            yield raised
        self.assertIsInstance(raised.exception.orig, InvalidMatchScoreError)
        self.assertNotIsInstance(raised.exception, IntegrityError)

    def _match_count(self):
        return self.store.count("job_matches")

    def test_insert_rejects_non_finite_scores_on_job_matches(self):
        for index, score in enumerate(NON_FINITE):
            with self.subTest(score=score), self.assertNonFiniteRejected():
                with self.store.engine.begin() as connection:
                    connection.execute(m.matches.insert().values(**self._match_row(f"nf-{index}", score)))
        self.assertEqual(self._match_count(), 0)

    def test_upsert_helper_rejects_non_finite_scores_with_and_without_replace(self):
        for replace in (False, True):
            for index, score in enumerate(NON_FINITE):
                with self.subTest(replace=replace, score=score), \
                        self.assertNonFiniteRejected():
                    with self.store.engine.begin() as connection:
                        upsert(connection, m.matches, self._match_row(f"up-{replace}-{index}", score),
                               replace=replace)
        self.assertEqual(self._match_count(), 0)

    def test_update_rejects_non_finite_score_and_keeps_existing_value(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(**self._match_row("existing", 42.5)))
        for score in NON_FINITE:
            with self.subTest(score=score), self.assertNonFiniteRejected():
                with self.store.engine.begin() as connection:
                    connection.execute(m.matches.update().where(m.matches.c.id == "existing")
                                       .values(score=score))
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.matches.c.score).where(m.matches.c.id == "existing")).scalar_one(), 42.5)

    def test_executemany_rejects_any_non_finite_row_atomically(self):
        rows = [self._match_row("batch-ok", 10.0), self._match_row("batch-bad", float("nan"))]
        with self.assertNonFiniteRejected():
            with self.store.engine.begin() as connection:
                connection.execute(m.matches.insert(), rows)
        self.assertEqual(self._match_count(), 0)

    def test_search_result_scores_reject_non_finite_values(self):
        for index, score in enumerate(NON_FINITE):
            with self.subTest(score=score), self.assertNonFiniteRejected():
                with self.store.engine.begin() as connection:
                    connection.execute(m.selected_search_match_results.insert(), [{
                        "id": f"search-{index}", "snapshot_id": "snapshot", "job_id": "job",
                        "job_input_sha256": "0" * 64, "score": score, "missing": [], "components": {},
                    }])
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.selected_search_match_results)).all(), [])

    def test_finite_scores_and_bounds_still_persist(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(**self._match_row("mid", 42.5)))
            connection.execute(m.matches.insert().values(**self._match_row("zero", 0)))
            connection.execute(m.matches.insert().values(**self._match_row("top", 100)))
            connection.execute(m.matches.insert().values(**self._match_row("decimal", Decimal("7.25"))))
        self.assertEqual(self._match_count(), 4)

    def test_legitimate_none_score_still_persists_and_updates(self):
        # An empty-skill match scores None; MATCH_SCORED is skipped for it.
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(**self._match_row("unscored", None)))
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.update().where(m.matches.c.id == "unscored").values(score=None))
        with self.store.engine.connect() as connection:
            self.assertIsNone(connection.execute(
                select(m.matches.c.score).where(m.matches.c.id == "unscored")).scalar_one())

    def test_out_of_range_finite_scores_keep_check_constraint_behavior(self):
        for index, score in enumerate((-0.01, 100.01)):
            with self.subTest(score=score), self.assertRaises(IntegrityError) as raised:
                with self.store.engine.begin() as connection:
                    connection.execute(m.matches.insert().values(**self._match_row(f"range-{index}", score)))
            self.assertNotIsInstance(raised.exception.orig, InvalidMatchScoreError)
        self.assertEqual(self._match_count(), 0)

    def test_error_is_typed_and_names_the_column(self):
        with self.assertNonFiniteRejected() as raised:
            with self.store.engine.begin() as connection:
                connection.execute(m.matches.insert().values(**self._match_row("typed", math.inf)))
        self.assertIn("finite", str(raised.exception.orig))


if __name__ == "__main__":
    unittest.main()
