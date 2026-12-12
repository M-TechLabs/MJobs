"""SQLite application readback proof for MJ-REQ-147 route binding."""

import unittest

from sqlalchemy import func, select

from packages.persistence import models as m


class ApplicationDestination147Tests(unittest.TestCase):
    def test_prepared_application_and_concrete_route_survive_store_reopen(self):
        # Import the fixture only inside this test so pytest does not collect
        # every test method from its TestCase a second time.
        from tests.integration.test_application_prepare_route_binding import (
            ApplicationPrepareRouteBindingTests,
        )

        fixture = ApplicationPrepareRouteBindingTests(
            methodName="test_route_selects_matching_ats_adapter_and_broken_extension_fails_closed",
        )
        try:
            fixture.setUp()
            fixture.prepare_route_a()
            database_url = fixture.store.url
            application_id = fixture.application_id
            job_id = fixture.job_id
            profile_id = "fixture"
            route_id = fixture.route_a
            fixture.client.close()
            fixture.store.engine.dispose()

            from packages.persistence.store import Store
            reopened = Store(database_url)
            try:
                rows = reopened.applications(profile_id)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["id"], application_id)
                self.assertEqual(rows[0]["job_id"], job_id)
                self.assertEqual(rows[0]["profile_id"], profile_id)
                self.assertEqual(rows[0]["route_id"], route_id)
                with reopened.engine.connect() as connection:
                    count = connection.execute(select(func.count()).select_from(
                        m.applications).where(m.applications.c.profile_id == profile_id),
                    ).scalar_one()
                    self.assertEqual(count, 1)
            finally:
                reopened.engine.dispose()
        finally:
            # setUp registers each cleanup immediately, so this also closes
            # resources if any later setup step or assertion raises.
            fixture.doCleanups()
