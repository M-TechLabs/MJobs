"""Profile-specific company source priorities migrate without fake history."""
import tempfile
import unittest
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text

from packages.persistence import models as m


class CompanySourceProfilePriorityMigrationTests(unittest.TestCase):
    def _config(self, url):
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        return config

    def _legacy(self, engine):
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO career_profiles (id,name,email,version) VALUES "
                                    "('profile','Profile','p@example.test','v1')"))
            connection.execute(text("INSERT INTO companies (id,name,domain) VALUES "
                                    "('company','Employer','employer.example')"))
            connection.execute(text("INSERT INTO company_job_sources "
                "(id,company_id,provider,tenant,endpoint,discovered_automatically,priority) VALUES "
                "('source','company','rss','tenant','https://employer.example/feed',1,'HIGH')"))

    def test_upgrade_does_not_backfill_global_priority_and_empty_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'empty.db').as_posix()}"
            engine = create_engine(url)
            try:
                command.upgrade(self._config(url), "20261220st02")
                self._legacy(engine)
                command.upgrade(self._config(url), "head")
                with engine.connect() as connection:
                    self.assertEqual(connection.execute(select(m.company_source_profile_priorities)).all(), [])
                command.downgrade(self._config(url), "20261220st02")
            finally:
                engine.dispose()

    def test_populated_profile_priority_refuses_downgrade_and_preserves_row(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'populated.db').as_posix()}"
            engine = create_engine(url)
            try:
                command.upgrade(self._config(url), "20261220st02")
                self._legacy(engine)
                command.upgrade(self._config(url), "head")
                with engine.begin() as connection:
                    connection.execute(m.company_source_profile_priorities.insert().values(
                        id="priority", profile_id="profile", company_source_id="source",
                        priority="HIGH", score=75, reason="SCORE_HIGH", evidence={"sample": True},
                        evaluated_at="2026-12-21T00:00:00Z"))
                with self.assertRaisesRegex(RuntimeError, "Refusing to discard profile-specific company source priorities"):
                    command.downgrade(self._config(url), "20261220st02")
                with engine.connect() as connection:
                    row = connection.execute(select(m.company_source_profile_priorities)).mappings().one()
                    self.assertEqual(row["id"], "priority")
                    self.assertEqual(row["priority"], "HIGH")
                    self.assertEqual(row["evidence"], {"sample": True})
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
