"""Passive company-search intent API and fail-closed admission; no real provider or network."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.search import (
    DisabledWebDiscoveryProvider, WebDiscoveryProviderConfig, WebDiscoveryProviderRegistration,
    WebDiscoveryProviderRegistry,
)
from services.company_discovery.search_intent import provider_for_profile

PROVIDER_ID = "a" * 32


class _Stub:
    provider_id = PROVIDER_ID

    def __init__(self):
        self.queries = []

    def search(self, query, *, limit):
        self.queries.append(query)
        return []


class _NoNetworkClient:
    fixture_only = True

    def __getattr__(self, name):
        raise AssertionError("no network/client use expected: " + name)


class CompanySearchIntentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="company-search-intent-")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.store = Store(f"sqlite:///{(root / 'p.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        for pid in ("profile-a", "profile-b"):
            self.store.save_profile({"id": pid, "name": "Synthetic", "email": "p@example.test",
                                     "facts": [], "answers": []})
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", root,
                                            "redis://127.0.0.1:1/0", operation_mode="PERSONAL"))
        self.addCleanup(self.client.close)
        self.registration = WebDiscoveryProviderRegistration(
            PROVIDER_ID, WebDiscoveryProviderConfig(result_limit=3), lambda config: _Stub())
        self.registry = WebDiscoveryProviderRegistry([self.registration])

    def url(self, pid="profile-a"):
        return f"/profiles/{pid}/company-search-intent"

    def read(self, pid="profile-a"):
        response = self.client.get(self.url(pid))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def put(self, intent, version, pid="profile-a"):
        return self.client.put(self.url(pid), json={"expected_version": version, "intent": intent})

    def approved(self):
        return {"schema_version": 1, "status": "APPROVED", "provider_id": PROVIDER_ID,
                "config_revision": self.registration.config_revision}

    def test_default_is_no_intent_and_unknown_profile_is_404(self):
        self.assertIsNone(self.read()["intent"])
        self.assertEqual(self.client.get(self.url("missing")).status_code, 404)

    def test_intent_is_profile_scoped_and_replay_is_idempotent(self):
        before = self.read()
        first = self.put(self.approved(), before["profile_version"])
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["intent"], self.approved())
        self.assertIsNone(self.read("profile-b")["intent"])
        again = self.put(self.approved(), first.json()["profile_version"])
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json(), first.json())

    def test_stale_version_conflicts_and_malformed_intent_is_rejected(self):
        before = self.read()
        self.assertEqual(self.put(self.approved(), before["profile_version"]).status_code, 200)
        self.assertEqual(self.put(None, before["profile_version"]).status_code, 409)
        current = self.read()
        bad = [
            {"schema_version": 1, "status": "APPROVED"},
            {"schema_version": 1, "status": "REVOKED", "provider_id": PROVIDER_ID, "config_revision": "b" * 64},
            {**self.approved(), "provider_id": "X" * 32},
            {**self.approved(), "api_key": "secret"},
            {**self.approved(), "schema_version": 2},
            {},
        ]
        for intent in bad:
            with self.subTest(intent=intent):
                self.assertEqual(self.put(intent, current["profile_version"]).status_code, 422)
        self.assertEqual(self.read(), current)
        self.assertEqual(self.client.put(self.url(), json={"intent": None}).status_code, 422)
        self.assertEqual(self.put(None, current["profile_version"], pid="missing").status_code, 404)

    def test_revoke_and_clear_are_distinct(self):
        v0 = self.read()["profile_version"]
        revoked = {"schema_version": 1, "status": "REVOKED", "provider_id": None, "config_revision": None}
        r = self.put(revoked, v0).json()
        self.assertEqual(r["intent"], revoked)
        cleared = self.put(None, r["profile_version"]).json()
        self.assertIsNone(cleared["intent"])

    def test_admission_fails_closed_without_registered_provider_or_exact_profile_version(self):
        v0 = self.read()["profile_version"]
        # Default empty registry: approved intent still yields no provider.
        self.put(self.approved(), v0)
        self.assertIsInstance(provider_for_profile(self.store, "profile-a"), DisabledWebDiscoveryProvider)
        self.assertIsInstance(provider_for_profile(self.store, "profile-b", self.registry),
                              DisabledWebDiscoveryProvider)
        self.assertIsInstance(provider_for_profile(self.store, "missing", self.registry),
                              DisabledWebDiscoveryProvider)
        self.assertIsInstance(provider_for_profile(self.store, None, self.registry),
                              DisabledWebDiscoveryProvider)
        admitted = provider_for_profile(self.store, "profile-a", self.registry)
        self.assertEqual(admitted.provider_id, PROVIDER_ID)
        # Revocation immediately disables admission.
        revoked = {"schema_version": 1, "status": "REVOKED", "provider_id": None, "config_revision": None}
        self.put(revoked, self.read()["profile_version"])
        self.assertIsInstance(provider_for_profile(self.store, "profile-a", self.registry),
                              DisabledWebDiscoveryProvider)

    def test_discovery_without_website_uses_search_only_when_admitted(self):
        candidate = {"company_name": "Employer Example"}
        disabled = provider_for_profile(self.store, "profile-a", self.registry)
        with self.assertRaisesRegex(ValueError, "COMPANY_OFFICIAL_WEBSITE_REQUIRED"):
            discover_company_source(self.store, candidate, _NoNetworkClient(),
                                    search_provider=disabled, profile_id="profile-a")
        self.put(self.approved(), self.read()["profile_version"])
        stub = _Stub()
        registry = WebDiscoveryProviderRegistry([WebDiscoveryProviderRegistration(
            PROVIDER_ID, WebDiscoveryProviderConfig(result_limit=3), lambda config: stub)])
        admitted = provider_for_profile(self.store, "profile-a", registry)
        with self.assertRaisesRegex(ValueError, "COMPANY_OFFICIAL_WEBSITE_REQUIRED"):
            discover_company_source(self.store, candidate, _NoNetworkClient(),
                                    search_provider=admitted, profile_id="profile-a")
        self.assertEqual(stub.queries, ["Employer Example careers jobs"])

    def test_production_callers_pass_the_admission_provider(self):
        root = Path(__file__).resolve().parents[2]
        for relative in ("workers/tasks.py", "services/discovery/pipeline.py"):
            text = (root / relative).read_text(encoding="utf-8")
            self.assertIn("search_provider=provider_for_profile(", text, relative)


if __name__ == "__main__":
    unittest.main()
