"""The score-availability migration preserves measured zero and sealed history."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select

from packages.persistence import models as m
from services.audit_history import record_match_scored


PREDECESSOR = "20261214am01"
REVISION = "20261214ms01"


class JobMatchScoreMigrationTests(unittest.TestCase):
    def _config(self, url):
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        return config

    def _seed(self, engine):
        coverage = {
            "eligible-int": {
                "covered_weight": 0, "possible_weight": 0, "percentage": 0,
            },
            "eligible-float": {
                "covered_weight": 0.0, "possible_weight": 0.0, "percentage": 0.0,
            },
            "measured-zero": {
                "covered_weight": 0.0, "possible_weight": 0.25, "percentage": 0.0,
            },
            "bool-values": {
                "covered_weight": False, "possible_weight": False, "percentage": False,
            },
            "string-values": {
                "covered_weight": "0", "possible_weight": "0", "percentage": "0",
            },
            "mismatched-percentage": {
                "covered_weight": 0.0, "possible_weight": 0.0, "percentage": 100.0,
            },
            "no-evidence": None,
        }
        with engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="score-migration-company", name="Synthetic Employer", domain="example.test"))
            connection.execute(m.profiles.insert().values(
                id="score-migration-profile", name="Synthetic Profile",
                email="score-migration@example.test", version="profile-v1"))
            for key, skill_coverage in coverage.items():
                job_id = f"score-migration-{key}"
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id="score-migration-company", requisition=key,
                    title="Synthetic Role", description="Synthetic migration fixture",
                    skills=[], location="Unknown", remote_type="UNKNOWN", attributes={},
                ))
                components = {"method": "synthetic-migration-fixture"}
                if skill_coverage is not None:
                    components["skill_evidence_coverage"] = skill_coverage
                connection.execute(m.matches.insert().values(
                    id=f"score-match-{key}", job_id=job_id,
                    profile_id="score-migration-profile", profile_version="profile-v1",
                    score=0.0, missing=[], components=components,
                ))
            record_match_scored(
                connection, "score-migration-profile", "score-migration-eligible-int", "profile-v1",
            )
            sealed_audit = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == "score-migration-profile",
                m.audit.c.action == "MATCH_SCORED",
            )).mappings().one()
        return coverage, dict(sealed_audit)

    def test_backfill_only_conclusive_zero_denominators_and_refuse_lossy_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'scores.db').as_posix()}"
            config = self._config(url)
            engine = create_engine(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, PREDECESSOR)
                    coverage, sealed_audit = self._seed(engine)
                    command.upgrade(config, REVISION)

                    with engine.connect() as connection:
                        rows = {
                            row["id"].removeprefix("score-match-"): dict(row)
                            for row in connection.execute(select(m.matches)).mappings()
                        }
                        for key in ("eligible-int", "eligible-float"):
                            self.assertIsNone(rows[key]["score"])
                            expected = {
                                **coverage[key], "percentage": None,
                            }
                            self.assertEqual(
                                rows[key]["components"]["skill_evidence_coverage"], expected,
                            )
                            self.assertEqual(rows[key]["components"]["method"],
                                             "synthetic-migration-fixture")
                        for key in (
                            "measured-zero", "bool-values", "string-values",
                            "mismatched-percentage", "no-evidence",
                        ):
                            self.assertEqual(rows[key]["score"], 0.0)
                            if coverage[key] is None:
                                self.assertNotIn("skill_evidence_coverage", rows[key]["components"])
                            else:
                                self.assertEqual(
                                    rows[key]["components"]["skill_evidence_coverage"], coverage[key],
                                )
                        current_audit = dict(connection.execute(select(m.audit).where(
                            m.audit.c.id == sealed_audit["id"],
                        )).mappings().one())
                        self.assertEqual(current_audit, sealed_audit)

                    with self.assertRaisesRegex(RuntimeError, "Refusing"):
                        command.downgrade(config, PREDECESSOR)
                    with engine.connect() as connection:
                        self.assertIsNone(connection.execute(select(m.matches.c.score).where(
                            m.matches.c.id == "score-match-eligible-int",
                        )).scalar_one())
                        self.assertEqual(connection.execute(select(m.audit).where(
                            m.audit.c.id == sealed_audit["id"],
                        )).mappings().one(), sealed_audit)
            finally:
                engine.dispose()

    def test_empty_upgrade_preserves_match_index_and_downgrades_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'empty.db').as_posix()}"
            config = self._config(url)
            engine = create_engine(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, PREDECESSOR)
                    before_indexes = {row["name"] for row in inspect(engine).get_indexes("job_matches")}
                    command.upgrade(config, REVISION)
                    with engine.connect() as connection:
                        score_column = next(
                            column for column in inspect(connection).get_columns("job_matches")
                            if column["name"] == "score"
                        )
                        self.assertTrue(score_column["nullable"])
                        self.assertEqual(connection.execute(select(m.matches)).all(), [])
                    after_indexes = {row["name"] for row in inspect(engine).get_indexes("job_matches")}
                    self.assertEqual(after_indexes, before_indexes)
                    command.downgrade(config, PREDECESSOR)
                    restored_score = next(
                        column for column in inspect(engine).get_columns("job_matches")
                        if column["name"] == "score"
                    )
                    self.assertFalse(restored_score["nullable"])
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
