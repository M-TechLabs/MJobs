"""PostgreSQL upgrade and downgrade coverage for distinct application channels."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool


POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")
PARENT_REVISION = "20261225cn01"
TARGET_REVISION = "20261223ac01"


@unittest.skipUnless(
    POSTGRES_URL,
    "Requires the guarded disposable loopback MJOBS_TEST_POSTGRES_URL fixture",
)
class DistinctApplicationChannelPostgreSQLMigrationTests(unittest.TestCase):
    def setUp(self):
        url = make_url(POSTGRES_URL)
        if (not url.drivername.startswith("postgresql")
                or url.host not in ("localhost", "127.0.0.1", "::1")
                or not url.database or not url.database.startswith("mjobs_test")
                or url.query):
            raise RuntimeError(
                "Requires a disposable loopback mjobs_test PostgreSQL URL without query overrides"
            )
        self.admin = create_engine(url, poolclass=NullPool)
        self.schema = "application_channels_" + uuid4().hex
        self.addCleanup(self._drop_schema)
        with self.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.database_url = url.update_query_dict({
            "options": "-csearch_path=" + self.schema,
        }).render_as_string(hide_password=False)
        root = Path(__file__).resolve().parents[2]
        self.config = Config(str(root / "alembic.ini"))
        self.config.set_main_option("script_location", str(root / "migrations"))
        self.config.set_main_option("sqlalchemy.url", self.database_url.replace("%", "%%"))
        self.engine = create_engine(self.database_url, poolclass=NullPool)
        self.addCleanup(self.engine.dispose)

    def _drop_schema(self):
        with self.admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        self.admin.dispose()

    def _migrate(self, revision, *, downgrade=False):
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            if downgrade:
                command.downgrade(self.config, revision)
            else:
                command.upgrade(self.config, revision)

    def _seed_application(self):
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO career_profiles (id,name,email,version) "
                "VALUES ('fixture','Fixture Person','fixture@example.test','v1')"
            ))
            connection.execute(text(
                "INSERT INTO companies (id,name,domain) "
                "VALUES ('company','Fixture Company','fixture.example.test')"
            ))
            connection.execute(text(
                "INSERT INTO canonical_jobs "
                "(id,company_id,requisition,title,description,skills,location,remote_type,attributes) "
                "VALUES ('job','company','REQ-1','Fixture Engineer','Controlled fixture',"
                "'[]','Remote','REMOTE','{}')"
            ))
            for route_id, requisition in (("route-a", "CH-1"), ("route-b", "CH-2")):
                connection.execute(text(
                    "INSERT INTO application_routes "
                    "(id,job_id,company_id,provider,tenant,requisition,url) "
                    "VALUES (:id,'job','company','mock-ats','example',:requisition,:url)"
                ), {
                    "id": route_id, "requisition": requisition,
                    "url": f"https://fixture.example.test/apply/{requisition}",
                })
            connection.execute(text(
                "INSERT INTO applications "
                "(id,job_id,route_id,profile_id,profile_version,state,target,fact_ids,trace,"
                "document_version,confirmation,created_at,submitted_at) "
                "VALUES ('application-a','job','route-a','fixture','v1','PREPARED','MOCK',"
                "'[]','[]',1,NULL,'2026-12-01T00:00:00Z',NULL)"
            ))

    def _unique_column_sets(self):
        return {
            tuple(item["column_names"])
            for item in inspect(self.engine).get_unique_constraints("applications")
        }

    def test_upgrade_allows_distinct_channels_and_downgrade_restores_pair_constraint(self):
        self._migrate(PARENT_REVISION)
        self._seed_application()
        self._migrate(TARGET_REVISION)
        self.assertIn(("job_id", "profile_id", "route_id"), self._unique_column_sets())
        self.assertNotIn(("job_id", "profile_id"), self._unique_column_sets())

        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO applications "
                "(id,job_id,route_id,profile_id,profile_version,state,target,fact_ids,trace,"
                "document_version,confirmation,created_at,submitted_at) "
                "VALUES ('application-b','job','route-b','fixture','v1','PREPARED','MOCK',"
                "'[]','[]',1,NULL,'2026-12-02T00:00:00Z',NULL)"
            ))

        with self.assertRaisesRegex(RuntimeError, "Refusing to discard separately tracked"):
            self._migrate(PARENT_REVISION, downgrade=True)
        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
                TARGET_REVISION,
            )
            self.assertEqual(
                connection.execute(text("SELECT COUNT(*) FROM applications")).scalar_one(), 2,
            )

        with self.engine.begin() as connection:
            connection.execute(text("DELETE FROM applications WHERE id='application-b'"))
        self._migrate(PARENT_REVISION, downgrade=True)
        self.assertIn(("job_id", "profile_id"), self._unique_column_sets())
        self.assertNotIn(("job_id", "profile_id", "route_id"), self._unique_column_sets())
        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
                PARENT_REVISION,
            )
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO applications "
                "(id,job_id,route_id,profile_id,profile_version,state,target,fact_ids,trace,"
                "document_version,confirmation,created_at,submitted_at) "
                "VALUES ('application-c','job','route-b','fixture','v1','PREPARED','MOCK',"
                "'[]','[]',1,NULL,'2026-12-03T00:00:00Z',NULL)"
            ))


if __name__ == "__main__":
    unittest.main()
