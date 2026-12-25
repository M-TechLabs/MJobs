"""PostgreSQL behavior of the audit_events company-scan index migration."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from tests.integration.test_lever_form_review_flow import _disposable_postgres_url

POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")
MIGRATION = "20261222au01"
PARENT = "20261221cp01"
INDEX = "ix_audit_events_action_entity_timestamp"


@unittest.skipUnless(POSTGRES_URL, "Set MJOBS_TEST_POSTGRES_URL to a disposable loopback mjobs_test database")
class AuditEventsScanIndexMigrationPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        url = _disposable_postgres_url(POSTGRES_URL)
        self.schema = "mjobs_audit_index_" + uuid4().hex
        self.admin = create_engine(url)
        self.addCleanup(self._drop_schema)
        with self.admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        scoped = url.update_query_dict({
            "options": "-csearch_path=" + self.schema + " -cstatement_timeout=60000",
        })
        self.database_url = scoped.render_as_string(hide_password=False)
        root = Path(__file__).resolve().parents[2]
        self.config = Config(str(root / "alembic.ini"))
        self.config.set_main_option("script_location", str(root / "migrations"))
        self.config.set_main_option("sqlalchemy.url", self.database_url.replace("%", "%%"))
        self.engine = create_engine(self.database_url)
        self.addCleanup(self.engine.dispose)

    def _drop_schema(self):
        try:
            with self.admin.begin() as connection:
                connection.execute(text('DROP SCHEMA IF EXISTS "' + self.schema + '" CASCADE'))
        finally:
            self.admin.dispose()

    def _migrate(self, action, revision="head"):
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            if action == "upgrade":
                command.upgrade(self.config, revision)
            else:
                command.downgrade(self.config, revision)

    def _indexes(self):
        return {index["name"]: index for index in inspect(self.engine).get_indexes("audit_events")}

    def test_upgrade_head_creates_index_and_downgrade_to_parent_removes_it(self):
        script = ScriptDirectory.from_config(self.config)
        heads = script.get_heads()
        self.assertEqual(len(heads), 1)
        revisions = {revision.revision for revision in script.walk_revisions()}
        self.assertIn(MIGRATION, revisions)
        self.assertEqual(script.get_revision(MIGRATION).down_revision, PARENT)

        self._migrate("upgrade", "head")
        indexes = self._indexes()
        self.assertIn(INDEX, indexes)
        self.assertEqual(indexes[INDEX]["column_names"], ["action", "entity_id", "timestamp"])

        self._migrate("downgrade", PARENT)
        self.assertNotIn(INDEX, self._indexes())
        with self.engine.connect() as connection:
            self.assertEqual(
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
                PARENT,
            )

        self._migrate("upgrade", "head")
        self.assertIn(INDEX, self._indexes())


if __name__ == "__main__":
    unittest.main()
