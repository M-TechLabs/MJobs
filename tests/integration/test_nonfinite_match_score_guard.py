"""Reject non-finite match scores at the column type and in the database CHECKs.

The ORM/Core path is guarded by ``FiniteFloat`` (a TypeDecorator). Bypass forms
that do not use the column type (raw ``text()`` SQL, untyped literals) are
handled by the database CHECK constraints added in revision 20261216fs01.

SQLite cannot store NaN: sqlite3 binds it as NULL. Therefore NaN written through
an untyped path into a nullable column is stored as NULL on SQLite. The tests
below pin that residual explicitly; PostgreSQL rejects NaN through the range
CHECK because NaN compares greater than every finite value.
"""

import os
from contextlib import contextmanager
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, insert, inspect, literal, select, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.pool import NullPool

from packages.persistence import models as m
from packages.persistence.models import FiniteFloat, InvalidMatchScoreError
from packages.persistence.store import Store
from tests.integration import test_profile_recovery_history_migration as guarded_pg
from tests.integration.test_spine import PROFILE


TIMESTAMP = "2026-12-16T12:00:00Z"
PARENT_REVISION = "20261216vr01"
TARGET_REVISION = "20261216fs01"
NAN = float("nan")
INF = float("inf")
NEG_INF = float("-inf")
NON_FINITE = (NAN, INF, NEG_INF)


def _insert_discovery_parents(connection):
    """Insert the parent chain company_discovery_requests references (idempotent).

    Mirrors the legacy discovery fixture: company, company source, canonical job,
    posting, snapshot, quality observation and posting value candidate.
    """
    if connection.execute(text("SELECT 1 FROM companies WHERE id = 'company'")).first():
        return
    connection.execute(text("INSERT INTO companies (id,name,domain) VALUES ('company','Employer','employer.example')"))
    connection.execute(text("INSERT INTO company_job_sources (id,company_id,provider,tenant,endpoint,discovered_automatically,last_success) VALUES ('source','company','rss','tenant','https://employer.example/feed',true,'2026-10-03T00:00:00Z')"))
    connection.execute(text("INSERT INTO canonical_jobs (id,company_id,requisition,title,description,skills,location,remote_type,attributes) VALUES ('job','company','req','Role','Description','[]','Remote','REMOTE','{}')"))
    connection.execute(text("INSERT INTO job_postings (id,job_id,source,source_job_id,source_url,application_url,raw,fetched_at) VALUES ('posting','job','feed','req','https://employer.example/feed','https://employer.example/jobs/1','{}','2026-10-03T00:00:00Z')"))
    connection.execute(text("INSERT INTO posting_snapshots (id,posting_id,raw,sha256,retrieved_at) VALUES ('snapshot','posting','{}','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','2026-10-03T00:00:00Z')"))
    connection.execute(text("INSERT INTO source_quality_observations (id,company_source_id,observed_at,succeeded,available) VALUES ('quality','source','2026-10-03T00:00:00Z',true,true)"))
    connection.execute(m.posting_value_candidates.insert().values(
        id="candidate", posting_id="posting", posting_snapshot_id="snapshot",
        company_source_id="source", quality_observation_id="quality",
        observed_at="2026-10-03T00:00:00Z", normalized={"legacy": True},
        application_url="https://employer.example/jobs/1"))


def _match_row(match_id, score):
    return {
        "id": match_id,
        "job_id": "job",
        "profile_id": "fixture",
        "profile_version": "v1",
        "score": score,
        "missing": [],
        "components": {},
    }


class FiniteFloatTypeTests(unittest.TestCase):
    def test_score_columns_use_finite_float(self):
        self.assertIsInstance(m.matches.c.score.type, FiniteFloat)
        self.assertIsInstance(m.selected_search_match_results.c.score.type, FiniteFloat)
        self.assertIsInstance(m.company_discovery_requests.c.highest_match_score.type, FiniteFloat)

    def test_bind_rejects_nan_and_infinities(self):
        dialect = create_engine("sqlite://").dialect
        processor = FiniteFloat().bind_processor(dialect)
        for value in NON_FINITE:
            with self.subTest(value=value), self.assertRaises(InvalidMatchScoreError):
                processor(value)

    def test_bind_accepts_none_and_finite_values(self):
        dialect = create_engine("sqlite://").dialect
        processor = FiniteFloat().bind_processor(dialect)
        self.assertIsNone(processor(None))
        for value in (0, 100, 95.5, -0.0):
            with self.subTest(value=value):
                self.assertEqual(processor(value), float(value))


class NonFiniteMatchScoreWriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-nonfinite-score-")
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
            connection.execute(m.matches.insert().values(**_match_row("existing", 50)))

    def _assert_no_new_rows(self):
        self.assertEqual(self.store.count("job_matches"), 1)

    @contextmanager
    def _rejects_non_finite(self):
        # SQLAlchemy wraps bind-time exceptions in StatementError; the cause must be ours.
        with self.assertRaises(StatementError) as context:
            yield
        self.assertIsInstance(context.exception.orig, InvalidMatchScoreError)

    def test_orm_insert_rejects_non_finite_score(self):
        for index, value in enumerate(NON_FINITE):
            with self.subTest(value=value), self._rejects_non_finite():
                with self.store.engine.begin() as connection:
                    connection.execute(m.matches.insert().values(**_match_row(f"orm-{index}", value)))
        self._assert_no_new_rows()

    def test_core_insert_rejects_non_finite_score(self):
        with self._rejects_non_finite():
            with self.store.engine.begin() as connection:
                connection.execute(insert(m.matches).values(**_match_row("core", NAN)))
        self._assert_no_new_rows()

    def test_multi_row_values_reject_whole_statement(self):
        with self._rejects_non_finite():
            with self.store.engine.begin() as connection:
                connection.execute(m.matches.insert().values([
                    _match_row("multi-ok", 70),
                    _match_row("multi-bad", INF),
                ]))
        self._assert_no_new_rows()

    def test_executemany_rejects_non_finite_row(self):
        with self._rejects_non_finite():
            with self.store.engine.begin() as connection:
                connection.execute(m.matches.insert(), [
                    _match_row("many-ok", 70),
                    _match_row("many-bad", NEG_INF),
                ])
        self._assert_no_new_rows()

    def test_on_conflict_set_rejects_non_finite_score(self):
        statement = sqlite_insert(m.matches).values(**_match_row("existing", 50))
        statement = statement.on_conflict_do_update(index_elements=["id"], set_={"score": NAN})
        with self._rejects_non_finite():
            with self.store.engine.begin() as connection:
                connection.execute(statement)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.matches.c.score).where(m.matches.c.id == "existing")
            ).scalar_one(), 50.0)

    def test_insert_from_select_with_typed_nan_literal_rejects(self):
        source = select(
            literal("from-select").label("id"),
            literal("job").label("job_id"),
            literal("fixture").label("profile_id"),
            literal("v1").label("profile_version"),
            literal(NAN, FiniteFloat()).label("score"),
            literal("[]").label("missing"),
            literal("{}").label("components"),
        )
        with self._rejects_non_finite():
            with self.store.engine.begin() as connection:
                connection.execute(insert(m.matches).from_select(
                    ["id", "job_id", "profile_id", "profile_version", "score", "missing", "components"],
                    source,
                ))
        self._assert_no_new_rows()

    def test_insert_from_select_with_untyped_nan_literal_is_stored_as_null_on_sqlite(self):
        # Residual: an untyped Float literal bypasses FiniteFloat, and sqlite3 binds NaN as
        # NULL. The nullable job_matches.score column therefore stores NULL, not NaN.
        source = select(
            literal("from-select").label("id"),
            literal("job").label("job_id"),
            literal("fixture").label("profile_id"),
            literal("v1").label("profile_version"),
            literal(NAN).label("score"),
            literal("[]").label("missing"),
            literal("{}").label("components"),
        )
        with self.store.engine.begin() as connection:
            connection.execute(insert(m.matches).from_select(
                ["id", "job_id", "profile_id", "profile_version", "score", "missing", "components"],
                source,
            ))
        with self.store.engine.connect() as connection:
            score = connection.execute(
                select(m.matches.c.score).where(m.matches.c.id == "from-select")
            ).scalar_one()
        self.assertIsNone(score)

    def test_raw_text_sql_is_caught_by_database_check(self):
        for index, literal_value in enumerate(("'NaN'", "1e999", "-1e999", "-0.5", "100.5")):
            with self.subTest(value=literal_value), self.assertRaises(IntegrityError):
                with self.store.engine.begin() as connection:
                    connection.execute(text(
                        "INSERT INTO job_matches "
                        "(id,job_id,profile_id,profile_version,score,missing,components) "
                        f"VALUES ('raw-{index}','job','fixture','v1',{literal_value},'[]','{{}}')"
                    ))
        self._assert_no_new_rows()

    def test_none_score_is_still_accepted(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(**_match_row("none-score", None)))
        with self.store.engine.connect() as connection:
            self.assertIsNone(connection.execute(
                select(m.matches.c.score).where(m.matches.c.id == "none-score")
            ).scalar_one())

    def test_update_with_finite_where_score_is_unaffected(self):
        with self.store.engine.begin() as connection:
            result = connection.execute(
                update(m.matches)
                .where(m.matches.c.score == 50)
                .values(missing=["skill"])
            )
        self.assertEqual(result.rowcount, 1)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(
                select(m.matches.c.missing).where(m.matches.c.id == "existing")
            ).scalar_one(), ["skill"])


class NonFiniteMatchScoreMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-nonfinite-migration-")
        self.addCleanup(self.temp.cleanup)
        self.url = f"sqlite:///{(Path(self.temp.name) / 'migration.db').as_posix()}"
        root = Path(__file__).resolve().parents[2]
        self.config = Config(str(root / "alembic.ini"))
        self.config.set_main_option("script_location", str(root / "migrations"))
        self.config.set_main_option("sqlalchemy.url", self.url.replace("%", "%%"))

    def _run(self, revision, *, downgrade=False):
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.url}):
            if downgrade:
                command.downgrade(self.config, revision)
            else:
                command.upgrade(self.config, revision)

    def _engine(self):
        engine = create_engine(self.url, poolclass=NullPool)
        if engine.dialect.name == "sqlite":
            # SQLite does not enforce foreign keys unless enabled per connection; enable
            # them here so fixture rows that reference missing parents fail offline too.
            @event.listens_for(engine, "connect")
            def _enable_foreign_keys(dbapi_connection, _record):
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()
        return engine

    def _checks(self, table):
        engine = self._engine()
        try:
            return {item["name"]: item["sqltext"] for item in inspect(engine).get_check_constraints(table)}
        finally:
            engine.dispose()

    def _insert_discovery_score(self, value_sql):
        engine = self._engine()
        try:
            with engine.begin() as connection:
                _insert_discovery_parents(connection)
                connection.execute(text(
                    "INSERT INTO company_discovery_requests "
                    "(id,company_id,company_source_id,candidate_id,trigger_job_id,reasons,"
                    "highest_match_score,created_at,last_seen_at,state,revision,domain_evidence,"
                    "source_snapshot) VALUES ('request','company','source','candidate','job','[]',"
                    f"{value_sql},'{TIMESTAMP}','{TIMESTAMP}','QUEUED',1,'{{}}','{{}}')"
                ))
        finally:
            engine.dispose()

    def test_upgrade_downgrade_and_reupgrade(self):
        self._run(PARENT_REVISION)
        self._insert_discovery_score("42.5")
        parent_job = self._checks("job_matches")
        self.assertNotIn("ck_company_discovery_requests_score_range",
                         self._checks("company_discovery_requests"))

        self._run(TARGET_REVISION)
        self.assertIn("ck_company_discovery_requests_score_range",
                      self._checks("company_discovery_requests"))
        self.assertIn("ck_job_matches_score_range", self._checks("job_matches"))
        self.assertIn("= score", self._checks("job_matches")["ck_job_matches_score_range"])
        self.assertIn("= highest_match_score",
                      self._checks("company_discovery_requests")["ck_company_discovery_requests_score_range"])

        self._run(PARENT_REVISION, downgrade=True)
        self.assertNotIn("ck_company_discovery_requests_score_range",
                         self._checks("company_discovery_requests"))
        self.assertEqual(self._checks("job_matches"), parent_job)
        self.assertNotIn("= score", self._checks("job_matches")["ck_job_matches_score_range"])

        self._run(TARGET_REVISION)
        self.assertIn("ck_company_discovery_requests_score_range",
                      self._checks("company_discovery_requests"))

    def test_refuses_pre_existing_infinite_row_with_count(self):
        self._run(PARENT_REVISION)
        self._insert_discovery_score("1e999")
        before = self._checks("company_discovery_requests")
        with self.assertRaisesRegex(RuntimeError, r"Refusing.*company_discovery_requests: 1 non-finite"):
            self._run(TARGET_REVISION)
        self.assertEqual(self._checks("company_discovery_requests"), before)
        self.assertNotIn("ck_company_discovery_requests_score_range",
                         self._checks("company_discovery_requests"))

    def test_refuses_pre_existing_nan_text_row_with_count(self):
        # SQLite cannot hold a REAL NaN; the pre-existing NaN shape is text 'NaN'.
        self._run(PARENT_REVISION)
        self._insert_discovery_score("'NaN'")
        with self.assertRaisesRegex(RuntimeError, r"company_discovery_requests: 1 non-finite"):
            self._run(TARGET_REVISION)
        engine = self._engine()
        try:
            with engine.connect() as connection:
                version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        finally:
            engine.dispose()
        self.assertEqual(version, PARENT_REVISION)

    def test_single_head_is_new_revision(self):
        scripts = ScriptDirectory.from_config(self.config)
        heads = scripts.get_heads()
        self.assertEqual(len(heads), 1, f"expected one Alembic head, found {heads}")
        # Later migrations may extend the chain; this revision must stay on it.
        lineage = {revision.revision for revision in scripts.walk_revisions(base="base", head=heads[0])}
        self.assertIn(TARGET_REVISION, lineage)
        module = scripts.get_revision(TARGET_REVISION).module
        self.assertEqual(module.down_revision, PARENT_REVISION)
        # Later migrations may extend the chain; fs01 must remain an ancestor of
        # the single current head without changing its exact parent.
        ancestors = set()
        pending = [heads[0]]
        while pending:
            revision_id = pending.pop()
            if revision_id is None or revision_id in ancestors:
                continue
            ancestors.add(revision_id)
            parents = scripts.get_revision(revision_id).down_revision
            pending.extend((parents,) if isinstance(parents, str) else parents or ())
        self.assertIn(TARGET_REVISION, ancestors,
                      f"{TARGET_REVISION} is not an ancestor of {heads[0]}")


