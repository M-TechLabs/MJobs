"""Source locale coverage is explicit and does not fill unknown job facts."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.sources.collect import collect_source
from services.discovery.sources.errors import SourceError
from services.discovery.search_semantics import evaluate_search
from services.discovery.sources.arbeitnow import Arbeitnow


FIXTURE = Path(__file__).parents[1] / "fixtures" / "arbeitnow.json"
EXPECTED_LOCALE = {
    "version": 1,
    "country": "PARTIAL",
    "currency": "UNSUPPORTED",
    "remote": "PARTIAL",
}


class SourceLocaleCapabilities404Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-source-locale-404-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'locale.db').as_posix()}")
        self.store.migrate()
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_configured_source_projection_and_locale_facts_are_truthful(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        with patch("services.discovery.sources.arbeitnow.SourceTransport.__init__",
                   side_effect=AssertionError("source configuration/readback must not fetch")):
            configured = self.client.put("/sources", json={
                "provider": "arbeitnow", "tenant": "default",
            })
            self.assertEqual(configured.status_code, 200, configured.text)
            rows = self.client.get("/sources")
            self.assertEqual(rows.status_code, 200, rows.text)

            configured_rows = {row["provider"]: row for row in rows.json()["sources"]}
            arbeitnow = configured_rows["arbeitnow"]
            self.assertEqual(arbeitnow["id"], identity("arbeitnow", "default"))
            self.assertEqual(arbeitnow["capabilities"]["locale_metadata"], EXPECTED_LOCALE)
            self.assertTrue(arbeitnow["capabilities"]["remote_metadata"])
            self.assertFalse(arbeitnow["capabilities"]["salary"])

            # A configured adapter without the new optional declaration remains
            # readable and is not mislabeled UNSUPPORTED.
            remotive_configured = self.client.put("/sources", json={
                "provider": "remotive", "tenant": "default",
            })
            self.assertEqual(remotive_configured.status_code, 200, remotive_configured.text)
            remotive_rows = self.client.get("/sources").json()["sources"]
            remotive = next(row for row in remotive_rows if row["provider"] == "remotive")
            self.assertNotIn("locale_metadata", remotive["capabilities"])

            adapter = Arbeitnow()
            uk_raw = next(row for row in fixture["data"] if row["slug"] == "support-engineer-london-1002")
            uk_job = adapter.normalize(deepcopy(uk_raw))
            self.assertEqual(uk_job["attributes"]["country"], "GB")
            self.assertEqual(uk_job["remote_type"], "HYBRID")
            self.assertIsNone(uk_job["attributes"]["salary_currency"])
            self.assertEqual(uk_job["attributes"]["salary_source"], "UNKNOWN")

            uk_search = {
                "countries": ["GB"], "work_arrangements": ["HYBRID"],
            }
            self.assertTrue(evaluate_search(uk_search, {
                "title": uk_job["title"], "company": uk_job["attributes"]["company_name"],
                "location": uk_job["location"], "remote_type": uk_job["remote_type"],
                "skills": uk_job["skills"], "attributes": uk_job["attributes"],
            })["matched"])
            self.assertIn("REMOTE_REQUIRED", evaluate_search({"remote": "REQUIRED"}, {
                "title": uk_job["title"], "company": uk_job["attributes"]["company_name"],
                "location": uk_job["location"], "remote_type": uk_job["remote_type"],
                "skills": uk_job["skills"], "attributes": uk_job["attributes"],
            })["reasons"])

            # Berlin plus a remote flag is not proof of a Germany-only remote
            # scope; region-targeted search stays unmatched with null country.
            berlin_raw = next(row for row in fixture["data"] if row["slug"] == "senior-python-engineer-berlin-1001")
            berlin_job = adapter.normalize(deepcopy(berlin_raw))
            self.assertIsNone(berlin_job["attributes"]["country"])
            self.assertEqual(berlin_job["attributes"]["remote_regions"], [])
            result = evaluate_search({"remote_regions": ["DE"]}, {
                "title": berlin_job["title"], "company": berlin_job["attributes"]["company_name"],
                "location": berlin_job["location"], "remote_type": berlin_job["remote_type"],
                "skills": berlin_job["skills"], "attributes": berlin_job["attributes"],
            })
            self.assertFalse(result["matched"])
            self.assertIn("REMOTE_REGION_MISMATCH", result["reasons"])

        # Existing persisted capability payloads without locale metadata remain
        # readable through GET /sources and retain their legacy shape.
        source_id = identity("arbeitnow", "default")
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(
                m.job_sources.select().where(m.job_sources.c.id == source_id)
            ).mappings().one())
            legacy_capabilities = dict(row["capabilities"])
            legacy_capabilities.pop("locale_metadata", None)
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id)
                               .values(capabilities=legacy_capabilities))
        legacy_rows = self.client.get("/sources").json()["sources"]
        legacy = next(row for row in legacy_rows if row["id"] == source_id)
        self.assertNotIn("locale_metadata", legacy["capabilities"])
        self.assertEqual(legacy["capabilities"]["strategy"], "PUBLIC_JSON")

        # Only the new display key may be absent on a legacy row. Existing
        # capability mismatches still fail before the injected transport runs.
        calls = []
        body = {"data": [next(row for row in fixture["data"]
                               if row["slug"] == "support-engineer-london-1002")]}
        def respond(request):
            calls.append(str(request.url))
            self.assertEqual(str(request.url), "https://www.arbeitnow.com/api/job-board-api")
            return httpx.Response(200, json=body)

        stale_capabilities = dict(legacy_capabilities)
        stale_capabilities["remote_metadata"] = False
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id)
                               .values(capabilities=stale_capabilities))
        with self.assertRaisesRegex(SourceError, "^SOURCE_CHANGED$"):
            collect_source(self.store, source_id, None, refresh_matches=False,
                           transport=httpx.MockTransport(respond))
        self.assertEqual(calls, [])

        # JSON booleans and integers compare equal in Python, but are distinct
        # persisted JSON values. Neither a malformed current declaration nor a
        # type-mutated legacy capability may authorize collection.
        typed_legacy_capabilities = dict(legacy_capabilities)
        typed_legacy_capabilities["remote_metadata"] = 1
        malformed_capabilities = dict(arbeitnow["capabilities"])
        malformed_locale = dict(malformed_capabilities["locale_metadata"])
        malformed_locale["version"] = True
        malformed_capabilities["locale_metadata"] = malformed_locale
        for candidate in (typed_legacy_capabilities, malformed_capabilities):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id)
                                   .values(capabilities=candidate))
            with self.assertRaisesRegex(SourceError, "^SOURCE_CHANGED$"):
                collect_source(self.store, source_id, None, refresh_matches=False,
                               transport=httpx.MockTransport(respond))
            self.assertEqual(calls, [])

        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id)
                               .values(capabilities=legacy_capabilities))
        collected = collect_source(self.store, source_id, None, refresh_matches=False,
                                   transport=httpx.MockTransport(respond))
        self.assertEqual(collected["jobs_seen"], 1)
        self.assertEqual(calls, ["https://www.arbeitnow.com/api/job-board-api"])


if __name__ == "__main__":
    unittest.main()
