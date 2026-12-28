"""Guarded PostgreSQL persistence, concurrency and reopened-readback checks for #465.

Every case creates and drops a private schema inside the disposable loopback
``MJOBS_TEST_POSTGRES_URL`` database. Without that fixture URL the module skips
all database cases and the offline validator cases still pass. Only synthetic
local records are used; no provider or external submission is exercised.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.pool import NullPool

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from tests.integration.test_lever_form_review_flow import _disposable_postgres_url
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")
PROFILE_ID = "fixture"
QUESTION = "Do you have a disability?"
IDENTITY_FIELDS = ("schema", "profile", "job", "artifacts", "context_states", "mode")


def _resign_manifest(manifest):
    canonical = json.dumps(
        {key: manifest.get(key) for key in IDENTITY_FIELDS},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    manifest["manifest_id"] = digest
    manifest["identity_sha256"] = digest
    return digest


class ApplicationKitPostgresFixtureSafetyTests(unittest.TestCase):
    def test_rejects_non_disposable_targets_before_connecting(self):
        for value in (
            "sqlite:///kit.db",
            "mysql://localhost/mjobs_test",
            "postgresql://localhost/mjobs",
            "postgresql://remote.example/mjobs_test",
            "postgresql://localhost/mjobs_test?host=remote.example",
            "postgresql://localhost/mjobs_test?service=production",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _disposable_postgres_url(value)


@unittest.skipUnless(POSTGRES_URL, "Requires isolated disposable PostgreSQL")
class ApplicationKitManifestPostgres465Tests(unittest.TestCase):
    def setUp(self):
        url = _disposable_postgres_url(POSTGRES_URL)
        self.schema = "application_kit_465_" + uuid4().hex
        self.admin = create_engine(url, poolclass=NullPool)
        with self.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.database_url = url.update_query_dict({
            "options": "-csearch_path=" + self.schema
            + " -clock_timeout=5000 -cstatement_timeout=30000",
        }).render_as_string(hide_password=False)
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-application-kit-postgres-465-")
        self.output = Path(self.temp.name) / "artifacts"
        self.output.mkdir()
        self.store = Store(self.database_url)
        m.metadata.create_all(self.store.engine)
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["id"] = PROFILE_ID
        profile["name"] = "Synthetic Kit Applicant"
        self.version = self.store.save_profile(profile)
        self.application_id = identity("pg-kit-job", PROFILE_ID)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "pg-kit-company",
                "name": "Synthetic Kit Systems",
                "domain": "kit.example.test",
            })
            upsert(connection, m.jobs, {
                "id": "pg-kit-job",
                "company_id": "pg-kit-company",
                "requisition": "pg-kit-465",
                "title": "Synthetic Kit Postgres Engineer",
                "description": "Responsibilities: Build and maintain Python services.",
                "skills": ["Python", "SQL"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "pg-kit-route",
                "job_id": "pg-kit-job",
                "company_id": "pg-kit-company",
                "provider": "mock-ats",
                "tenant": "pg-kit-465",
                "requisition": "pg-kit-465",
                "url": "http://127.0.0.1:1/jobs/pg-kit-465",
            })
            connection.execute(m.applications.insert().values(
                id=self.application_id,
                job_id="pg-kit-job",
                route_id="pg-kit-route",
                profile_id=PROFILE_ID,
                profile_version=self.version,
                state="PREPARED",
                target="MOCK",
                fact_ids=[],
                trace=[],
                document_version=1,
                created_at="2026-12-27T00:00:00Z",
            ))
        verify_job_company(self.store, {
            "id": "pg-kit-job",
            "company_id": "pg-kit-company",
            "company": "Synthetic Kit Systems",
        })
        self.base = f"/profiles/{PROFILE_ID}/applications/{self.application_id}"
        self.prepare_url = self.base + "/application-kit-manifest"
        self.versions_url = self.base + "/application-kit-manifests"

    def tearDown(self):
        self.store.engine.dispose()
        with self.admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        self.admin.dispose()
        self.temp.cleanup()

    def _client(self, store=None):
        return TestClient(create_app(
            store or self.store, "http://127.0.0.1:1", self.output,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def _fingerprint(self, client):
        response = client.get(self.prepare_url)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["job"]["fingerprint"]

    def _insert_documents(self, fingerprint):
        documents = {}
        with self.store.engine.begin() as connection:
            for kind in ("resume", "cover-letter"):
                document_id = f"{self.application_id}-{kind}"
                digest = hashlib.sha256(f"synthetic {kind}".encode("utf-8")).hexdigest()
                connection.execute(m.documents.insert().values(
                    id=document_id,
                    application_id=self.application_id,
                    kind=kind,
                    version=1,
                    profile_version=self.version,
                    files={},
                    fact_ids=["python", "sql"],
                    sha256={"txt": digest},
                    template="fixture",
                    created_at="2026-12-27T00:00:00Z",
                    generation_context={"job_fingerprint": fingerprint},
                ))
                documents[kind] = (document_id, digest)
            answer_id = f"{self.application_id}-answers"
            answer_digest = hashlib.sha256(b"synthetic answers").hexdigest()
            connection.execute(m.documents.insert().values(
                id=answer_id,
                application_id=self.application_id,
                kind="application-answer-export",
                version=1,
                profile_version=self.version,
                files={},
                fact_ids=[],
                sha256={"txt": answer_digest},
                template="fixture",
                created_at="2026-12-27T00:00:00Z",
                generation_context={
                    "job_fingerprint": fingerprint,
                    "items": [{"question": QUESTION, "answer_id": "answer-1"}],
                },
            ))
            documents["draft_answers"] = (answer_id, answer_digest)
        return documents

    def _kit_rows(self, store=None, application_id=None):
        with (store or self.store).engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id
                    == (application_id or self.application_id),
                ).order_by(m.application_kit_manifests.c.manifest_version),
            ).mappings()]

    def _replace_manifest(self, store, manifest_version, manifest):
        digest = _resign_manifest(manifest)
        with store.engine.begin() as connection:
            connection.execute(update(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == self.application_id,
                m.application_kit_manifests.c.manifest_version == manifest_version,
            ).values(manifest=manifest, manifest_id=digest))
        return digest

    def test_manifest_versions_follow_up_and_reopened_exact_readback(self):
        with self._client() as client:
            fingerprint = self._fingerprint(client)
            self._insert_documents(fingerprint)
            first_response = client.post(self.prepare_url)
            self.assertEqual(first_response.status_code, 200, first_response.text)
            first = first_response.json()
            self.assertEqual(first["manifest_version"], 1)
            self.assertEqual(first["mode"], "PREPARATION_ONLY")
            self.assertIs(first["submission_authorized"], False)
            self.assertIs(first["send_authorized"], False)
            self.assertEqual(first["job"]["fingerprint"], fingerprint)
            self.assertEqual(first["artifacts"]["tailored_resume"]["state"], "ready")
            self.assertEqual(first["artifacts"]["cover_letter"]["state"], "ready")
            self.assertIn("sensitive_review",
                          first["artifacts"]["draft_answers"]["states"])
            self.assertEqual(first["artifacts"]["follow_up"]["state"], "missing")

            tracked = client.put(self.base + "/tracking/status", json={
                "status": "APPLIED", "request_id": "pg-kit-applied",
            })
            self.assertEqual(tracked.status_code, 200, tracked.text)
            second_response = client.post(self.prepare_url)
            self.assertEqual(second_response.status_code, 200, second_response.text)
            second = second_response.json()
            self.assertEqual(second["manifest_version"], 2)
            self.assertNotEqual(second["manifest_id"], first["manifest_id"])
            follow_up = second["artifacts"]["follow_up"]
            self.assertEqual(follow_up["state"], "review_required")
            self.assertIn("pending_fact", follow_up["states"])
            self.assertEqual(len(follow_up["sha256"]["txt"]), 64)
            replay = client.post(self.prepare_url)
            self.assertEqual(replay.json(), second)
        self.store.engine.dispose()

        reopened = Store(self.database_url)
        try:
            with self._client(reopened) as client:
                for suffix, expected in (
                    ("/latest", second), ("/1", first), ("/2", second),
                ):
                    response = client.get(self.versions_url + suffix)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), expected)
                self.assertEqual(
                    client.get(self.versions_url + "/3").status_code, 404)
                self.assertEqual(client.post(self.prepare_url).json(), second)
                download = client.get(self.versions_url + "/2/follow-up")
                self.assertEqual(download.status_code, 200, download.text)
                self.assertEqual(
                    hashlib.sha256(download.content).hexdigest(),
                    follow_up["sha256"]["txt"],
                )
                self.assertIn(
                    b"I applied for the Synthetic Kit Postgres Engineer position",
                    download.content,
                )
                self.assertEqual(
                    client.get(
                        self.versions_url.replace(
                            PROFILE_ID, "other-profile", 1,
                        ) + "/latest",
                    ).status_code,
                    404,
                )
            with reopened.engine.connect() as connection:
                rows = connection.execute(select(
                    m.application_kit_manifests.c.manifest_version,
                ).where(
                    m.application_kit_manifests.c.application_id == self.application_id,
                ).order_by(m.application_kit_manifests.c.manifest_version)).scalars().all()
                self.assertEqual(rows, [1, 2])
                audits = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == "APPLICATION_KIT_PREPARED",
                )).mappings().all()
                self.assertEqual(len(audits), 2)
                self.assertTrue(all(
                    row["payload"]["submission_authorized"] is False
                    and row["payload"]["send_authorized"] is False
                    for row in audits
                ))
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(
                    m.applications.c.id == self.application_id,
                )).one()
                self.assertEqual(tuple(application), ("PREPARED", None))
                self.assertIsNone(connection.execute(
                    select(m.operations.c.id).where(
                        m.operations.c.entity_id == self.application_id,
                    )).first())
        finally:
            reopened.engine.dispose()

    def test_concurrent_prepare_requests_serialize_to_one_version_on_postgres(self):
        from services.applications import kit_manifest as kit_service
        real_build = kit_service.build_application_kit_manifest

        with self._client() as client:
            self._insert_documents(self._fingerprint(client))

        def slow_build(*args, **kwargs):
            time.sleep(0.15)
            return real_build(*args, **kwargs)

        clients = [self._client() for _ in range(2)]
        barrier = threading.Barrier(2)

        def call(client):
            barrier.wait()
            return client.post(self.prepare_url)

        try:
            with patch.object(kit_service, "build_application_kit_manifest",
                              side_effect=slow_build):
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=2) as pool:
                    responses = list(pool.map(call, clients))
        finally:
            for client in clients:
                client.close()
        self.assertEqual([response.status_code for response in responses], [200, 200])
        bodies = [response.json() for response in responses]
        self.assertEqual({body["manifest_version"] for body in bodies}, {1})
        self.assertEqual({body["manifest_id"] for body in bodies},
                         {bodies[0]["manifest_id"]})
        self.assertEqual(len(self._kit_rows()), 1)
        with self.store.engine.connect() as connection:
            audits = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_KIT_PREPARED",
            )).all()
            self.assertEqual(len(audits), 1)

    def test_reopened_mismatched_and_repaired_bound_manifests_keep_lineage(self):
        with self._client() as client:
            fingerprint = self._fingerprint(client)
            documents = self._insert_documents(fingerprint)
            first_response = client.post(self.prepare_url)
            self.assertEqual(first_response.status_code, 200, first_response.text)
            first = first_response.json()
            self.assertEqual(first["manifest_version"], 1)
        self.store.engine.dispose()

        reopened = Store(self.database_url)
        try:
            with self._client(reopened) as client:
                self.assertEqual(client.get(self.versions_url + "/1").json(), first)
                with reopened.engine.begin() as connection:
                    connection.execute(update(m.application_kit_manifests).where(
                        m.application_kit_manifests.c.application_id == self.application_id,
                        m.application_kit_manifests.c.manifest_version == 1,
                    ).values(manifest_id="f" * 64))
                for response in (
                    client.get(self.versions_url + "/latest"),
                    client.get(self.versions_url + "/1"),
                    client.post(self.prepare_url),
                ):
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(response.json()["detail"]["code"],
                                     "APPLICATION_KIT_MANIFEST_CHANGED")
                with reopened.engine.begin() as connection:
                    connection.execute(update(m.application_kit_manifests).where(
                        m.application_kit_manifests.c.application_id == self.application_id,
                        m.application_kit_manifests.c.manifest_version == 1,
                    ).values(manifest_id=first["manifest_id"]))
                self.assertEqual(client.get(self.versions_url + "/1").json(), first)

                resume_id, _ = documents["resume"]
                with reopened.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == resume_id,
                    ).values(sha256={"txt": "c" * 64}))
                for suffix in ("/latest", "/1"):
                    response = client.get(self.versions_url + suffix)
                    self.assertEqual(response.status_code, 200, response.text)
                    partial = response.json()
                    self.assertEqual(partial["manifest_id"], first["manifest_id"])
                    self.assertEqual(partial["profile"], first["profile"])
                    self.assertEqual(partial["job"], first["job"])
                    self.assertEqual(partial["invalid_artifacts"], ["tailored_resume"])
                    for name in ("cover_letter", "draft_answers", "follow_up"):
                        self.assertEqual(
                            partial["artifacts"][name], first["artifacts"][name])
                first_partial = client.get(self.versions_url + "/1").json()
                preview = client.get(self.prepare_url)
                self.assertEqual(preview.status_code, 200, preview.text)
                self.assertEqual(
                    preview.json()["artifacts"]["tailored_resume"]["sha256"],
                    {"txt": "c" * 64},
                )
                repaired_response = client.post(self.prepare_url)
                self.assertEqual(repaired_response.status_code, 200,
                                 repaired_response.text)
                second = repaired_response.json()
                self.assertEqual(second["manifest_version"], 2)
                self.assertNotIn("invalid_artifacts", second)
                self.assertEqual(second["profile"], first["profile"])
                self.assertEqual(second["job"], first["job"])
                self.assertEqual(
                    second["artifacts"]["tailored_resume"]["artifact_id"],
                    first["artifacts"]["tailored_resume"]["artifact_id"])
                self.assertEqual(
                    second["artifacts"]["tailored_resume"]["sha256"],
                    {"txt": "c" * 64})
                for name in ("cover_letter", "draft_answers", "follow_up"):
                    self.assertEqual(
                        second["artifacts"][name], first["artifacts"][name], name)
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), second)
                self.assertEqual(
                    client.get(self.versions_url + "/1").json(), first_partial)

                with reopened.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == resume_id,
                    ).values(sha256={"txt": "not-a-digest"}))
                for suffix in ("/latest", "/2"):
                    response = client.get(self.versions_url + suffix)
                    self.assertEqual(response.status_code, 200, response.text)
                    partial = response.json()
                    self.assertEqual(partial["manifest_id"], second["manifest_id"])
                    self.assertEqual(partial["invalid_artifacts"], ["tailored_resume"])
                    for name in ("cover_letter", "draft_answers", "follow_up"):
                        self.assertEqual(
                            partial["artifacts"][name], second["artifacts"][name])
                refused = client.post(self.prepare_url)
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual(refused.json()["detail"]["code"],
                                 "APPLICATION_KIT_MANIFEST_CHANGED")
                self.assertEqual(
                    [row["manifest_version"] for row in self._kit_rows(reopened)],
                    [1, 2],
                )

                with reopened.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == resume_id,
                    ).values(sha256={"txt": "c" * 64}))
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), second)

                failed_bound = deepcopy(second)
                failed_draft = failed_bound["artifacts"]["draft_answers"]
                failed_draft["states"] = ["generation_failed", "unsupported"]
                failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
                failed_draft["review_required"] = True
                failed_digest = self._replace_manifest(reopened, 2, failed_bound)
                for suffix in ("/latest", "/2"):
                    response = client.get(self.versions_url + suffix)
                    self.assertEqual(response.status_code, 200, response.text)
                    partial = response.json()
                    self.assertEqual(partial["manifest_id"], failed_digest)
                    self.assertEqual(partial["invalid_artifacts"], ["draft_answers"])
                    for name in ("tailored_resume", "cover_letter", "follow_up"):
                        self.assertEqual(
                            partial["artifacts"][name], second["artifacts"][name])
                repaired_failed = client.post(self.prepare_url)
                self.assertEqual(repaired_failed.status_code, 200,
                                 repaired_failed.text)
                third = repaired_failed.json()
                self.assertEqual(third["manifest_version"], 3)
                self.assertNotIn("invalid_artifacts", third)
                for name in ("tailored_resume", "cover_letter",
                             "draft_answers", "follow_up"):
                    self.assertEqual(
                        third["artifacts"][name], second["artifacts"][name], name)
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), third)
                self.assertEqual(
                    client.get(self.versions_url + "/2").json()["invalid_artifacts"],
                    ["draft_answers"])
                self.assertEqual(
                    client.get(self.versions_url + "/1").json(), first_partial)
            with reopened.engine.connect() as connection:
                rows = self._kit_rows(reopened)
                self.assertEqual(
                    [row["manifest_version"] for row in rows], [1, 2, 3])
                self.assertEqual(rows[0]["manifest_id"], first["manifest_id"])
                self.assertEqual(rows[1]["manifest_id"], failed_digest)
                self.assertEqual(rows[2]["manifest_id"], second["manifest_id"])
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(
                    m.applications.c.id == self.application_id,
                )).one()
                self.assertEqual(tuple(application), ("PREPARED", None))
                self.assertIsNone(connection.execute(
                    select(m.operations.c.id).where(
                        m.operations.c.entity_id == self.application_id,
                    )).first())
        finally:
            reopened.engine.dispose()

    def test_reopened_multiple_invalid_artifacts_partial_repair_preserves_history(self):
        with self._client() as client:
            fingerprint = self._fingerprint(client)
            documents = self._insert_documents(fingerprint)
            first_response = client.post(self.prepare_url)
            self.assertEqual(first_response.status_code, 200, first_response.text)
            first = first_response.json()
            self.assertEqual(first["manifest_version"], 1)
            self.assertEqual(first["artifacts"]["follow_up"]["state"], "missing")
        self.store.engine.dispose()

        reopened = Store(self.database_url)
        try:
            with reopened.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == documents["cover-letter"][0],
                ).values(sha256={"txt": "e" * 64}))
                connection.execute(update(m.documents).where(
                    m.documents.c.id == documents["resume"][0],
                ).values(sha256={"txt": "not-a-digest"}))
            failed = deepcopy(first)
            failed_draft = failed["artifacts"]["draft_answers"]
            failed_draft["states"] = ["generation_failed", "unsupported"]
            failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
            failed_draft["review_required"] = True
            failed["artifacts"]["follow_up"].update({
                "artifact_id": "unbound-follow-up",
                "version": 1,
                "sha256": {"txt": "b" * 64},
            })
            digest = self._replace_manifest(reopened, 1, failed)
            with self._client(reopened) as client:
                for suffix in ("/latest", "/1"):
                    response = client.get(self.versions_url + suffix)
                    self.assertEqual(response.status_code, 200, response.text)
                    partial = response.json()
                    self.assertEqual(partial["manifest_id"], digest)
                    self.assertEqual(
                        partial["invalid_artifacts"],
                        ["tailored_resume", "cover_letter", "draft_answers",
                         "follow_up"],
                    )
                    self.assertEqual(partial["artifacts"]["tailored_resume"],
                                     first["artifacts"]["tailored_resume"])
                    self.assertEqual(partial["artifacts"]["cover_letter"],
                                     first["artifacts"]["cover_letter"])
                    self.assertEqual(partial["artifacts"]["draft_answers"],
                                     failed["artifacts"]["draft_answers"])
                    self.assertEqual(partial["artifacts"]["follow_up"],
                                     failed["artifacts"]["follow_up"])
                first_partial = client.get(self.versions_url + "/1").json()
                old_follow_up = client.get(self.versions_url + "/1/follow-up")
                self.assertEqual(old_follow_up.status_code, 409)
                self.assertEqual(old_follow_up.json()["detail"]["code"],
                                 "APPLICATION_KIT_MANIFEST_CHANGED")

                repaired_response = client.post(self.prepare_url)
                self.assertEqual(repaired_response.status_code, 200,
                                 repaired_response.text)
                second = repaired_response.json()
                self.assertEqual(second["manifest_version"], 2)
                self.assertNotIn("invalid_artifacts", second)
                self.assertEqual(second["profile"], first["profile"])
                self.assertEqual(second["job"], first["job"])
                self.assertEqual(second["artifacts"]["tailored_resume"]["state"],
                                 "missing")
                self.assertEqual(
                    second["artifacts"]["tailored_resume"]["generation_error"],
                    "DOCUMENT_DIGEST_INVALID",
                )
                self.assertEqual(second["artifacts"]["cover_letter"]["state"],
                                 "ready")
                self.assertEqual(
                    second["artifacts"]["cover_letter"]["sha256"], {"txt": "e" * 64})
                self.assertEqual(second["artifacts"]["draft_answers"],
                                 first["artifacts"]["draft_answers"])
                follow_up = second["artifacts"]["follow_up"]
                self.assertEqual(follow_up["state"], "missing")
                self.assertFalse(any(key in follow_up for key in (
                    "artifact_id", "version", "sha256")))
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), second)
                self.assertEqual(
                    client.get(self.versions_url + "/1").json(), first_partial)
                new_follow_up = client.get(self.versions_url + "/2/follow-up")
                self.assertEqual(new_follow_up.status_code, 404)
                self.assertEqual(new_follow_up.json()["detail"]["code"],
                                 "APPLICATION_KIT_FOLLOW_UP_NOT_FOUND")
                preview = client.get(self.prepare_url)
                self.assertEqual(preview.status_code, 200, preview.text)
                self.assertEqual(
                    preview.json()["artifacts"]["tailored_resume"]["generation_error"],
                    "DOCUMENT_DIGEST_INVALID",
                )
            with reopened.engine.connect() as connection:
                rows = self._kit_rows(reopened)
                self.assertEqual(
                    [row["manifest_version"] for row in rows], [1, 2])
                self.assertEqual(rows[0]["manifest_id"], digest)
                self.assertEqual(rows[1]["manifest_id"], second["manifest_id"])
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(
                    m.applications.c.id == self.application_id,
                )).one()
                self.assertEqual(tuple(application), ("PREPARED", None))
                self.assertIsNone(connection.execute(
                    select(m.operations.c.id).where(
                        m.operations.c.entity_id == self.application_id,
                    )).first())
        finally:
            reopened.engine.dispose()

    def test_reopened_repeated_partial_repair_reuses_identical_reviewed_version(self):
        question = QUESTION
        typed_text = "Postgres partial typed answer"
        typed_bytes = (
            f"Question: {question}\nAnswer: {typed_text}\n"
        ).encode("utf-8")
        with self._client() as client:
            fingerprint = self._fingerprint(client)
            self._insert_documents(fingerprint)
            first_response = client.post(self.prepare_url)
            self.assertEqual(first_response.status_code, 200, first_response.text)
            first = first_response.json()
            self.assertEqual(first["manifest_version"], 1)
            self.assertEqual(first["artifacts"]["follow_up"]["state"], "missing")
        self.store.engine.dispose()

        reopened = Store(self.database_url)
        try:
            failed = deepcopy(first)
            failed_draft = failed["artifacts"]["draft_answers"]
            failed_draft["states"] = ["generation_failed", "unsupported"]
            failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
            failed_draft["review_required"] = True
            failed["artifacts"]["follow_up"].update({
                "artifact_id": "unbound-follow-up",
                "version": 1,
                "sha256": {"txt": "b" * 64},
            })
            digest = self._replace_manifest(reopened, 1, failed)
            with self._client(reopened) as client:
                partial = client.get(self.versions_url + "/latest").json()
                self.assertEqual(partial["manifest_id"], digest)
                self.assertEqual(
                    partial["invalid_artifacts"],
                    ["draft_answers", "follow_up"],
                )
                old_follow_up = client.get(self.versions_url + "/1/follow-up")
                self.assertEqual(old_follow_up.status_code, 409)
                writer_one = client.post(self.prepare_url, json={
                    "generate": True,
                    "expected_profile_version": self.version,
                    "expected_manifest_version": 1,
                    "answers": [{
                        "question": question,
                        "text": typed_text,
                        "reviewed": True,
                    }],
                })
                self.assertEqual(writer_one.status_code, 200, writer_one.text)
                second = writer_one.json()
                self.assertEqual(second["manifest_version"], 2)
                self.assertNotIn("invalid_artifacts", second)
                self.assertEqual(second["profile"], first["profile"])
                self.assertEqual(second["job"], first["job"])
                for name in ("tailored_resume", "cover_letter"):
                    self.assertEqual(
                        second["artifacts"][name], first["artifacts"][name], name)
                draft = second["artifacts"]["draft_answers"]
                self.assertEqual(draft["version"], 2)
                self.assertEqual(
                    draft["sha256"]["txt"],
                    hashlib.sha256(typed_bytes).hexdigest(),
                )
                download = client.get(
                    f"/profiles/{PROFILE_ID}/documents/{draft['artifact_id']}/txt")
                self.assertEqual(download.status_code, 200)
                self.assertEqual(download.content, typed_bytes)
                follow_up = second["artifacts"]["follow_up"]
                self.assertEqual(follow_up["state"], "missing")
                self.assertFalse(any(key in follow_up for key in (
                    "artifact_id", "version", "sha256")))
                self.assertEqual(
                    client.get(self.versions_url + "/2/follow-up").status_code, 404)
                self.assertEqual(
                    client.get(self.versions_url + "/1").json(), partial)
                self.assertEqual(
                    [row["manifest_version"] for row in self._kit_rows(reopened)],
                    [1, 2],
                )

                tracked = client.put(self.base + "/tracking/status", json={
                    "status": "APPLIED",
                    "request_id": "pg-repeat-partial-applied",
                })
                self.assertEqual(tracked.status_code, 200, tracked.text)
                writer_two = client.post(self.prepare_url)
                self.assertEqual(writer_two.status_code, 200, writer_two.text)
                third = writer_two.json()
                self.assertEqual(third["manifest_version"], 3)
                self.assertNotIn("invalid_artifacts", third)
                for name in ("tailored_resume", "cover_letter", "draft_answers"):
                    self.assertEqual(
                        third["artifacts"][name], second["artifacts"][name], name)
                new_follow_up = third["artifacts"]["follow_up"]
                self.assertEqual(new_follow_up["state"], "review_required")
                downloaded = client.get(self.versions_url + "/3/follow-up")
                self.assertEqual(downloaded.status_code, 200)
                self.assertEqual(
                    hashlib.sha256(downloaded.content).hexdigest(),
                    new_follow_up["sha256"]["txt"],
                )
                self.assertEqual(
                    client.get(self.versions_url + "/2/follow-up").status_code, 404)
                self.assertEqual(
                    client.get(self.versions_url + "/1/follow-up").status_code, 409)
                self.assertEqual(
                    client.get(self.versions_url + "/1").json(), partial)
                self.assertEqual(
                    client.get(self.versions_url + "/2").json(), second)
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), third)
                self.assertEqual(
                    [row["manifest_version"] for row in self._kit_rows(reopened)],
                    [1, 2, 3],
                )
                for expected_version in (2, 3):
                    retry = client.post(self.prepare_url, json={
                        "generate": True,
                        "expected_profile_version": self.version,
                        "expected_manifest_version": expected_version,
                        "answers": [{
                            "question": question,
                            "text": typed_text,
                            "reviewed": True,
                        }],
                    })
                    self.assertEqual(retry.status_code, 200, retry.text)
                    self.assertEqual(retry.json(), third)
                with reopened.engine.connect() as connection:
                    export_versions = connection.execute(select(
                        m.documents.c.version,
                    ).where(
                        m.documents.c.application_id == self.application_id,
                        m.documents.c.kind == "application-answer-export",
                    ).order_by(m.documents.c.version)).scalars().all()
                    self.assertEqual(list(export_versions), [1, 2])
                    application = connection.execute(select(
                        m.applications.c.state, m.applications.c.submitted_at,
                    ).where(
                        m.applications.c.id == self.application_id,
                    )).one()
                    self.assertEqual(tuple(application), ("PREPARED", None))
                    self.assertIsNone(connection.execute(
                        select(m.operations.c.id)).first())
        finally:
            reopened.engine.dispose()

    def test_reopened_identical_retry_after_unrelated_job_preparation_reuses_latest(self):
        typed_text = "Postgres typed answer across unrelated preparation"
        typed_bytes = (
            f"Question: {QUESTION}\nAnswer: {typed_text}\n"
        ).encode("utf-8")
        with self._client() as client:
            fingerprint = self._fingerprint(client)
            self._insert_documents(fingerprint)
            first_response = client.post(self.prepare_url)
            self.assertEqual(first_response.status_code, 200, first_response.text)
            first = first_response.json()
            self.assertEqual(first["manifest_version"], 1)
            self.assertEqual(first["artifacts"]["follow_up"]["state"], "missing")
        self.store.engine.dispose()

        reopened = Store(self.database_url)
        try:
            failed = deepcopy(first)
            failed_draft = failed["artifacts"]["draft_answers"]
            failed_draft["states"] = ["generation_failed", "unsupported"]
            failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
            failed_draft["review_required"] = True
            failed["artifacts"]["follow_up"].update({
                "artifact_id": "unbound-follow-up",
                "version": 1,
                "sha256": {"txt": "b" * 64},
            })
            digest = self._replace_manifest(reopened, 1, failed)
            with self._client(reopened) as client:
                partial = client.get(self.versions_url + "/latest").json()
                self.assertEqual(partial["manifest_id"], digest)
                self.assertEqual(
                    partial["invalid_artifacts"],
                    ["draft_answers", "follow_up"],
                )
                writer_one = client.post(self.prepare_url, json={
                    "generate": True,
                    "expected_profile_version": self.version,
                    "expected_manifest_version": 1,
                    "answers": [{
                        "question": QUESTION,
                        "text": typed_text,
                        "reviewed": True,
                    }],
                })
                self.assertEqual(writer_one.status_code, 200, writer_one.text)
                second = writer_one.json()
                self.assertEqual(second["manifest_version"], 2)
                self.assertNotIn("invalid_artifacts", second)
                self.assertEqual(second["artifacts"]["draft_answers"]["version"], 2)
                self.assertEqual(second["artifacts"]["follow_up"]["state"], "missing")
                self.assertEqual(
                    client.get(self.versions_url + "/1/follow-up").status_code, 409)
                self.assertEqual(
                    client.get(self.versions_url + "/2/follow-up").status_code, 404)

                with reopened.engine.begin() as connection:
                    connection.execute(update(m.jobs).where(
                        m.jobs.c.id == "pg-kit-job",
                    ).values(title="Unrelated Postgres Job Title"))
                unrelated = client.post(self.prepare_url)
                self.assertEqual(unrelated.status_code, 200, unrelated.text)
                third = unrelated.json()
                self.assertEqual(third["manifest_version"], 3)
                self.assertNotEqual(
                    third["job"]["fingerprint"], first["job"]["fingerprint"])
                draft = third["artifacts"]["draft_answers"]
                self.assertEqual(
                    draft["artifact_id"],
                    second["artifacts"]["draft_answers"]["artifact_id"],
                )
                self.assertEqual(
                    draft["sha256"]["txt"],
                    hashlib.sha256(typed_bytes).hexdigest(),
                )
                self.assertIn("stale", draft["states"])
                self.assertEqual(draft["state"], "review_required")
                self.assertEqual(third["artifacts"]["follow_up"]["state"], "missing")
                self.assertEqual(
                    client.get(self.versions_url + "/1/follow-up").status_code, 409)
                self.assertEqual(
                    client.get(self.versions_url + "/2/follow-up").status_code, 404)
                self.assertEqual(
                    client.get(self.versions_url + "/3/follow-up").status_code, 404)
                self.assertEqual(
                    [row["manifest_version"] for row in self._kit_rows(reopened)],
                    [1, 2, 3],
                )
        finally:
            reopened.engine.dispose()

        reopened = Store(self.database_url)
        try:
            with self._client(reopened) as client:
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), third)
                for stale_base in (1, 2):
                    retry = client.post(self.prepare_url, json={
                        "generate": True,
                        "expected_profile_version": self.version,
                        "expected_manifest_version": stale_base,
                        "answers": [{
                            "question": QUESTION,
                            "text": typed_text,
                            "reviewed": True,
                        }],
                    })
                    self.assertEqual(retry.status_code, 200, retry.text)
                    self.assertEqual(retry.json(), third)
                    self.assertEqual(
                        client.get(self.versions_url + "/latest").json(), third)
                different = client.post(self.prepare_url, json={
                    "generate": True,
                    "expected_profile_version": self.version,
                    "expected_manifest_version": 1,
                    "answers": [{
                        "question": QUESTION,
                        "text": "Different Postgres text",
                        "reviewed": True,
                    }],
                })
                self.assertEqual(different.status_code, 409, different.text)
                self.assertEqual(different.json()["detail"]["code"],
                                 "APPLICATION_KIT_MANIFEST_CHANGED")
                self.assertEqual(
                    client.get(self.versions_url + "/1").json(), partial)
                self.assertEqual(
                    client.get(self.versions_url + "/2").json(), second)
                download = client.get(
                    f"/profiles/{PROFILE_ID}/documents/{draft['artifact_id']}/txt")
                self.assertEqual(download.status_code, 200)
                self.assertEqual(download.content, typed_bytes)
                with reopened.engine.connect() as connection:
                    self.assertEqual(
                        [row["manifest_version"] for row in self._kit_rows(reopened)],
                        [1, 2, 3],
                    )
                    export_versions = connection.execute(select(
                        m.documents.c.version,
                    ).where(
                        m.documents.c.application_id == self.application_id,
                        m.documents.c.kind == "application-answer-export",
                    ).order_by(m.documents.c.version)).scalars().all()
                    self.assertEqual(list(export_versions), [1, 2])
                    audits = connection.execute(select(m.audit.c.id).where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action == "APPLICATION_KIT_PREPARED",
                    )).all()
                    self.assertEqual(len(audits), 3)
                    application = connection.execute(select(
                        m.applications.c.state, m.applications.c.submitted_at,
                    ).where(
                        m.applications.c.id == self.application_id,
                    )).one()
                    self.assertEqual(tuple(application), ("PREPARED", None))
                    self.assertIsNone(connection.execute(
                        select(m.operations.c.id)).first())
        finally:
            reopened.engine.dispose()

    def test_reopened_archived_required_artifact_blocks_then_restores_stale_retry(self):
        typed_text = "Postgres typed answer across archive withdrawal"
        typed_bytes = (
            f"Question: {QUESTION}\nAnswer: {typed_text}\n"
        ).encode("utf-8")
        with self._client() as client:
            fingerprint = self._fingerprint(client)
            self._insert_documents(fingerprint)
            first_response = client.post(self.prepare_url)
            self.assertEqual(first_response.status_code, 200, first_response.text)
            first = first_response.json()
        self.store.engine.dispose()

        reopened = Store(self.database_url)
        try:
            failed = deepcopy(first)
            failed_draft = failed["artifacts"]["draft_answers"]
            failed_draft["states"] = ["generation_failed", "unsupported"]
            failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
            failed_draft["review_required"] = True
            failed["artifacts"]["follow_up"].update({
                "artifact_id": "unbound-follow-up",
                "version": 1,
                "sha256": {"txt": "b" * 64},
            })
            self._replace_manifest(reopened, 1, failed)
            with self._client(reopened) as client:
                writer_one = client.post(self.prepare_url, json={
                    "generate": True,
                    "expected_profile_version": self.version,
                    "expected_manifest_version": 1,
                    "answers": [{
                        "question": QUESTION,
                        "text": typed_text,
                        "reviewed": True,
                    }],
                })
                self.assertEqual(writer_one.status_code, 200, writer_one.text)
                second = writer_one.json()
                self.assertEqual(second["manifest_version"], 2)
                with reopened.engine.begin() as connection:
                    connection.execute(update(m.jobs).where(
                        m.jobs.c.id == "pg-kit-job",
                    ).values(title="Unrelated Postgres Job Before Archive"))
                unrelated = client.post(self.prepare_url)
                self.assertEqual(unrelated.status_code, 200, unrelated.text)
                third = unrelated.json()
                self.assertEqual(third["manifest_version"], 3)
                rows_before = deepcopy(self._kit_rows(reopened))
                self.assertEqual(
                    [row["manifest_version"] for row in rows_before], [1, 2, 3])

                cover_id = f"{self.application_id}-cover-letter"
                archived = client.post(
                    f"/profiles/{PROFILE_ID}/document-library/{cover_id}/archive",
                    headers={"Idempotency-Key": "pg-archive-required-artifact"},
                )
                self.assertEqual(archived.status_code, 200, archived.text)
                self.assertTrue(archived.json()["archived"])
                self.assertEqual(deepcopy(self._kit_rows(reopened)), rows_before)
                partial = client.get(self.versions_url + "/latest")
                self.assertEqual(partial.status_code, 200, partial.text)
                partial_body = partial.json()
                self.assertEqual(partial_body["manifest_id"], third["manifest_id"])
                self.assertEqual(partial_body["invalid_artifacts"], ["cover_letter"])
                self.assertEqual(
                    partial_body["artifacts"]["draft_answers"],
                    third["artifacts"]["draft_answers"],
                )
                for stale_base in (1, 2):
                    refused = client.post(self.prepare_url, json={
                        "generate": True,
                        "expected_profile_version": self.version,
                        "expected_manifest_version": stale_base,
                        "answers": [{
                            "question": QUESTION,
                            "text": typed_text,
                            "reviewed": True,
                        }],
                    })
                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.assertEqual(refused.json()["detail"]["code"],
                                     "APPLICATION_KIT_MANIFEST_CHANGED")
                self.assertEqual(deepcopy(self._kit_rows(reopened)), rows_before)
                download = client.get(
                    f"/profiles/{PROFILE_ID}/documents/"
                    f"{third['artifacts']['draft_answers']['artifact_id']}/txt")
                self.assertEqual(download.status_code, 200)
                self.assertEqual(download.content, typed_bytes)
                self.assertEqual(
                    client.get(self.versions_url + "/1/follow-up").status_code, 409)
                self.assertEqual(
                    client.get(self.versions_url + "/2/follow-up").status_code, 404)
                self.assertEqual(
                    client.get(self.versions_url + "/3/follow-up").status_code, 404)

                restored = client.post(
                    f"/profiles/{PROFILE_ID}/document-library/{cover_id}/restore",
                    headers={"Idempotency-Key": "pg-restore-required-artifact"},
                )
                self.assertEqual(restored.status_code, 200, restored.text)
                self.assertFalse(restored.json()["archived"])
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), third)
                self.assertEqual(
                    client.get(self.versions_url + "/2").json(), second)
                for stale_base in (1, 2):
                    retry = client.post(self.prepare_url, json={
                        "generate": True,
                        "expected_profile_version": self.version,
                        "expected_manifest_version": stale_base,
                        "answers": [{
                            "question": QUESTION,
                            "text": typed_text,
                            "reviewed": True,
                        }],
                    })
                    self.assertEqual(retry.status_code, 200, retry.text)
                    self.assertEqual(retry.json(), third)
                self.assertEqual(deepcopy(self._kit_rows(reopened)), rows_before)
                with reopened.engine.connect() as connection:
                    export_versions = connection.execute(select(
                        m.documents.c.version,
                    ).where(
                        m.documents.c.application_id == self.application_id,
                        m.documents.c.kind == "application-answer-export",
                    ).order_by(m.documents.c.version)).scalars().all()
                    self.assertEqual(list(export_versions), [1, 2])
                    audits = connection.execute(select(
                        m.audit.c.action,
                    ).where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action.in_((
                            "APPLICATION_KIT_PREPARED",
                            "APPLICATION_ANSWERS_EXPORTED",
                            "DOCUMENT_ARCHIVED",
                            "DOCUMENT_ARCHIVE_RESTORED",
                        )),
                    )).scalars().all()
                    self.assertEqual(audits.count("APPLICATION_KIT_PREPARED"), 3)
                    self.assertEqual(
                        audits.count("APPLICATION_ANSWERS_EXPORTED"), 1)
                    self.assertEqual(audits.count("DOCUMENT_ARCHIVED"), 1)
                    self.assertEqual(
                        audits.count("DOCUMENT_ARCHIVE_RESTORED"), 1)
                    application = connection.execute(select(
                        m.applications.c.state, m.applications.c.submitted_at,
                    ).where(
                        m.applications.c.id == self.application_id,
                    )).one()
                    self.assertEqual(tuple(application), ("PREPARED", None))
                    self.assertIsNone(connection.execute(
                        select(m.operations.c.id)).first())
        finally:
            reopened.engine.dispose()

    def test_reopened_selected_replacement_document_rebinds_pending_retry_once(self):
        typed_text = "Postgres pending answer bound to replacement document"
        typed_bytes = (
            f"Question: {QUESTION}\nAnswer: {typed_text}\n"
        ).encode("utf-8")
        with self._client() as client:
            fingerprint = self._fingerprint(client)
            self._insert_documents(fingerprint)
            first_response = client.post(self.prepare_url)
            self.assertEqual(first_response.status_code, 200, first_response.text)
            first = first_response.json()
        self.store.engine.dispose()

        reopened = Store(self.database_url)
        try:
            failed = deepcopy(first)
            failed_draft = failed["artifacts"]["draft_answers"]
            failed_draft["states"] = ["generation_failed", "unsupported"]
            failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
            failed_draft["review_required"] = True
            failed["artifacts"]["follow_up"].update({
                "artifact_id": "unbound-follow-up",
                "version": 1,
                "sha256": {"txt": "b" * 64},
            })
            failed_id = self._replace_manifest(reopened, 1, failed)
            with self._client(reopened) as client:
                writer_one = client.post(self.prepare_url, json={
                    "generate": True,
                    "expected_profile_version": self.version,
                    "expected_manifest_version": 1,
                    "answers": [{
                        "question": QUESTION,
                        "text": typed_text,
                        "reviewed": True,
                    }],
                })
                self.assertEqual(writer_one.status_code, 200, writer_one.text)
                second = writer_one.json()
                self.assertEqual(second["manifest_version"], 2)
                with reopened.engine.begin() as connection:
                    connection.execute(update(m.jobs).where(
                        m.jobs.c.id == "pg-kit-job",
                    ).values(
                        title="Unrelated Postgres Job Before Replacement Selection"))
                unrelated = client.post(self.prepare_url)
                self.assertEqual(unrelated.status_code, 200, unrelated.text)
                third = unrelated.json()
                self.assertEqual(third["manifest_version"], 3)
                rows_before = deepcopy(self._kit_rows(reopened))
                self.assertEqual(
                    [row["manifest_version"] for row in rows_before], [1, 2, 3])

                cover_id = f"{self.application_id}-cover-letter"
                archived = client.post(
                    f"/profiles/{PROFILE_ID}/document-library/{cover_id}/archive",
                    headers={"Idempotency-Key": "pg-archive-selected-cover"},
                )
                self.assertEqual(archived.status_code, 200, archived.text)
                self.assertTrue(archived.json()["archived"])
                partial = client.get(self.versions_url + "/latest").json()
                self.assertEqual(partial["manifest_id"], third["manifest_id"])
                self.assertEqual(partial["invalid_artifacts"], ["cover_letter"])

                replacement_id = f"0{cover_id}"
                replacement_digest = hashlib.sha256(
                    b"postgres replacement valid cover letter").hexdigest()
                with reopened.engine.begin() as connection:
                    connection.execute(m.documents.insert().values(
                        id=replacement_id,
                        application_id=self.application_id,
                        kind="cover-letter",
                        version=1,
                        profile_version=self.version,
                        files={},
                        fact_ids=["python", "sql"],
                        sha256={"txt": replacement_digest},
                        template="fixture",
                        created_at="2026-12-27T00:00:00Z",
                        generation_context={
                            "job_fingerprint": third["job"]["fingerprint"],
                        },
                    ))
        finally:
            reopened.engine.dispose()

        reopened = Store(self.database_url)
        try:
            with self._client(reopened) as client:
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), partial)
                preview = client.get(self.prepare_url)
                self.assertEqual(preview.status_code, 200, preview.text)
                preview_cover = preview.json()["artifacts"]["cover_letter"]
                self.assertEqual(preview_cover["artifact_id"], replacement_id)
                self.assertEqual(preview_cover["state"], "ready")
                self.assertEqual(preview_cover["states"], [])
                self.assertEqual(
                    preview_cover["sha256"], {"txt": replacement_digest})
                for stale_base in (1, 2):
                    refused = client.post(self.prepare_url, json={
                        "generate": True,
                        "expected_profile_version": self.version,
                        "expected_manifest_version": stale_base,
                        "answers": [{
                            "question": QUESTION,
                            "text": typed_text,
                            "reviewed": True,
                        }],
                    })
                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.assertEqual(refused.json()["detail"]["code"],
                                     "APPLICATION_KIT_MANIFEST_CHANGED")
                self.assertEqual(deepcopy(self._kit_rows(reopened)), rows_before)
                download = client.get(
                    f"/profiles/{PROFILE_ID}/documents/"
                    f"{third['artifacts']['draft_answers']['artifact_id']}/txt")
                self.assertEqual(download.status_code, 200)
                self.assertEqual(download.content, typed_bytes)
                self.assertEqual(
                    client.get(self.versions_url + "/1/follow-up").status_code, 409)
                self.assertEqual(
                    client.get(self.versions_url + "/2/follow-up").status_code, 404)
                self.assertEqual(
                    client.get(self.versions_url + "/3/follow-up").status_code, 404)

                rebound = client.post(self.prepare_url, json={
                    "generate": True,
                    "expected_profile_version": self.version,
                    "expected_manifest_version": 3,
                    "answers": [{
                        "question": QUESTION,
                        "text": typed_text,
                        "reviewed": True,
                    }],
                })
                self.assertEqual(rebound.status_code, 200, rebound.text)
                fourth = rebound.json()
                self.assertEqual(fourth["manifest_version"], 4)
                self.assertNotIn("invalid_artifacts", fourth)
                self.assertEqual(fourth["profile"], second["profile"])
                self.assertEqual(fourth["job"], third["job"])
                rebound_cover = fourth["artifacts"]["cover_letter"]
                self.assertEqual(rebound_cover["artifact_id"], replacement_id)
                self.assertEqual(rebound_cover["state"], "ready")
                self.assertEqual(rebound_cover["states"], [])
                self.assertEqual(
                    rebound_cover["sha256"], {"txt": replacement_digest})
                rebound_draft = fourth["artifacts"]["draft_answers"]
                self.assertEqual(rebound_draft["version"], 3)
                self.assertEqual(
                    rebound_draft["sha256"]["txt"],
                    hashlib.sha256(typed_bytes).hexdigest(),
                )
                self.assertEqual(
                    fourth["artifacts"]["follow_up"]["state"], "missing")
                for stale_base in (3, 4, 4):
                    retry = client.post(self.prepare_url, json={
                        "generate": True,
                        "expected_profile_version": self.version,
                        "expected_manifest_version": stale_base,
                        "answers": [{
                            "question": QUESTION,
                            "text": typed_text,
                            "reviewed": True,
                        }],
                    })
                    self.assertEqual(retry.status_code, 200, retry.text)
                    self.assertEqual(retry.json(), fourth)
                rows_after = deepcopy(self._kit_rows(reopened))
                self.assertEqual(
                    [row["manifest_version"] for row in rows_after], [1, 2, 3, 4])
                self.assertEqual(rows_after[:3], rows_before)
                v1_readback = client.get(self.versions_url + "/1").json()
                self.assertEqual(v1_readback["manifest_id"], failed_id)
                self.assertEqual(
                    v1_readback["invalid_artifacts"],
                    ["cover_letter", "draft_answers", "follow_up"],
                )
                self.assertEqual(
                    client.get(self.versions_url + "/2").json()["manifest_id"],
                    second["manifest_id"],
                )
                self.assertEqual(
                    client.get(self.versions_url + "/2").json()["invalid_artifacts"],
                    ["cover_letter"],
                )
                self.assertEqual(
                    client.get(self.versions_url + "/latest").json(), fourth)
                self.assertEqual(
                    client.get(self.versions_url + "/3/follow-up").status_code, 404)
                self.assertEqual(
                    client.get(self.versions_url + "/4/follow-up").status_code, 404)
                with reopened.engine.connect() as connection:
                    export_versions = connection.execute(select(
                        m.documents.c.version,
                    ).where(
                        m.documents.c.application_id == self.application_id,
                        m.documents.c.kind == "application-answer-export",
                    ).order_by(m.documents.c.version)).scalars().all()
                    self.assertEqual(list(export_versions), [1, 2, 3])
                    audits = connection.execute(select(
                        m.audit.c.action,
                    ).where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action.in_((
                            "APPLICATION_KIT_PREPARED",
                            "APPLICATION_ANSWERS_EXPORTED",
                            "DOCUMENT_ARCHIVED",
                        )),
                    )).scalars().all()
                    self.assertEqual(audits.count("APPLICATION_KIT_PREPARED"), 4)
                    self.assertEqual(
                        audits.count("APPLICATION_ANSWERS_EXPORTED"), 2)
                    self.assertEqual(audits.count("DOCUMENT_ARCHIVED"), 1)
                    application = connection.execute(select(
                        m.applications.c.state, m.applications.c.submitted_at,
                    ).where(
                        m.applications.c.id == self.application_id,
                    )).one()
                    self.assertEqual(tuple(application), ("PREPARED", None))
                    self.assertIsNone(connection.execute(
                        select(m.operations.c.id)).first())
                    self.assertIsNone(connection.execute(
                        select(m.attempts.c.id)).first())
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