# PostgreSQL accepts NaN and Infinity in double precision columns, so the non-finite
# pre-existing rows are inserted as bound floats instead of SQLite-only literals.
_PG_SCORE_VALUES = {"42.5": 42.5, "'NaN'": NAN, "1e999": INF}


@unittest.skipUnless(os.environ.get("MJOBS_TEST_POSTGRES_URL"),
                     "Requires guarded disposable loopback MJOBS_TEST_POSTGRES_URL PostgreSQL fixture")
class NonFiniteMatchScoreMigrationPostgresTests(NonFiniteMatchScoreMigrationTests):
    # Reuse the guarded loopback/database check, per-test schema and ownership-local
    # cleanup from the PostgreSQL profile migration helper; never touch public schemas.
    cleanup_schema = guarded_pg.PostgreSQLProfileRecoveryHistoryMigrationTests.cleanup_schema

    def setUp(self):
        guarded_pg.PostgreSQLProfileRecoveryHistoryMigrationTests.setUp(self)
        self.url = self.postgres_url
        root = Path(__file__).resolve().parents[2]
        self.config = Config(str(root / "alembic.ini"))
        self.config.set_main_option("script_location", str(root / "migrations"))
        self.config.set_main_option("sqlalchemy.url", self.url.replace("%", "%%"))

    def _insert_discovery_score(self, value_sql):
        engine = self._engine()
        try:
            with engine.begin() as connection:
                _insert_discovery_parents(connection)
                connection.execute(text(
                    "INSERT INTO company_discovery_requests "
                    "(id,company_id,company_source_id,candidate_id,trigger_job_id,reasons,"
                    "highest_match_score,created_at,last_seen_at,state,revision,domain_evidence,"
                    "source_snapshot) VALUES ('request','company','source','candidate','job','[]',"
                    f":score,'{TIMESTAMP}','{TIMESTAMP}','QUEUED',1,'{{}}','{{}}')"
                ), {"score": _PG_SCORE_VALUES[value_sql]})
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
