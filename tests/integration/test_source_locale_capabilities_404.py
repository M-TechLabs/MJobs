"""Source locale coverage is explicit and does not fill unknown job facts."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import insert, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.discovery.sources.collect import collect_source
from services.discovery.sources.errors import SourceError
from services.discovery.search_semantics import evaluate_search
from services.discovery.sources.arbeitnow import Arbeitnow
from services.discovery.sources.remoteok import RemoteOK
from services.discovery.sources.wwr import WeWorkRemotely


FIXTURE = Path(__file__).parents[1] / "fixtures" / "arbeitnow.json"
EXPECTED_LOCALE = {
    "version": 1,
    "country": "PARTIAL",
    "currency": "UNSUPPORTED",
    "remote": "PARTIAL",
}
EXPECTED_REMOTEOK_LOCALE = {
    "version": 1,
    "country": "PARTIAL",
    "currency": "PARTIAL",
    "remote": "PARTIAL",
}
EXPECTED_WWR_LOCALE = {
    "version": 1,
    "country": "PARTIAL",
    "currency": "PARTIAL",
    "remote": "PARTIAL",
}
EXPECTED_TESTEDRECRUITS_LOCALE = {
    "version": 1,
    "country": "UNSUPPORTED",
    "currency": "UNSUPPORTED",
    "remote": "UNSUPPORTED",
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
        self.store.save_profile({
            "id": "fixture", "name": "Locale Fixture",
            "email": "locale-fixture@example.test", "facts": [],
        })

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

    def test_saved_search_readback_rejects_unsupported_provider_country(self):
        for payload in (
            {"provider": "arbeitnow", "tenant": "default"},
            {"provider": "remoteok", "tenant": "default"},
            {"provider": "wwr", "tenant": "default"},
            {"provider": "testedrecruits", "tenant": "7/acme-company"},
        ):
            configured = self.client.put("/sources", json=payload)
            self.assertEqual(configured.status_code, 200, configured.text)

        rows = {row["provider"]: row for row in
                self.client.get("/sources").json()["sources"]}
        self.assertEqual(rows["arbeitnow"]["capabilities"]["locale_metadata"], EXPECTED_LOCALE)
        self.assertEqual(
            rows["remoteok"]["capabilities"]["locale_metadata"], EXPECTED_REMOTEOK_LOCALE)
        self.assertEqual(rows["wwr"]["capabilities"]["locale_metadata"], EXPECTED_WWR_LOCALE)
        self.assertEqual(
            rows["testedrecruits"]["capabilities"]["locale_metadata"],
            EXPECTED_TESTEDRECRUITS_LOCALE)
        # The declarations shown through the normal source readback are the
        # same ones each adapter declares, so the matrix cannot silently drift.
        self.assertEqual(Arbeitnow().capabilities().as_dict()["locale_metadata"],
                         EXPECTED_LOCALE)
        self.assertEqual(RemoteOK().capabilities().as_dict()["locale_metadata"],
                         EXPECTED_REMOTEOK_LOCALE)
        self.assertEqual(WeWorkRemotely().capabilities().as_dict()["locale_metadata"],
                         EXPECTED_WWR_LOCALE)

        # A non-US Remote OK row keeps its exact raw location and projects only
        # the explicit Canada restriction and explicit U.S.-dollar salary.
        remoteok_job = RemoteOK().normalize({
            "id": "locale-ca-1", "position": "Platform Engineer",
            "company": "Synthetic Locale Co",
            "description": "Build and operate reliable distributed systems.",
            "location": "Canada Only", "salary_min": 120000, "salary_max": 150000,
            "apply_url": "https://remoteok.com/remote-jobs/locale-ca-1",
            "date": "2026-11-01T00:00:00+00:00", "tags": ["python"],
        })
        self.assertEqual(remoteok_job["location"], "Canada Only")
        self.assertEqual(remoteok_job["attributes"]["country"], "CA")
        self.assertEqual(remoteok_job["attributes"]["remote_regions"], ["CA"])
        self.assertEqual(remoteok_job["attributes"]["salary_currency"], "USD")

        # A non-US currency amount is never coerced into a U.S.-dollar claim,
        # while the explicit country and the exact raw location are preserved.
        uk_currency_job = RemoteOK().normalize({
            "id": "locale-gbp-1", "position": "Data Engineer",
            "company": "Synthetic UK Locale Co",
            "description": "Compensation is \u00a390,000 per year. Build reliable systems.",
            "location": "United Kingdom",
            "apply_url": "https://remoteok.com/remote-jobs/locale-gbp-1",
            "date": "2026-11-02T00:00:00+00:00", "tags": ["python"],
        })
        self.assertEqual(uk_currency_job["location"], "United Kingdom")
        self.assertEqual(uk_currency_job["attributes"]["country"], "GB")
        self.assertIsNone(uk_currency_job["attributes"]["salary_currency"])
        self.assertIsNone(uk_currency_job["attributes"]["salary_min"])
        self.assertEqual(uk_currency_job["attributes"]["salary_source"], "UNKNOWN")

        arbeitnow_id = identity("arbeitnow", "default")
        testedrecruits_id = identity("testedrecruits", "7/acme-company")
        supported = self.client.put("/search-profiles", json={
            "id": "locale-supported", "profile_id": "fixture", "name": "GB roles",
            "countries": ["GB"], "source_ids": [arbeitnow_id],
        })
        self.assertEqual(supported.status_code, 200, supported.text)
        readback = self.client.get("/search-profiles/locale-supported").json()
        self.assertEqual(readback["criteria"]["countries"], ["GB"])
        self.assertEqual(readback["source_ids"], [arbeitnow_id])

        for search_id, criteria, expected in (
            ("locale-rejected", {"countries": ["CA"]}, "country metadata"),
            ("locale-region-rejected", {"remote_regions": ["CA"]},
             "remote-region metadata"),
        ):
            rejected = self.client.put("/search-profiles", json={
                "id": search_id, "profile_id": "fixture", "name": "Unsupported locale",
                "source_ids": [testedrecruits_id], **criteria,
            })
            self.assertEqual(rejected.status_code, 422, rejected.text)
            self.assertIn("testedrecruits", rejected.text)
            self.assertIn(expected, rejected.text)
            self.assertEqual(
                self.client.get(f"/search-profiles/{search_id}").status_code, 404)
        persisted = self.client.get(
            "/search-profiles", params={"profile_id": "fixture"}).json()["search_profiles"]
        self.assertNotIn("locale-rejected", {row["id"] for row in persisted})
        self.assertNotIn("locale-region-rejected", {row["id"] for row in persisted})

        # An update that would introduce the unsupported pairing fails without
        # rewriting the previously readable saved search.
        rejected_update = self.client.put("/search-profiles", json={
            "id": "locale-supported", "profile_id": "fixture", "name": "GB roles",
            "source_ids": [testedrecruits_id],
        })
        self.assertEqual(rejected_update.status_code, 422, rejected_update.text)
        readback = self.client.get("/search-profiles/locale-supported").json()
        self.assertEqual(readback["criteria"]["countries"], ["GB"])
        self.assertEqual(readback["source_ids"], [arbeitnow_id])

        # An adapter with no reviewed declaration stays UNDECLARED: it is not
        # mislabeled UNSUPPORTED, so the combination is not rejected here.
        remotive = self.client.put("/sources", json={
            "provider": "remotive", "tenant": "default",
        })
        self.assertEqual(remotive.status_code, 200, remotive.text)
        undeclared = self.client.put("/search-profiles", json={
            "id": "locale-undeclared", "profile_id": "fixture", "name": "Undeclared",
            "countries": ["CA"], "source_ids": [identity("remotive", "default")],
        })
        self.assertEqual(undeclared.status_code, 200, undeclared.text)
        readback = self.client.get("/search-profiles/locale-undeclared").json()
        self.assertEqual(readback["criteria"]["countries"], ["CA"])
        self.assertNotIn(
            "locale_metadata",
            {row["provider"]: row for row in
             self.client.get("/sources").json()["sources"]}["remotive"]["capabilities"])

    def test_partial_provider_supported_values_are_admitted(self):
        for payload in (
            {"provider": "remoteok", "tenant": "default"},
            {"provider": "arbeitnow", "tenant": "default"},
            {"provider": "wwr", "tenant": "default"},
            {"provider": "remotive", "tenant": "default"},
        ):
            configured = self.client.put("/sources", json=payload)
            self.assertEqual(configured.status_code, 200, configured.text)
        source_ids = {provider: identity(provider, "default")
                      for provider in ("remoteok", "arbeitnow", "wwr", "remotive")}

        allowed = (
            ("remoteok", {"countries": ["GB"], "remote_regions": ["WORLDWIDE"]}),
            ("arbeitnow", {"countries": ["CA"], "remote_regions": ["TX"]}),
            ("wwr", {"countries": ["US"], "remote_regions": ["GB"]}),
        )
        for provider, locale in allowed:
            search_id = f"locale-allowed-{provider}"
            saved = self.client.put("/search-profiles", json={
                "id": search_id, "profile_id": "fixture", "name": f"{provider} allowed",
                "source_ids": [source_ids[provider]], **locale,
            })
            self.assertEqual(saved.status_code, 200, saved.text)
            readback = self.client.get(f"/search-profiles/{search_id}").json()
            self.assertEqual(readback["criteria"]["countries"], locale["countries"])
            self.assertEqual(readback["criteria"]["remote_regions"], locale["remote_regions"])

        # Reviewed bug: a PARTIAL provider must not accept a requested country
        # or region it has no structured normalization path for.
        for provider in ("remoteok", "arbeitnow", "wwr"):
            for field, value, label in (
                ("countries", "DE", "country"),
                ("remote_regions", "FR", "remote-region"),
            ):
                search_id = f"locale-bad-{label}-{provider}"
                rejected = self.client.put("/search-profiles", json={
                    "id": search_id, "profile_id": "fixture",
                    "name": "Unsupported requested value",
                    "source_ids": [source_ids[provider]], field: [value],
                })
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertIn(provider, rejected.text)
                self.assertIn(value, rejected.text)
                self.assertEqual(
                    self.client.get(f"/search-profiles/{search_id}").status_code, 404)

        # Rejecting an update must not mutate the allowed saved row.
        rejected_update = self.client.put("/search-profiles", json={
            "id": "locale-allowed-remoteok", "profile_id": "fixture",
            "name": "remoteok allowed", "countries": ["DE"],
        })
        self.assertEqual(rejected_update.status_code, 422, rejected_update.text)
        readback = self.client.get("/search-profiles/locale-allowed-remoteok").json()
        self.assertEqual(readback["criteria"]["countries"], ["GB"])
        self.assertEqual(readback["criteria"]["remote_regions"], ["WORLDWIDE"])

        # A saved row persisted before this validation stays readable, but an
        # update that revalidates its stored DE filter is still refused.
        with self.store.engine.begin() as connection:
            connection.execute(insert(m.search_profiles).values(
                id="locale-old-remoteok", profile_id="fixture", name="Older row",
                enabled=False,
                criteria={"countries": ["DE"], "remote": "ANY", "remote_regions": []},
                source_ids=[source_ids["remoteok"]],
                created_at=now(), updated_at=now(),
            ))
        older = self.client.get("/search-profiles/locale-old-remoteok")
        self.assertEqual(older.status_code, 200, older.text)
        self.assertEqual(older.json()["criteria"]["countries"], ["DE"])
        renamed = self.client.put("/search-profiles", json={
            "id": "locale-old-remoteok", "profile_id": "fixture",
            "name": "Renamed older row",
        })
        self.assertEqual(renamed.status_code, 200, renamed.text)
        older = self.client.get("/search-profiles/locale-old-remoteok").json()
        self.assertEqual(older["name"], "Renamed older row")
        blocked_reactivation = self.client.put("/search-profiles", json={
            "id": "locale-old-remoteok", "profile_id": "fixture",
            "name": "Renamed older row", "enabled": True,
        })
        self.assertEqual(blocked_reactivation.status_code, 422,
                         blocked_reactivation.text)
        older = self.client.get("/search-profiles/locale-old-remoteok").json()
        self.assertFalse(older["enabled"])
        self.assertEqual(older["name"], "Renamed older row")
        self.assertEqual(older["criteria"]["countries"], ["DE"])

        # No reviewed declaration still means UNDECLARED, not UNSUPPORTED.
        undeclared = self.client.put("/search-profiles", json={
            "id": "locale-undeclared-de", "profile_id": "fixture", "name": "Undeclared DE",
            "countries": ["DE"], "source_ids": [source_ids["remotive"]],
        })
        self.assertEqual(undeclared.status_code, 200, undeclared.text)

        # Admission changes must not alter raw location or salary/unit provenance.
        provenance = RemoteOK().normalize({
            "id": "locale-provenance-1", "position": "Platform Engineer",
            "company": "Synthetic Provenance Co",
            "description": "Build reliable distributed systems.",
            "location": "Canada Only", "salary_min": 120000, "salary_max": 150000,
            "apply_url": "https://remoteok.com/remote-jobs/locale-provenance-1",
            "date": "2026-11-03T00:00:00+00:00", "tags": ["python"],
        })
        self.assertEqual(provenance["location"], "Canada Only")
        self.assertEqual(provenance["attributes"]["country"], "CA")
        self.assertEqual(provenance["attributes"]["salary_period"], "YEAR")
        self.assertEqual(provenance["attributes"]["salary_source"], "SOURCE_PROVIDED")

    def test_locale_admission_only_revalidates_relevant_updates(self):
        for payload in (
            {"provider": "remoteok", "tenant": "default"},
            {"provider": "remotive", "tenant": "default"},
        ):
            configured = self.client.put("/sources", json=payload)
            self.assertEqual(configured.status_code, 200, configured.text)
        remoteok_id = identity("remoteok", "default")
        remotive_id = identity("remotive", "default")

        def persist(search_id, *, source_ids, countries, enabled=True, name="Older row"):
            with self.store.engine.begin() as connection:
                connection.execute(insert(m.search_profiles).values(
                    id=search_id, profile_id="fixture", name=name, enabled=enabled,
                    criteria={"countries": countries, "remote": "ANY",
                              "remote_regions": []},
                    source_ids=source_ids, created_at=now(), updated_at=now(),
                ))

        # An unrelated rename of a pre-existing row with unsupported settings is
        # allowed and keeps the stale locale settings readable.
        persist("locale-stale-rename", source_ids=[remoteok_id], countries=["DE"],
                name="Older rename row")
        renamed = self.client.put("/search-profiles", json={
            "id": "locale-stale-rename", "profile_id": "fixture",
            "name": "Renamed while stale",
        })
        self.assertEqual(renamed.status_code, 200, renamed.text)
        readback = self.client.get("/search-profiles/locale-stale-rename").json()
        self.assertEqual(readback["name"], "Renamed while stale")
        self.assertEqual(readback["criteria"]["countries"], ["DE"])
        self.assertTrue(readback["enabled"])

        # Disabling and unrelated disabled edits are preserved without
        # revalidating the stale locale settings.
        disabled = self.client.put("/search-profiles", json={
            "id": "locale-stale-rename", "profile_id": "fixture",
            "name": "Renamed while stale", "enabled": False,
        })
        self.assertEqual(disabled.status_code, 200, disabled.text)
        readback = self.client.get("/search-profiles/locale-stale-rename").json()
        self.assertFalse(readback["enabled"])
        self.assertEqual(readback["criteria"]["countries"], ["DE"])
        disabled_edit = self.client.put("/search-profiles", json={
            "id": "locale-stale-rename", "profile_id": "fixture",
            "name": "Edited while disabled",
        })
        self.assertEqual(disabled_edit.status_code, 200, disabled_edit.text)

        # Reactivation revalidates the stale settings; the failed update is
        # atomic and prior name, enablement, and locale remain readable.
        reactivated = self.client.put("/search-profiles", json={
            "id": "locale-stale-rename", "profile_id": "fixture",
            "name": "Edited while disabled", "enabled": True,
        })
        self.assertEqual(reactivated.status_code, 422, reactivated.text)
        self.assertIn("remoteok", reactivated.text)
        self.assertIn("DE", reactivated.text)
        readback = self.client.get("/search-profiles/locale-stale-rename").json()
        self.assertEqual(readback["name"], "Edited while disabled")
        self.assertFalse(readback["enabled"])
        self.assertEqual(readback["criteria"]["countries"], ["DE"])

        # A source edit revalidates the final pair and leaves the prior row
        # intact when unsupported.
        persist("locale-stale-source", source_ids=[remotive_id], countries=["DE"],
                name="Older source row")
        source_edit = self.client.put("/search-profiles", json={
            "id": "locale-stale-source", "profile_id": "fixture",
            "name": "Older source row", "source_ids": [remoteok_id],
        })
        self.assertEqual(source_edit.status_code, 422, source_edit.text)
        readback = self.client.get("/search-profiles/locale-stale-source").json()
        self.assertEqual(readback["source_ids"], [remotive_id])
        self.assertEqual(readback["criteria"]["countries"], ["DE"])

        # A locale edit revalidates; an unsupported edit is refused atomically
        # while an allowed edit and unrelated edit succeed.
        persist("locale-stale-locale", source_ids=[remoteok_id], countries=["GB"],
                name="Older locale row")
        bad_locale = self.client.put("/search-profiles", json={
            "id": "locale-stale-locale", "profile_id": "fixture",
            "name": "Older locale row", "countries": ["DE"],
        })
        self.assertEqual(bad_locale.status_code, 422, bad_locale.text)
        readback = self.client.get("/search-profiles/locale-stale-locale").json()
        self.assertEqual(readback["criteria"]["countries"], ["GB"])
        allowed_locale = self.client.put("/search-profiles", json={
            "id": "locale-stale-locale", "profile_id": "fixture",
            "name": "Allowed locale", "countries": ["CA"],
        })
        self.assertEqual(allowed_locale.status_code, 200, allowed_locale.text)
        readback = self.client.get("/search-profiles/locale-stale-locale").json()
        self.assertEqual(readback["name"], "Allowed locale")
        self.assertEqual(readback["criteria"]["countries"], ["CA"])
        unrelated = self.client.put("/search-profiles", json={
            "id": "locale-stale-locale", "profile_id": "fixture",
            "name": "Unrelated edit", "countries": ["CA"],
        })
        self.assertEqual(unrelated.status_code, 200, unrelated.text)

        # Reactivation with supported settings succeeds, and create validation
        # still runs.
        persist("locale-stale-enable", source_ids=[remoteok_id],
                countries=["GB"], enabled=False, name="Older enable row")
        enabled = self.client.put("/search-profiles", json={
            "id": "locale-stale-enable", "profile_id": "fixture",
            "name": "Older enable row", "enabled": True,
        })
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue(
            self.client.get("/search-profiles/locale-stale-enable").json()["enabled"])
        created = self.client.put("/search-profiles", json={
            "id": "locale-create-de", "profile_id": "fixture", "name": "New DE",
            "countries": ["DE"], "source_ids": [remoteok_id],
        })
        self.assertEqual(created.status_code, 422, created.text)


if __name__ == "__main__":
    unittest.main()
