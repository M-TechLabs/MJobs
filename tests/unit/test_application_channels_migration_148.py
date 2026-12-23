"""Migration keeps existing applications and permits distinct channel rows."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


PARENT_REVISION = "20261221cp01"
TARGET_REVISION = "20261223ac01"


class DistinctApplicationChannelMigrationTests(unittest.TestCase):
    def _config(self, url):
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        return config

    def _migrate(self, config, url, revision, *, downgrade=False):
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
            if downgrade:
                command.downgrade(config, revision)
            else:
                command.upgrade(config, revision)

    def _insert(self, connection, sql, parameters=None):
        connection.execute(text(sql), parameters or {})

    def test_upgrade_tracks_distinct_channels_and_downgrade_refuses_data_loss(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-channel-migration-") as directory:
            url = f"sqlite:///{(Path(directory) / 'channels.db').as_posix()}"
            config = self._config(url)
            self._migrate(config, url, PARENT_REVISION)
            engine = create_engine(url)
            try:
                with engine.begin() as connection:
                    self._insert(connection, (
                        "INSERT INTO career_profiles (id,name,email,version) VALUES "
                        "('fixture','Fixture Person','fixture@example.test','v1')"
                    ))
                    self._insert(connection, (
                        "INSERT INTO companies (id,name,domain) VALUES "
                        "('company','Fixture Company','fixture.example.test')"
                    ))
                    self._insert(connection, (
                        "INSERT INTO canonical_jobs "
                        "(id,company_id,requisition,title,description,skills,location,"
                        "remote_type,attributes) VALUES "
                        "('job','company','REQ-1','Fixture Engineer','Controlled fixture',"
                        "'[]','Remote','REMOTE','{}')"
                    ))
                    for route_id, provider, requisition in (
                        ("route-a", "mock-ats", "CH-1"),
                        ("route-b", "mock-ats", "CH-2"),
                    ):
                        self._insert(connection, (
                            "INSERT INTO application_routes "
                            "(id,job_id,company_id,provider,tenant,requisition,url) VALUES "
                            "(:id,'job','company',:provider,'example',:requisition,:url)"
                        ), {
                            "id": route_id, "provider": provider,
                            "requisition": requisition,
                            "url": f"https://fixture.example.test/apply/{requisition}",
                        })
                    self._insert(connection, (
                        "INSERT INTO applications "
                        "(id,job_id,route_id,profile_id,profile_version,state,target,"
                        "fact_ids,trace,document_version,confirmation,created_at,submitted_at) "
                        "VALUES ('application-a','job','route-a','fixture','v1','PREPARED',"
                        "'MOCK','[]','[]',1,NULL,'2026-12-01T00:00:00Z',NULL)"
                    ))
                    self._insert(connection, (
                        "INSERT INTO documents "
                        "(id,application_id,kind,version,profile_version,files,fact_ids,"
                        "sha256,template,created_at,generation_model,generation_context) "
                        "VALUES ('document-a','application-a','resume',1,'v1','{}','[]',"
                        "'{}','fixture','2026-12-01T00:00:00Z',NULL,NULL)"
                    ))
                    self._insert(connection, (
                        "INSERT INTO application_attempts "
                        "(id,application_id,state,steps,started_at) VALUES "
                        "('attempt-a','application-a','FAILED','[]','2026-12-01T00:00:00Z')"
                    ))

                self._migrate(config, url, TARGET_REVISION)
                inspector = inspect(engine)
                uniques = {
                    tuple(item["column_names"])
                    for item in inspector.get_unique_constraints("applications")
                }
                self.assertIn(("job_id", "profile_id", "route_id"), uniques)
                self.assertNotIn(("job_id", "profile_id"), uniques)
                with engine.begin() as connection:
                    self.assertEqual(
                        connection.execute(text(
                            "SELECT id, route_id FROM applications ORDER BY id"
                        )).all(),
                        [("application-a", "route-a")],
                    )
                    self.assertEqual(
                        connection.execute(text(
                            "SELECT application_id FROM documents WHERE id='document-a'"
                        )).scalar_one(),
                        "application-a",
                    )
                    self.assertEqual(
                        connection.execute(text(
                            "SELECT application_id FROM application_attempts "
                            "WHERE id='attempt-a'"
                        )).scalar_one(),
                        "application-a",
                    )
                    self._insert(connection, (
                        "INSERT INTO applications "
                        "(id,job_id,route_id,profile_id,profile_version,state,target,"
                        "fact_ids,trace,document_version,confirmation,created_at,submitted_at) "
                        "VALUES ('application-b','job','route-b','fixture','v1','PREPARED',"
                        "'MOCK','[]','[]',1,NULL,'2026-12-02T00:00:00Z',NULL)"
                    ))
                with self.assertRaises(IntegrityError), engine.begin() as connection:
                    self._insert(connection, (
                        "INSERT INTO applications "
                        "(id,job_id,route_id,profile_id,profile_version,state,target,"
                        "fact_ids,trace,document_version,confirmation,created_at,submitted_at) "
                        "VALUES ('application-dup','job','route-b','fixture','v1','PREPARED',"
                        "'MOCK','[]','[]',1,NULL,'2026-12-03T00:00:00Z',NULL)"
                    ))

                with self.assertRaisesRegex(
                        RuntimeError, "Refusing to discard separately tracked"
                ):
                    self._migrate(config, url, PARENT_REVISION, downgrade=True)
                with engine.connect() as connection:
                    self.assertEqual(
                        connection.execute(text(
                            "SELECT version_num FROM alembic_version"
                        )).scalar_one(),
                        TARGET_REVISION,
                    )
                    self.assertEqual(
                        connection.execute(text(
                            "SELECT COUNT(*) FROM applications"
                        )).scalar_one(),
                        2,
                    )
                with engine.begin() as connection:
                    self._insert(connection, (
                        "DELETE FROM applications WHERE id='application-b'"
                    ))
                self._migrate(config, url, PARENT_REVISION, downgrade=True)
                uniques = {
                    tuple(item["column_names"])
                    for item in inspect(engine).get_unique_constraints("applications")
                }
                self.assertIn(("job_id", "profile_id"), uniques)
                self.assertNotIn(("job_id", "profile_id", "route_id"), uniques)
                with engine.connect() as connection:
                    self.assertEqual(
                        connection.execute(text(
                            "SELECT id FROM applications"
                        )).scalar_one(),
                        "application-a",
                    )
                    self.assertEqual(
                        connection.execute(text(
                            "SELECT version_num FROM alembic_version"
                        )).scalar_one(),
                        PARENT_REVISION,
                    )
                with self.assertRaises(IntegrityError), engine.begin() as connection:
                    self._insert(connection, (
                        "INSERT INTO applications "
                        "(id,job_id,route_id,profile_id,profile_version,state,target,"
                        "fact_ids,trace,document_version,confirmation,created_at,submitted_at) "
                        "VALUES ('application-b','job','route-b','fixture','v1','PREPARED',"
                        "'MOCK','[]','[]',1,NULL,'2026-12-02T00:00:00Z',NULL)"
                    ))
                self._migrate(config, url, TARGET_REVISION)
                with engine.connect() as connection:
                    self.assertEqual(
                        connection.execute(text(
                            "SELECT version_num FROM alembic_version"
                        )).scalar_one(),
                        TARGET_REVISION,
                    )
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
