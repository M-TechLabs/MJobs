"""The audit_events scan index is one additive head on top of the main head (SQLite)."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from packages.persistence.store import Store


MIGRATION = "20261222au01"
PARENT = "20261221cp01"
INDEX = "ix_audit_events_action_entity_timestamp"


class AuditEventsScanIndexMigrationTests(unittest.TestCase):
    def _config(self, url):
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        return config

    def test_single_head_chains_on_main_head_and_adds_then_removes_index(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'audit-index.db').as_posix()}"
            config = self._config(url)
            script = ScriptDirectory.from_config(config)
            heads = script.get_heads()
            self.assertEqual(len(heads), 1)
            self.assertIn(MIGRATION, {
                revision.revision
                for revision in script.walk_revisions(base="base", head=heads[0])
            })
            self.assertEqual(script.get_revision(MIGRATION).down_revision, PARENT)

            engine = create_engine(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, "head")
                    indexes = {index["name"]: index for index in inspect(engine).get_indexes("audit_events")}
                    self.assertEqual(indexes[INDEX]["column_names"], ["action", "entity_id", "timestamp"])

                    command.downgrade(config, PARENT)
                    names = {index["name"] for index in inspect(engine).get_indexes("audit_events")}
                    self.assertNotIn(INDEX, names)
                    with engine.connect() as connection:
                        self.assertEqual(
                            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
                            PARENT,
                        )
            finally:
                engine.dispose()

    def test_fresh_metadata_schema_matches_migration_index(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'audit-index-metadata.db').as_posix()}"
            store = Store(url)
            try:
                store.migrate()
                indexes = {index["name"]: index for index in inspect(store.engine).get_indexes("audit_events")}
                self.assertIn(INDEX, indexes)
                self.assertEqual(indexes[INDEX]["column_names"], ["action", "entity_id", "timestamp"])
            finally:
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
