"""Bounded same-connection selected-job authority for outreach writes."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import delete, insert, select, update

from packages.persistence import models as m
from packages.persistence.job_selection_authority import selected_job_authority
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from tests.integration.test_spine import PROFILE
from fixtures.mock_server import fixture_server


class JobSelectionAuthority395Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.url = f"sqlite:///{(root / 'authority.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile(dict(deepcopy(PROFILE), id="other-profile",
                                     name="Other Fixture", email="other@example.test"))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job_id = self.store.jobs("fixture")[0]["id"]

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _authority(self, profile_id="fixture", job_id=None):
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                result = selected_job_authority(
                    self.store, connection, profile_id, job_id or self.job_id)
            finally:
                connection.rollback()
        return result

    def test_current_selection_uses_canonical_store_projection_on_one_connection(self):
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            connection.execute(update(m.companies).where(
                m.companies.c.id == select(m.jobs.c.company_id).where(
                    m.jobs.c.id == self.job_id).scalar_subquery()
            ).values(name="Renamed Fixture Employer"))
            # A repository must not silently escape the protected transaction
            # by opening a second connection while the profile lock is held.
            with patch.object(self.store.engine, "connect",
                              side_effect=AssertionError("opened an independent connection")):
                selected = selected_job_authority(
                    self.store, connection, "fixture", self.job_id)
            connection.commit()

        expected = self.store.job(self.job_id, profile_id="fixture")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["canonical_job_id"], expected["canonical_job_id"])
        self.assertEqual(selected["company_id"], expected["company_id"])
        self.assertEqual(selected["company_name"], "Renamed Fixture Employer")
        self.assertEqual(selected["company_name"], expected["company_name"])
        self.assertEqual(selected["title"], expected["title"])
        self.assertEqual(selected["description_text"], expected["description_text"])
        self.assertEqual(selected["match"]["profile_version"], self.store.profile("fixture")["version"])
        self.assertEqual(selected["application_url"], expected["application_url"])
        self.assertEqual(selected["routes"], expected["routes"])
        self.assertNotIn("postings", selected)

    def test_missing_foreign_or_routeless_selection_has_no_authority(self):
        with self.store.engine.connect() as connection:
            self.assertIsNone(selected_job_authority(
                self.store, connection, "fixture", self.job_id))
        self.assertIsNone(self._authority(profile_id="missing-profile"))
        self.assertIsNone(self._authority(profile_id="other-profile"))
        self.assertIsNone(self._authority(job_id="missing-job"))

        with self.store.engine.begin() as connection:
            connection.execute(delete(m.routes).where(m.routes.c.job_id == self.job_id))
        self.assertIsNone(self._authority())

    def test_only_one_match_for_the_exact_current_profile_version_is_authoritative(self):
        profile = self.store.profile("fixture")
        with self.store.engine.begin() as connection:
            current = dict(connection.execute(select(m.matches).where(
                m.matches.c.job_id == self.job_id,
                m.matches.c.profile_id == "fixture",
                m.matches.c.profile_version == profile["version"],
            )).mappings().one())
            connection.execute(delete(m.matches).where(
                m.matches.c.job_id == self.job_id,
                m.matches.c.profile_id == "fixture",
            ))
            connection.execute(insert(m.matches).values(
                **dict(current, id="stale-match-version", profile_version="older-version")))
        self.assertIsNone(self._authority())

        with self.store.engine.begin() as connection:
            connection.execute(delete(m.matches).where(
                m.matches.c.job_id == self.job_id,
                m.matches.c.profile_id == "fixture",
            ))
            current["id"] = "current-match-one"
            connection.execute(insert(m.matches).values(**current))
            duplicate = dict(current, id="current-match-two")
            connection.execute(insert(m.matches).values(**duplicate))
        self.assertIsNone(self._authority())


if __name__ == "__main__":
    unittest.main()
