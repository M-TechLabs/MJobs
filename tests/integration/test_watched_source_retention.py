"""Integration tests for persisted watch, pin, and disable retention across restarts."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.sources import upsert_company_job_source


class WatchedSourceRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_url = f"sqlite:///{(self.root / 'watched-retention.db').as_posix()}"
        self.store = Store(self.db_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "watched-employer",
                "name": "Watched Employer",
                "domain": "watched.example",
            })
            upsert(connection, m.companies, {
                "id": "auto-employer",
                "name": "Auto Employer",
                "domain": "auto.example",
            })

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _reopen_store(self) -> Store:
        self.store.engine.dispose()
        self.store = Store(self.db_url)
        return self.store

    def _client(self) -> TestClient:
        app = create_app(self.store, "http://127.0.0.1:8090", self.root, operation_mode="FIXTURE")
        return TestClient(app)

    def _read_sources_by_id(self) -> dict[str, dict]:
        with self._client() as client:
            listed = client.get("/company-sources")
            self.assertEqual(listed.status_code, 200, listed.text)
            view = client.get("/company-sources/view")
            self.assertEqual(view.status_code, 200, view.text)
        by_id = {row["id"]: row for row in listed.json()["company_sources"]}
        view_by_id = {row["id"]: row for row in view.json()["company_sources"]}
        self.assertEqual(set(by_id), set(view_by_id))
        for source_id, row in by_id.items():
            self.assertEqual(view_by_id[source_id]["origin"], row["origin"])
            self.assertEqual(view_by_id[source_id]["priority"], row["priority"])
            self.assertEqual(view_by_id[source_id]["enabled"], row["enabled"])
        return view_by_id

    def test_user_watched_pinned_source_survives_refresh_and_restart_and_disable_persists(self):
        watched_source = upsert_company_job_source(
            self.store,
            company_id="watched-employer",
            provider="greenhouse",
            tenant_identifier="watched-employer",
            career_url="https://careers.watched.example/jobs",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/watched-employer/jobs",
            collection_strategy="PUBLIC_API",
            confidence=0.80,
            discovered_automatically=True,
            priority="HIGH",
        )
        auto_source = upsert_company_job_source(
            self.store,
            company_id="auto-employer",
            provider="greenhouse",
            tenant_identifier="auto-employer",
            career_url="https://careers.auto.example/jobs",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/auto-employer/jobs",
            collection_strategy="PUBLIC_API",
            confidence=0.80,
            discovered_automatically=True,
            priority="HIGH",
        )

        # Before user preferences: both sources start AUTO_DISCOVERED at HIGH priority.
        before = self._read_sources_by_id()
        self.assertEqual(before[watched_source["id"]]["origin"], "AUTO_DISCOVERED")
        self.assertEqual(before[watched_source["id"]]["priority"], "HIGH")
        self.assertTrue(before[watched_source["id"]]["enabled"])
        self.assertEqual(before[auto_source["id"]]["origin"], "AUTO_DISCOVERED")
        self.assertEqual(before[auto_source["id"]]["priority"], "HIGH")
        self.assertTrue(before[auto_source["id"]]["enabled"])

        # User watches and pins watched-employer via preferences API; auto-employer stays untouched.
        with self._client() as client:
            watch_resp = client.put(f"/company-sources/{watched_source['id']}/watch", json={"watched": True})
            self.assertEqual(watch_resp.status_code, 200, watch_resp.text)
            self.assertEqual(watch_resp.json()["origin"], "USER_WATCHED")

            pin_resp = client.put(f"/company-sources/{watched_source['id']}/pin", json={"pinned": True})
            self.assertEqual(pin_resp.status_code, 200, pin_resp.text)
            self.assertEqual(pin_resp.json()["priority"], "USER_PINNED")

        # Restart 1: reopen synthetic SQLite and confirm persisted preferences.
        self._reopen_store()
        after_first_restart = self._read_sources_by_id()
        self.assertEqual(after_first_restart[watched_source["id"]]["origin"], "USER_WATCHED")
        self.assertEqual(after_first_restart[watched_source["id"]]["priority"], "USER_PINNED")
        self.assertTrue(after_first_restart[watched_source["id"]]["enabled"])
        self.assertEqual(after_first_restart[auto_source["id"]]["origin"], "AUTO_DISCOVERED")
        self.assertEqual(after_first_restart[auto_source["id"]]["priority"], "HIGH")

        # Automated refresh attempts to lower priority and update source facts for both.
        refreshed_watched = upsert_company_job_source(
            self.store,
            company_id="watched-employer",
            provider="greenhouse",
            tenant_identifier="watched-employer",
            career_url="https://careers.watched.example/jobs",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/watched-employer/jobs",
            collection_strategy="PUBLIC_API",
            confidence=0.92,
            discovered_automatically=True,
            priority="LOW",
            last_validation="2026-12-12T10:00:00+00:00",
        )
        refreshed_auto = upsert_company_job_source(
            self.store,
            company_id="auto-employer",
            provider="greenhouse",
            tenant_identifier="auto-employer",
            career_url="https://careers.auto.example/jobs",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/auto-employer/jobs",
            collection_strategy="PUBLIC_API",
            confidence=0.92,
            discovered_automatically=True,
            priority="LOW",
            last_validation="2026-12-12T10:00:00+00:00",
        )
        self.assertEqual(refreshed_watched["origin"], "USER_WATCHED")
        self.assertEqual(refreshed_watched["priority"], "USER_PINNED")
        self.assertAlmostEqual(refreshed_watched["confidence"], 0.92)
        self.assertEqual(refreshed_auto["origin"], "AUTO_DISCOVERED")
        self.assertEqual(refreshed_auto["priority"], "LOW")

        # Restart 2: reopen synthetic SQLite and confirm watched+pinned retention vs auto demotion.
        self._reopen_store()
        after_refresh_restart = self._read_sources_by_id()
        self.assertEqual(after_refresh_restart[watched_source["id"]]["origin"], "USER_WATCHED")
        self.assertEqual(after_refresh_restart[watched_source["id"]]["priority"], "USER_PINNED")
        self.assertEqual(after_refresh_restart[watched_source["id"]]["last_checked"], "2026-12-12T10:00:00+00:00")
        self.assertEqual(after_refresh_restart[auto_source["id"]]["origin"], "AUTO_DISCOVERED")
        self.assertEqual(after_refresh_restart[auto_source["id"]]["priority"], "LOW")

        # Explicit user disable remains effective across automated refresh and restart.
        with self._client() as client:
            disable_resp = client.put(f"/company-sources/{watched_source['id']}/enabled", json={"enabled": False})
            self.assertEqual(disable_resp.status_code, 200, disable_resp.text)
            self.assertFalse(disable_resp.json()["enabled"])
            self.assertEqual(disable_resp.json()["origin"], "USER_WATCHED")
            self.assertEqual(disable_resp.json()["priority"], "USER_PINNED")

        upsert_company_job_source(
            self.store,
            company_id="watched-employer",
            provider="greenhouse",
            tenant_identifier="watched-employer",
            career_url="https://careers.watched.example/jobs",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/watched-employer/jobs",
            collection_strategy="PUBLIC_API",
            confidence=0.95,
            enabled=True,
            discovered_automatically=True,
            priority="DORMANT",
            last_validation="2026-12-12T11:00:00+00:00",
        )

        self._reopen_store()
        after_disable_restart = self._read_sources_by_id()
        watched_view = after_disable_restart[watched_source["id"]]
        self.assertFalse(watched_view["enabled"])
        self.assertEqual(watched_view["status"], "DISABLED")
        self.assertEqual(watched_view["origin"], "USER_WATCHED")
        self.assertEqual(watched_view["priority"], "USER_PINNED")

    def test_explicit_unwatch_restores_auto_discovered_reprioritization_after_restart(self):
        watched_source = upsert_company_job_source(
            self.store,
            company_id="watched-employer",
            provider="lever",
            tenant_identifier="watched-employer",
            career_url="https://jobs.watched.example/openings",
            collection_strategy="PUBLIC_API",
            confidence=0.85,
            discovered_automatically=True,
            priority="HIGH",
        )
        with self._client() as client:
            self.assertEqual(
                client.put(f"/company-sources/{watched_source['id']}/watch", json={"watched": True}).status_code,
                200,
            )

        # Automated refresh cannot demote while USER_WATCHED even without USER_PINNED.
        upsert_company_job_source(
            self.store,
            company_id="watched-employer",
            provider="lever",
            tenant_identifier="watched-employer",
            career_url="https://jobs.watched.example/openings",
            collection_strategy="PUBLIC_API",
            confidence=0.85,
            discovered_automatically=True,
            priority="LOW",
        )
        self._reopen_store()
        protected = self._read_sources_by_id()[watched_source["id"]]
        self.assertEqual(protected["origin"], "USER_WATCHED")
        self.assertEqual(protected["priority"], "HIGH")

        # Explicit unwatch returns source to AUTO_DISCOVERED so subsequent auto refresh can reprioritize.
        with self._client() as client:
            unwatch_resp = client.put(f"/company-sources/{watched_source['id']}/watch", json={"watched": False})
            self.assertEqual(unwatch_resp.status_code, 200, unwatch_resp.text)
            self.assertEqual(unwatch_resp.json()["origin"], "AUTO_DISCOVERED")

        upsert_company_job_source(
            self.store,
            company_id="watched-employer",
            provider="lever",
            tenant_identifier="watched-employer",
            career_url="https://jobs.watched.example/openings",
            collection_strategy="PUBLIC_API",
            confidence=0.85,
            discovered_automatically=True,
            priority="LOW",
        )
        self._reopen_store()
        reprioritized = self._read_sources_by_id()[watched_source["id"]]
        self.assertEqual(reprioritized["origin"], "AUTO_DISCOVERED")
        self.assertEqual(reprioritized["priority"], "LOW")
