"""The frozen admission migration stays in parity with its private store schema."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from services.ai.shared_admission_store import _metadata as admission_metadata


ROOT = Path(__file__).resolve().parents[2]
REVISION = "20261213ai01"
PREVIOUS_REVISION = "20261212sc01"
EXPECTED_TABLES = {
    "ai_admission_scope_locks",
    "ai_admission_leases",
    "ai_admission_lease_scopes",
    "ai_admission_rate_windows",
}


class SharedAIAdmissionMigrationTests(unittest.TestCase):
    def _database(self, directory, name):
        path = (Path(directory) / name).as_posix()
        url = f"sqlite:///{path}"
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        engine = create_engine(url)
        return url, config, engine

    def _assert_schema_parity(self, engine):
        self.assertEqual(set(admission_metadata.tables), EXPECTED_TABLES)
        inspector = inspect(engine)
        self.assertTrue(EXPECTED_TABLES.issubset(set(inspector.get_table_names())))
        for table_name in EXPECTED_TABLES:
            expected = admission_metadata.tables[table_name]
            actual_columns = {
                column["name"]: column for column in inspector.get_columns(table_name)
            }
            self.assertEqual(set(actual_columns), {column.name for column in expected.columns})
            for column in expected.columns:
                actual = actual_columns[column.name]
                self.assertEqual(actual["nullable"], column.nullable, (table_name, column.name))
                self.assertIs(actual["type"]._type_affinity, column.type._type_affinity,
                              (table_name, column.name))
                if hasattr(column.type, "length"):
                    self.assertEqual(actual["type"].length, column.type.length,
                                     (table_name, column.name))
            actual_pk = inspector.get_pk_constraint(table_name)["constrained_columns"]
            expected_pk = [column.name for column in expected.primary_key.columns]
            self.assertEqual(actual_pk, expected_pk, table_name)

        actual_indexes = {
            (index["name"], tuple(index["column_names"]))
            for table in ("ai_admission_leases", "ai_admission_lease_scopes")
            for index in inspector.get_indexes(table)
        }
        self.assertEqual(actual_indexes, {
            ("ix_ai_admission_leases_state_expires_at", ("state", "expires_at")),
            ("ix_ai_admission_lease_scopes_scope_key", ("scope_key",)),
        })

    def test_empty_install_upgrade_matches_private_store_schema_and_downgrades(self):
        with tempfile.TemporaryDirectory() as directory:
            url, config, engine = self._database(directory, "fresh.db")
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, "head")
                    self._assert_schema_parity(engine)
                    command.downgrade(config, PREVIOUS_REVISION)
                    self.assertFalse(EXPECTED_TABLES.intersection(inspect(engine).get_table_names()))
            finally:
                engine.dispose()

    def test_existing_sc01_install_upgrades_to_admission_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            url, config, engine = self._database(directory, "existing.db")
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, PREVIOUS_REVISION)
                    command.upgrade(config, REVISION)
                    self._assert_schema_parity(engine)
            finally:
                engine.dispose()

    def test_downgrade_refuses_active_and_dispatched_ledger_before_dropping(self):
        with tempfile.TemporaryDirectory() as directory:
            url, config, engine = self._database(directory, "protected.db")
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, REVISION)
                    with engine.begin() as connection:
                        for token, state in (("active-token", "active"),
                                             ("dispatched-token", "dispatched")):
                            connection.execute(text(
                                "INSERT INTO ai_admission_leases "
                                "(owner_token, workspace_key, provider_key, expires_at, state) "
                                "VALUES (:token, :workspace, :provider, :expires, :state)"
                            ), {"token": token, "workspace": "w" * 64,
                                "provider": "p" * 64, "expires": 123.0, "state": state})
                    with self.assertRaisesRegex(RuntimeError, "active or dispatched"):
                        command.downgrade(config, PREVIOUS_REVISION)
                    self._assert_schema_parity(engine)
                    with engine.connect() as connection:
                        rows = connection.execute(text(
                            "SELECT owner_token, state FROM ai_admission_leases ORDER BY owner_token"
                        )).all()
                    self.assertEqual(rows, [
                        ("active-token", "active"),
                        ("dispatched-token", "dispatched"),
                    ])
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
