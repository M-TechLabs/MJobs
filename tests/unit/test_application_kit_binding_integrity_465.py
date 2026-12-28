"""Disjoint ordinary-caller binding integrity checks for #465 / MJ-REF-054.

Uses only synthetic local records, temporary SQLite databases and mounted API
clients. Covers failed edited-answer retries and reopened persisted-manifest
lineage validation without provider, network or submission behavior.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


PROFILE_ID = "fixture"
QUESTION = "Preferred working language?"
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


def _replace_persisted_manifest(store, app_id, manifest_version, manifest):
    digest = _resign_manifest(manifest)
    with store.engine.begin() as connection:
        connection.execute(update(m.application_kit_manifests).where(
            m.application_kit_manifests.c.application_id == app_id,
            m.application_kit_manifests.c.manifest_version == manifest_version,
        ).values(manifest=manifest, manifest_id=digest))
    return digest


def _create_application(tmp_path: Path, *, name: str, applied: bool = False):
    root = tmp_path / name
    root.mkdir()
    database = root / "kit.sqlite"
    output = root / "artifacts"
    store = Store(f"sqlite:///{database.as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    version = store.save_profile(dict(PROFILE))
    company_id = f"{name}-co"
    job_id = f"{name}-job"
    route_id = f"{name}-route"
    app_id = identity(name, PROFILE_ID)
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": company_id,
            "name": "Synthetic Binding Co",
            "domain": f"{name}.example.invalid",
        })
        upsert(connection, m.jobs, {
            "id": job_id,
            "company_id": company_id,
            "requisition": name,
            "title": "Synthetic Binding Engineer",
            "description": "Responsibilities: Build and maintain Python services.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
        })
        upsert(connection, m.routes, {
            "id": route_id,
            "job_id": job_id,
            "company_id": company_id,
            "provider": "mock-ats",
            "tenant": name,
            "requisition": name,
            "url": f"http://127.0.0.1:1/jobs/{name}",
        })
        connection.execute(m.applications.insert().values(
            id=app_id,
            job_id=job_id,
            route_id=route_id,
            profile_id=PROFILE_ID,
            profile_version=version,
            state="PREPARED",
            target="MOCK",
            fact_ids=[],
            trace=[],
            created_at="2026-12-27T00:00:00Z",
        ))
    verify_job_company(store, {
        "id": job_id,
        "company_id": company_id,
        "company": "Synthetic Binding Co",
    })
    if applied:
        set_application_pipeline_status(
            store, PROFILE_ID, app_id, "APPLIED", f"{name}-status")
    return store, database, output, app_id


def _client(store, output):
    return TestClient(create_app(
        store, "http://127.0.0.1:1", output,
        "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
    ))


def _insert_mocked_documents(store, app_id):
    from services.applications.kit_manifest import (
        _build_manifest_on_connection,
    )

    with store.engine.connect() as connection:
        manifest = _build_manifest_on_connection(
            store, connection, PROFILE_ID, app_id)
    fingerprint = manifest["job"]["fingerprint"]
    version = store.profile(PROFILE_ID)["version"]
    documents = []
    with store.engine.begin() as connection:
        for kind in ("resume", "cover-letter"):
            document_id = f"{app_id}-{kind}"
            digest = hashlib.sha256(f"synthetic {kind}".encode("utf-8")).hexdigest()
            connection.execute(m.documents.insert().values(
                id=document_id,
                application_id=app_id,
                kind=kind,
                version=1,
                profile_version=version,
                files={},
                fact_ids=["python"],
                sha256={"txt": digest},
                template="fixture",
                created_at="2026-12-27T00:00:00Z",
                generation_context={"job_fingerprint": fingerprint},
            ))
            documents.append((document_id, digest))
    return fingerprint, documents


def test_failed_edited_answer_export_omits_prior_export_across_reopen(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="answer-retry", applied=True)
    _insert_mocked_documents(store, app_id)
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"

    def request(text):
        return {"generate": True, "answers": [{
            "question": QUESTION, "text": text, "reviewed": True,
        }]}

    first_text = "English fixture"
    edited_text = "English and Spanish fixture"
    with _client(store, output) as client:
        first_response = client.post(manifest_url, json=request(first_text))
        assert first_response.status_code == 200, first_response.text
        first = first_response.json()
        assert first["manifest_version"] == 1
        first_draft = first["artifacts"]["draft_answers"]
        first_document_id = first_draft["artifact_id"]
        first_digest = first_draft["sha256"]["txt"]
        assert first_digest == hashlib.sha256(
            f"Question: {QUESTION}\nAnswer: {first_text}\n".encode("utf-8")
        ).hexdigest()
        downloaded = client.get(f"/profiles/{PROFILE_ID}/documents/{first_document_id}/txt")
        assert downloaded.status_code == 200
        assert hashlib.sha256(downloaded.content).hexdigest() == first_digest
        assert first_text.encode("utf-8") in downloaded.content
        assert first["artifacts"]["follow_up"]["state"] == "review_required"
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            with patch(
                "services.documents.answers.export_answers",
                side_effect=OSError("private synthetic storage failure"),
            ):
                failed_response = client.post(manifest_url, json=request(edited_text))
                assert failed_response.status_code == 200, failed_response.text
                second = failed_response.json()
                assert second["manifest_version"] == 2
                assert second["manifest_id"] != first["manifest_id"]
                assert second["mode"] == "PREPARATION_ONLY"
                assert second["submission_authorized"] is False
                assert second["send_authorized"] is False
                assert second["review_required"] is True
                failed_draft = second["artifacts"]["draft_answers"]
                assert failed_draft["state"] == "missing"
                assert failed_draft["states"] == ["generation_failed"]
                assert failed_draft["review_required"] is True
                assert failed_draft["generation_error"] == "ANSWER_EXPORT_FAILED"
                for field in ("artifact_id", "version", "sha256"):
                    assert field not in failed_draft
                assert "private synthetic storage failure" not in failed_response.text
                assert client.post(manifest_url, json=request(edited_text)).json() == second

            assert client.get(base + "/application-kit-manifests/1").json() == first
            assert client.get(base + "/application-kit-manifests/latest").json() == second
            prior = client.get(
                f"/profiles/{PROFILE_ID}/documents/{first_document_id}/txt")
            assert prior.status_code == 200
            assert hashlib.sha256(prior.content).hexdigest() == first_digest

            retried_response = client.post(manifest_url, json=request(edited_text))
            assert retried_response.status_code == 200, retried_response.text
            third = retried_response.json()
            assert third["manifest_version"] == 3
            retried_draft = third["artifacts"]["draft_answers"]
            assert retried_draft["artifact_id"] != first_document_id
            assert retried_draft["version"] == 2
            assert retried_draft["sha256"]["txt"] != first_digest
            assert retried_draft["state"] == "review_required"
            assert "unsupported" in retried_draft["states"]
            assert client.get(base + "/application-kit-manifests/2").json() == second
            payload = client.get(
                f"/profiles/{PROFILE_ID}/documents/"
                f"{retried_draft['artifact_id']}/txt")
            assert payload.status_code == 200
            assert hashlib.sha256(payload.content).hexdigest() == (
                retried_draft["sha256"]["txt"])
    finally:
        reopened.engine.dispose()

    with reopened.engine.connect() as connection:
        rows = connection.execute(select(
            m.application_kit_manifests.c.manifest_version,
        ).where(
            m.application_kit_manifests.c.application_id == app_id,
        ).order_by(m.application_kit_manifests.c.manifest_version)).scalars().all()
        assert rows == [1, 2, 3]
        exports = connection.execute(select(m.documents.c.version).where(
            m.documents.c.application_id == app_id,
            m.documents.c.kind == "application-answer-export",
        ).order_by(m.documents.c.version)).scalars().all()
        assert exports == [1, 2]
        application = connection.execute(select(
            m.applications.c.state, m.applications.c.submitted_at,
        ).where(m.applications.c.id == app_id)).one()
        assert tuple(application) == ("PREPARED", None)
        assert connection.execute(select(m.operations.c.id)).first() is None


def test_reopened_mismatched_persisted_manifest_and_digests_fail_closed(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="binding-mismatch")
    fingerprint, documents = _insert_mocked_documents(store, app_id)
    document_id, _ = documents[0]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["tailored_resume"]["state"] == "ready"
        assert first["job"]["fingerprint"] == fingerprint
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            assert client.get(versions_url + "/1").json() == first
            with reopened.engine.begin() as connection:
                connection.execute(update(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == app_id,
                    m.application_kit_manifests.c.manifest_version == 1,
                ).values(manifest_id="b" * 64))
            for response in (
                client.get(versions_url + "/latest"),
                client.get(versions_url + "/1"),
                client.post(manifest_url),
            ):
                assert response.status_code == 409, response.text
                assert response.json()["detail"]["code"] == (
                    "APPLICATION_KIT_MANIFEST_CHANGED")
            with reopened.engine.begin() as connection:
                connection.execute(update(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == app_id,
                    m.application_kit_manifests.c.manifest_version == 1,
                ).values(manifest_id=first["manifest_id"]))
            assert client.get(versions_url + "/1").json() == first

            with reopened.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == document_id,
                ).values(sha256={"txt": "c" * 64}))
            for suffix in ("/latest", "/1"):
                response = client.get(versions_url + suffix)
                assert response.status_code == 200, response.text
                partial = response.json()
                assert partial["manifest_id"] == first["manifest_id"]
                assert partial["profile"] == first["profile"]
                assert partial["job"] == first["job"]
                assert partial["invalid_artifacts"] == ["tailored_resume"]
                assert partial["artifacts"]["cover_letter"] == first["artifacts"]["cover_letter"]
                assert partial["artifacts"]["draft_answers"] == first["artifacts"]["draft_answers"]
                assert partial["artifacts"]["follow_up"] == first["artifacts"]["follow_up"]
            regenerated = client.post(manifest_url)
            assert regenerated.status_code == 200, regenerated.text
            second = regenerated.json()
            assert second["manifest_version"] == 2
            assert "invalid_artifacts" not in second
            assert second["manifest_id"] != first["manifest_id"]
            assert second["profile"] == first["profile"]
            assert second["job"] == first["job"]
            assert second["artifacts"]["tailored_resume"]["sha256"] == {
                "txt": "c" * 64}
            assert second["artifacts"]["tailored_resume"]["artifact_id"] == (
                first["artifacts"]["tailored_resume"]["artifact_id"])
            for name in ("cover_letter", "draft_answers", "follow_up"):
                assert second["artifacts"][name] == first["artifacts"][name], name
            assert client.get(versions_url + "/latest").json() == second
            old = client.get(versions_url + "/1").json()
            assert old["manifest_id"] == first["manifest_id"]
            assert old["invalid_artifacts"] == ["tailored_resume"]
            preview = client.get(manifest_url)
            assert preview.status_code == 200, preview.text
            assert preview.json()["artifacts"]["tailored_resume"]["sha256"] == {
                "txt": "c" * 64}

            with reopened.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == document_id,
                ).values(sha256={"txt": "not-a-digest"}))
            preview = client.get(manifest_url)
            assert preview.status_code == 200, preview.text
            preview_body = preview.json()
            assert preview_body["artifacts"]["tailored_resume"] == {
                "artifact_type": "tailored_resume",
                "state": "missing",
                "review_required": True,
                "states": ["generation_failed"],
                "generation_error": "DOCUMENT_DIGEST_INVALID",
            }
            assert preview_body["artifacts"]["cover_letter"] == (
                first["artifacts"]["cover_letter"])
            assert preview_body["artifacts"]["follow_up"] == (
                first["artifacts"]["follow_up"])
            for suffix, version in (("/latest", second), ("/2", second),
                                    ("/1", first)):
                response = client.get(versions_url + suffix)
                assert response.status_code == 200, response.text
                partial = response.json()
                assert partial["manifest_id"] == version["manifest_id"]
                assert partial["invalid_artifacts"] == ["tailored_resume"]
                assert partial["artifacts"]["cover_letter"] == (
                    version["artifacts"]["cover_letter"])
                assert partial["artifacts"]["draft_answers"] == (
                    version["artifacts"]["draft_answers"])
                assert partial["artifacts"]["follow_up"] == (
                    version["artifacts"]["follow_up"])
            refused = client.post(manifest_url)
            assert refused.status_code == 409, refused.text
            assert refused.json()["detail"]["code"] == (
                "APPLICATION_KIT_MANIFEST_CHANGED")
            assert len(_kit_rows_for(reopened, app_id)) == 2

        with reopened.engine.connect() as connection:
            assert connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == app_id,
            )).scalars().all() == [1, 2]
            audits = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == app_id,
                m.audit.c.action == "APPLICATION_KIT_PREPARED",
            )).all()
            assert len(audits) == 2
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == app_id)).one()
            assert tuple(application) == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_readback_refuses_unbound_and_failed_artifact_bindings(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="binding-refusal")
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"
    version = store.profile(PROFILE_ID)["version"]
    answer_id = f"{app_id}-answer-export"

    with _client(store, output) as client:
        first = client.post(manifest_url).json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["draft_answers"]["state"] == "missing"
        with store.engine.begin() as connection:
            connection.execute(m.documents.insert().values(
                id=answer_id,
                application_id=app_id,
                kind="application-answer-export",
                version=1,
                profile_version=version,
                files={},
                fact_ids=[],
                sha256={"txt": hashlib.sha256(b"synthetic answers").hexdigest()},
                template="fixture",
                created_at="2026-12-27T00:00:00Z",
                generation_context={
                    "job_fingerprint": fingerprint,
                    "items": [{"question": QUESTION, "answer_id": "answer-1"}],
                },
            ))
        second = client.post(manifest_url).json()
        assert second["manifest_version"] == 2
        assert second["artifacts"]["draft_answers"]["artifact_id"] == answer_id
        assert "generation_failed" not in second["artifacts"]["draft_answers"]["states"]
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            assert client.get(versions_url + "/1").json() == first
            assert client.get(versions_url + "/2").json() == second

            def assert_mismatch(response):
                assert response.status_code == 409, response.text
                assert response.json()["detail"]["code"] == (
                    "APPLICATION_KIT_MANIFEST_CHANGED")

            def assert_partial(response, invalid_artifact, expected):
                assert response.status_code == 200, response.text
                body = response.json()
                assert body["manifest_id"] == expected["manifest_id"]
                assert body["profile"] == expected["profile"]
                assert body["job"] == expected["job"]
                assert body["invalid_artifacts"] == [invalid_artifact]
                for name, artifact in expected["artifacts"].items():
                    if name != invalid_artifact:
                        assert body["artifacts"][name] == artifact
                return body

            # An unbound missing artifact carrying a stale binding is marked
            # invalid while valid selected artifacts and lineage stay readable.
            unbound_missing = deepcopy(first)
            unbound_missing["artifacts"]["draft_answers"].update({
                "artifact_id": "unbound-document",
                "version": 1,
                "sha256": {"txt": "a" * 64},
            })
            _replace_persisted_manifest(reopened, app_id, 1, unbound_missing)
            partial = assert_partial(
                client.get(versions_url + "/1"), "draft_answers", unbound_missing)
            assert partial["artifacts"]["draft_answers"] == (
                unbound_missing["artifacts"]["draft_answers"])
            _replace_persisted_manifest(reopened, app_id, 1, deepcopy(first))
            assert client.get(versions_url + "/1").json() == first

            # A non-missing artifact without its document binding is marked invalid.
            unbound_ready = deepcopy(second)
            unbound_ready["artifacts"]["tailored_resume"]["artifact_id"] = None
            _replace_persisted_manifest(reopened, app_id, 2, unbound_ready)
            partial = assert_partial(
                client.get(versions_url + "/latest"), "tailored_resume", unbound_ready)
            assert partial["artifacts"]["tailored_resume"] == (
                unbound_ready["artifacts"]["tailored_resume"])
            assert_partial(
                client.get(versions_url + "/2"), "tailored_resume", unbound_ready)
            regenerated = client.post(manifest_url)
            assert regenerated.status_code == 200, regenerated.text
            repaired = regenerated.json()
            assert repaired["manifest_version"] == 3
            assert "invalid_artifacts" not in repaired
            for name in ("tailored_resume", "cover_letter",
                         "draft_answers", "follow_up"):
                assert repaired["artifacts"][name] == second["artifacts"][name], name
            with reopened.engine.begin() as connection:
                connection.execute(m.application_kit_manifests.delete().where(
                    m.application_kit_manifests.c.application_id == app_id,
                    m.application_kit_manifests.c.manifest_version == 3,
                ))
            _replace_persisted_manifest(reopened, app_id, 2, deepcopy(second))
            assert client.get(versions_url + "/latest").json() == second

            # A missing follow-up carrying an artifact binding is marked invalid.
            unbound_follow_up = deepcopy(second)
            unbound_follow_up["artifacts"]["follow_up"].update({
                "artifact_id": "unbound-follow-up",
                "version": 1,
                "sha256": {"txt": "b" * 64},
            })
            _replace_persisted_manifest(reopened, app_id, 2, unbound_follow_up)
            assert_partial(
                client.get(versions_url + "/latest"), "follow_up", unbound_follow_up)
            assert_mismatch(client.get(versions_url + "/2/follow-up"))
            assert_mismatch(client.post(manifest_url))
            assert len(_kit_rows_for(reopened, app_id)) == 2
            _replace_persisted_manifest(reopened, app_id, 2, deepcopy(second))

            # The old failed-export shape (generation_failed with the prior
            # answer export still bound) is marked invalid while valid artifacts
            # and prior version history remain readable.
            failed_bound = deepcopy(second)
            failed_draft = failed_bound["artifacts"]["draft_answers"]
            failed_draft["states"] = ["generation_failed", "unsupported"]
            failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
            failed_draft["review_required"] = True
            _replace_persisted_manifest(reopened, app_id, 2, failed_bound)
            assert_partial(
                client.get(versions_url + "/latest"), "draft_answers", failed_bound)
            assert_partial(
                client.get(versions_url + "/2"), "draft_answers", failed_bound)
            regenerated = client.post(manifest_url)
            assert regenerated.status_code == 200, regenerated.text
            repaired = regenerated.json()
            assert repaired["manifest_version"] == 3
            assert "invalid_artifacts" not in repaired
            for name in ("tailored_resume", "cover_letter",
                         "draft_answers", "follow_up"):
                assert repaired["artifacts"][name] == second["artifacts"][name], name
            assert client.get(versions_url + "/latest").json() == repaired
            assert client.get(versions_url + "/2").json()["invalid_artifacts"] == [
                "draft_answers"]
            # Earlier normal history remains readable beside the repaired version.
            assert client.get(versions_url + "/1").json() == first

        with reopened.engine.connect() as connection:
            assert connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == app_id,
            ).order_by(m.application_kit_manifests.c.manifest_version)).scalars().all() == [1, 2, 3]
            assert connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == app_id)).one() == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_normal_historical_reopen_against_current_composition(tmp_path):
    from services.applications.kit_manifest import _build_manifest_on_connection

    store, database, output, app_id = _create_application(
        tmp_path, name="history-composition", applied=True)
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"
    version = store.profile(PROFILE_ID)["version"]
    with store.engine.connect() as connection:
        fingerprint = _build_manifest_on_connection(
            store, connection, PROFILE_ID, app_id)["job"]["fingerprint"]

    def insert_documents(document_version, doc_profile_version, job_fingerprint):
        with store.engine.begin() as connection:
            for kind in ("resume", "cover-letter"):
                digests = {
                    fmt: hashlib.sha256(
                        f"v{document_version} {kind} {fmt}".encode("utf-8")
                    ).hexdigest()
                    for fmt in ("docx", "pdf", "txt")
                }
                connection.execute(m.documents.insert().values(
                    id=f"{app_id}-{kind}-v{document_version}",
                    application_id=app_id,
                    kind=kind,
                    version=document_version,
                    profile_version=doc_profile_version,
                    files={},
                    fact_ids=["python"],
                    sha256=digests,
                    template="fixture",
                    created_at="2026-12-27T00:00:00Z",
                    generation_context={"job_fingerprint": job_fingerprint},
                ))

    insert_documents(1, version, fingerprint)
    with _client(store, output) as client:
        first_response = client.post(manifest_url)
        assert first_response.status_code == 200, first_response.text
        first = first_response.json()
        assert first["manifest_version"] == 1
        assert set(first["artifacts"]["tailored_resume"]["sha256"]) == {
            "docx", "pdf", "txt"}
        assert first["artifacts"]["follow_up"]["state"] == "review_required"

        # Advance the current job, profile and document composition.
        with store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == "history-composition-job",
            ).values(title="Synthetic Binding Engineer II"))
        changed = deepcopy(dict(PROFILE))
        changed["name"] = "Alex Composition Updated"
        updated_version = store.save_profile(changed)
        assert updated_version != version
        with store.engine.connect() as connection:
            updated_fingerprint = _build_manifest_on_connection(
                store, connection, PROFILE_ID, app_id)["job"]["fingerprint"]
        assert updated_fingerprint != fingerprint
        insert_documents(2, updated_version, updated_fingerprint)
        answer_id = f"{app_id}-answer-export-v2"
        with store.engine.begin() as connection:
            connection.execute(m.documents.insert().values(
                id=answer_id,
                application_id=app_id,
                kind="application-answer-export",
                version=2,
                profile_version=updated_version,
                files={},
                fact_ids=[],
                sha256={"txt": hashlib.sha256(b"updated answers").hexdigest()},
                template="fixture",
                created_at="2026-12-27T00:00:00Z",
                generation_context={
                    "job_fingerprint": updated_fingerprint,
                    "items": [{"question": QUESTION, "answer_id": "answer-2"}],
                },
            ))
            connection.execute(m.applications.update().where(
                m.applications.c.id == app_id,
            ).values(document_version=2))

        second_response = client.post(manifest_url)
        assert second_response.status_code == 200, second_response.text
        second = second_response.json()
        assert second["manifest_version"] == 2
        assert second["manifest_id"] != first["manifest_id"]
        assert second["job"]["fingerprint"] == updated_fingerprint
        assert second["profile"]["version"] == updated_version
        assert second["artifacts"]["tailored_resume"]["version"] == 2
        assert second["artifacts"]["draft_answers"]["artifact_id"] == answer_id
        assert second["artifacts"]["draft_answers"]["version"] == 2
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            historical = client.get(versions_url + "/1")
            assert historical.status_code == 200, historical.text
            assert historical.json() == first
            latest = client.get(versions_url + "/latest")
            assert latest.status_code == 200, latest.text
            assert latest.json() == second
            assert client.get(versions_url + "/2").json() == second
            replay = client.post(manifest_url)
            assert replay.status_code == 200, replay.text
            assert replay.json() == second

        with reopened.engine.connect() as connection:
            assert connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == app_id,
            ).order_by(m.application_kit_manifests.c.manifest_version)).scalars().all() == [1, 2]
            ids = connection.execute(select(m.documents.c.id).where(
                m.documents.c.application_id == app_id,
            )).scalars().all()
            assert f"{app_id}-resume-v1" in ids
            assert f"{app_id}-resume-v2" in ids
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == app_id)).one()
            assert tuple(application) == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_partial_invalid_artifact_readback_retains_valid_selected_artifacts_and_lineage(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="partial-readback", applied=True)
    _insert_mocked_documents(store, app_id)
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert set(first["artifacts"]) >= {
            "tailored_resume", "cover_letter", "draft_answers", "follow_up"}
        follow_up = first["artifacts"]["follow_up"]
        assert follow_up["state"] == "review_required"
        follow_up_bytes = client.get(versions_url + "/1/follow-up").content
        assert hashlib.sha256(follow_up_bytes).hexdigest() == follow_up["sha256"]["txt"]
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with reopened.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == f"{app_id}-cover-letter",
            ).values(sha256={"txt": "c" * 64}))
        with _client(reopened, output) as client:
            latest = client.get(versions_url + "/latest")
            assert latest.status_code == 200, latest.text
            partial = latest.json()
            assert partial["manifest_version"] == first["manifest_version"]
            assert partial["manifest_id"] == first["manifest_id"]
            assert partial["profile"] == first["profile"]
            assert partial["job"] == first["job"]
            assert partial["invalid_artifacts"] == ["cover_letter"]
            assert partial["artifacts"]["tailored_resume"] == first["artifacts"]["tailored_resume"]
            assert partial["artifacts"]["draft_answers"] == first["artifacts"]["draft_answers"]
            assert partial["artifacts"]["follow_up"] == first["artifacts"]["follow_up"]
            assert client.get(versions_url + "/1").json() == partial
            assert client.get(versions_url + "/1/follow-up").content == follow_up_bytes

            operator_text = "Operator text retained"
            regenerated = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": reopened.profile(PROFILE_ID)["version"],
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": operator_text,
                             "reviewed": True}],
            })
            assert regenerated.status_code == 200, regenerated.text
            second = regenerated.json()
            assert second["manifest_version"] == 2
            assert "invalid_artifacts" not in second
            assert second["manifest_id"] != first["manifest_id"]
            assert second["profile"] == first["profile"]
            assert second["job"] == first["job"]
            assert second["artifacts"]["tailored_resume"] == (
                first["artifacts"]["tailored_resume"])
            assert second["artifacts"]["follow_up"] == (
                first["artifacts"]["follow_up"])
            cover = second["artifacts"]["cover_letter"]
            assert cover["artifact_id"] == (
                first["artifacts"]["cover_letter"]["artifact_id"])
            assert cover["version"] == 1
            assert cover["sha256"] == {"txt": "c" * 64}
            assert cover["state"] == "ready"
            draft = second["artifacts"]["draft_answers"]
            assert draft["version"] == 1
            assert "generation_failed" not in draft["states"]
            expected_bytes = (
                f"Question: {QUESTION}\nAnswer: {operator_text}\n"
            ).encode("utf-8")
            assert draft["sha256"]["txt"] == hashlib.sha256(
                expected_bytes).hexdigest()
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/{draft['artifact_id']}/txt")
            assert download.status_code == 200
            assert download.content == expected_bytes
            assert client.get(versions_url + "/latest").json() == second
            assert client.get(versions_url + "/1").json() == partial
            assert client.get(versions_url + "/1/follow-up").content == follow_up_bytes
            assert client.get(versions_url + "/2/follow-up").content == follow_up_bytes

        with reopened.engine.begin() as connection:
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == "partial-readback-job",
            ).values(title="Synthetic Changed After Regeneration"))
        with _client(reopened, output) as client:
            for version_url in (versions_url + "/1/follow-up",
                                versions_url + "/2/follow-up"):
                changed = client.get(version_url)
                assert changed.status_code == 409, changed.text
                assert changed.json()["detail"]["code"] == (
                    "APPLICATION_KIT_FOLLOW_UP_CHANGED")
            assert client.get(versions_url + "/latest").json() == second
        with reopened.engine.connect() as connection:
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2]
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == app_id)).one()
            assert tuple(application) == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id)).first() is None
            assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def _kit_rows_for(store, app_id):
    with store.engine.connect() as connection:
        return [dict(row) for row in connection.execute(
            select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == app_id,
            ).order_by(m.application_kit_manifests.c.manifest_version)
        ).mappings()]


def _insert_answer_export(store, app_id, fingerprint, *, version=1,
                          content=b"initial answers", question=QUESTION):
    profile_version = store.profile(PROFILE_ID)["version"]
    document_id = f"{app_id}-answer-export-v{version}"
    digest = hashlib.sha256(content).hexdigest()
    with store.engine.begin() as connection:
        connection.execute(m.documents.insert().values(
            id=document_id,
            application_id=app_id,
            kind="application-answer-export",
            version=version,
            profile_version=profile_version,
            files={},
            fact_ids=[],
            sha256={"txt": digest},
            template="fixture",
            created_at="2026-12-27T00:00:00Z",
            generation_context={
                "job_fingerprint": fingerprint,
                "items": [{"question": question, "answer_id": None}],
            },
        ))
    return document_id, digest


def _mark_draft_answers_failed(manifest):
    failed = deepcopy(manifest)
    draft = failed["artifacts"]["draft_answers"]
    draft["states"] = ["generation_failed", "unsupported"]
    draft["generation_error"] = "ANSWER_EXPORT_FAILED"
    draft["review_required"] = True
    return failed


def _mark_follow_up_unbound(manifest):
    failed = deepcopy(manifest)
    failed["artifacts"]["follow_up"].update({
        "artifact_id": "unbound-follow-up",
        "version": 1,
        "sha256": {"txt": "b" * 64},
    })
    return failed


def test_reopened_invalid_answer_artifact_regenerated_by_reviewed_edit_advances_lineage(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="regenerate-answer", applied=True)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    version = store.profile(PROFILE_ID)["version"]
    answer_id = f"{app_id}-answer-export"
    with store.engine.begin() as connection:
        connection.execute(m.documents.insert().values(
            id=answer_id,
            application_id=app_id,
            kind="application-answer-export",
            version=1,
            profile_version=version,
            files={},
            fact_ids=[],
            sha256={"txt": hashlib.sha256(b"initial answers").hexdigest()},
            template="fixture",
            created_at="2026-12-27T00:00:00Z",
            generation_context={
                "job_fingerprint": fingerprint,
                "items": [{"question": QUESTION, "answer_id": None}],
            },
        ))
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["draft_answers"]["artifact_id"] == answer_id
        follow_up = first["artifacts"]["follow_up"]
        follow_up_bytes = client.get(versions_url + "/1/follow-up").content
        assert hashlib.sha256(follow_up_bytes).hexdigest() == follow_up["sha256"]["txt"]
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        failed = deepcopy(first)
        failed_draft = failed["artifacts"]["draft_answers"]
        failed_draft["states"] = ["generation_failed", "unsupported"]
        failed_draft["generation_error"] = "ANSWER_EXPORT_FAILED"
        failed_draft["review_required"] = True
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        with _client(reopened, output) as client:
            partial = client.get(versions_url + "/latest")
            assert partial.status_code == 200, partial.text
            partial_body = partial.json()
            assert partial_body["manifest_id"] == failed_id
            assert partial_body["invalid_artifacts"] == ["draft_answers"]
            assert partial_body["artifacts"]["tailored_resume"] == (
                first["artifacts"]["tailored_resume"])
            assert partial_body["artifacts"]["cover_letter"] == (
                first["artifacts"]["cover_letter"])
            assert partial_body["artifacts"]["follow_up"] == (
                first["artifacts"]["follow_up"])

            operator_text = "Edited reviewed answer retained"
            regenerated = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": operator_text,
                             "reviewed": True}],
            })
            assert regenerated.status_code == 200, regenerated.text
            second = regenerated.json()
            assert second["manifest_version"] == 2
            assert "invalid_artifacts" not in second
            assert second["manifest_id"] != failed_id
            assert second["profile"] == first["profile"]
            assert second["job"] == first["job"]
            for name in ("tailored_resume", "cover_letter", "follow_up"):
                assert second["artifacts"][name] == first["artifacts"][name], name
            artifact = second["artifacts"]["draft_answers"]
            assert artifact["version"] == 2
            assert "generation_failed" not in artifact["states"]
            expected_bytes = (
                f"Question: {QUESTION}\nAnswer: {operator_text}\n"
            ).encode("utf-8")
            assert artifact["sha256"]["txt"] == hashlib.sha256(
                expected_bytes).hexdigest()
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/{artifact['artifact_id']}/txt")
            assert download.status_code == 200
            assert download.content == expected_bytes
            assert client.get(versions_url + "/latest").json() == second
            assert client.get(versions_url + "/1").json() == partial_body
            assert client.get(versions_url + "/1/follow-up").content == follow_up_bytes
            assert client.get(versions_url + "/2/follow-up").content == follow_up_bytes

        with reopened.engine.begin() as connection:
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == f"regenerate-answer-job",
            ).values(title="Synthetic Changed After Regeneration"))
        with _client(reopened, output) as client:
            for version_url in (versions_url + "/1/follow-up",
                                versions_url + "/2/follow-up"):
                changed = client.get(version_url)
                assert changed.status_code == 409, changed.text
                assert changed.json()["detail"]["code"] == (
                    "APPLICATION_KIT_FOLLOW_UP_CHANGED")
            assert client.get(versions_url + "/latest").json() == second
        with reopened.engine.connect() as connection:
            assert connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == app_id,
            ).order_by(m.application_kit_manifests.c.manifest_version)).scalars().all() == [1, 2]
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == app_id)).one()
            assert tuple(application) == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id)).first() is None
            assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_multiple_invalid_artifacts_partial_repair_preserves_valid_and_history(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="partial-repair", applied=True)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        follow_up = first["artifacts"]["follow_up"]
        follow_up_bytes = client.get(versions_url + "/1/follow-up").content
        assert hashlib.sha256(follow_up_bytes).hexdigest() == follow_up["sha256"]["txt"]
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with reopened.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == f"{app_id}-cover-letter",
            ).values(sha256={"txt": "not-a-digest"}))
        failed = _mark_draft_answers_failed(first)
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        with _client(reopened, output) as client:
            partial = client.get(versions_url + "/latest")
            assert partial.status_code == 200, partial.text
            partial_body = partial.json()
            assert partial_body["manifest_id"] == failed_id
            assert partial_body["invalid_artifacts"] == [
                "cover_letter", "draft_answers"]
            assert partial_body["artifacts"]["tailored_resume"] == (
                first["artifacts"]["tailored_resume"])
            assert partial_body["artifacts"]["cover_letter"] == (
                first["artifacts"]["cover_letter"])
            assert partial_body["artifacts"]["follow_up"] == (
                first["artifacts"]["follow_up"])
            assert partial_body["artifacts"]["draft_answers"] == (
                failed["artifacts"]["draft_answers"])

            operator_text = "Partial repair answer retained"
            repaired = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": operator_text,
                             "reviewed": True}],
            })
            assert repaired.status_code == 200, repaired.text
            second = repaired.json()
            assert second["manifest_version"] == 2
            assert "invalid_artifacts" not in second
            assert second["manifest_id"] != failed_id
            assert second["profile"] == first["profile"]
            assert second["job"] == first["job"]
            assert second["artifacts"]["tailored_resume"] == (
                first["artifacts"]["tailored_resume"])
            assert second["artifacts"]["follow_up"] == (
                first["artifacts"]["follow_up"])
            cover = second["artifacts"]["cover_letter"]
            assert cover["state"] == "missing"
            assert cover["review_required"] is True
            assert cover["states"] == ["generation_failed"]
            assert cover["generation_error"] == "DOCUMENT_DIGEST_INVALID"
            assert not any(key in cover for key in (
                "artifact_id", "version", "sha256"))
            draft = second["artifacts"]["draft_answers"]
            assert draft["version"] == 2
            assert "generation_failed" not in draft["states"]
            expected_bytes = (
                f"Question: {QUESTION}\nAnswer: {operator_text}\n"
            ).encode("utf-8")
            assert draft["sha256"]["txt"] == hashlib.sha256(
                expected_bytes).hexdigest()
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/{draft['artifact_id']}/txt")
            assert download.status_code == 200
            assert download.content == expected_bytes
            assert client.get(versions_url + "/latest").json() == second
            assert client.get(versions_url + "/1").json() == partial_body
            assert client.get(versions_url + "/1/follow-up").content == follow_up_bytes
            assert client.get(versions_url + "/2/follow-up").content == follow_up_bytes

        with reopened.engine.begin() as connection:
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == "partial-repair-job",
            ).values(title="Synthetic Changed After Partial Repair"))
        with _client(reopened, output) as client:
            for version_url in (versions_url + "/1/follow-up",
                                versions_url + "/2/follow-up"):
                changed = client.get(version_url)
                assert changed.status_code == 409, changed.text
                assert changed.json()["detail"]["code"] == (
                    "APPLICATION_KIT_FOLLOW_UP_CHANGED")
            assert client.get(versions_url + "/latest").json() == second
        with reopened.engine.connect() as connection:
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2]
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == app_id)).one()
            assert tuple(application) == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id)).first() is None
            assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_partial_repair_with_unresolved_follow_up_serves_no_follow_up(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="partial-follow-up", applied=False)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["follow_up"]["state"] == "missing"
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        failed = _mark_follow_up_unbound(
            _mark_draft_answers_failed(first))
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        with _client(reopened, output) as client:
            partial = client.get(versions_url + "/latest")
            assert partial.status_code == 200, partial.text
            partial_body = partial.json()
            assert partial_body["manifest_id"] == failed_id
            assert partial_body["invalid_artifacts"] == [
                "draft_answers", "follow_up"]
            assert partial_body["artifacts"]["tailored_resume"] == (
                first["artifacts"]["tailored_resume"])
            assert partial_body["artifacts"]["cover_letter"] == (
                first["artifacts"]["cover_letter"])
            assert partial_body["artifacts"]["follow_up"] == (
                failed["artifacts"]["follow_up"])
            old_follow_up = client.get(versions_url + "/1/follow-up")
            assert old_follow_up.status_code == 409
            assert old_follow_up.json()["detail"]["code"] == (
                "APPLICATION_KIT_MANIFEST_CHANGED")

            operator_text = "Answer with unresolved follow-up"
            repaired = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": operator_text,
                             "reviewed": True}],
            })
            assert repaired.status_code == 200, repaired.text
            second = repaired.json()
            assert second["manifest_version"] == 2
            assert "invalid_artifacts" not in second
            assert second["artifacts"]["tailored_resume"] == (
                first["artifacts"]["tailored_resume"])
            assert second["artifacts"]["cover_letter"] == (
                first["artifacts"]["cover_letter"])
            follow_up = second["artifacts"]["follow_up"]
            assert follow_up["state"] == "missing"
            assert follow_up["review_required"] is False
            assert not any(key in follow_up for key in (
                "artifact_id", "version", "sha256"))
            draft = second["artifacts"]["draft_answers"]
            assert draft["version"] == 2
            expected_bytes = (
                f"Question: {QUESTION}\nAnswer: {operator_text}\n"
            ).encode("utf-8")
            assert draft["sha256"]["txt"] == hashlib.sha256(
                expected_bytes).hexdigest()
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/{draft['artifact_id']}/txt")
            assert download.status_code == 200
            assert download.content == expected_bytes
            new_follow_up = client.get(versions_url + "/2/follow-up")
            assert new_follow_up.status_code == 404
            assert new_follow_up.json()["detail"]["code"] == (
                "APPLICATION_KIT_FOLLOW_UP_NOT_FOUND")
            assert client.get(versions_url + "/latest").json() == second
            assert client.get(versions_url + "/1").json() == partial_body
        with reopened.engine.connect() as connection:
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2]
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == app_id)).one()
            assert tuple(application) == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id)).first() is None
            assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_multiple_invalid_artifacts_without_repair_progress_refuses_and_keeps_text(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="partial-none", applied=False)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["draft_answers"]["state"] == "missing"
        assert first["artifacts"]["follow_up"]["state"] == "missing"
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with reopened.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == f"{app_id}-cover-letter",
            ).values(sha256={"txt": "not-a-digest"}))
        failed = _mark_follow_up_unbound(first)
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        with _client(reopened, output) as client:
            partial = client.get(versions_url + "/latest")
            assert partial.status_code == 200, partial.text
            partial_body = partial.json()
            assert partial_body["manifest_id"] == failed_id
            assert partial_body["invalid_artifacts"] == [
                "cover_letter", "follow_up"]
            assert partial_body["artifacts"]["tailored_resume"] == (
                first["artifacts"]["tailored_resume"])
            assert partial_body["artifacts"]["follow_up"] == (
                failed["artifacts"]["follow_up"])
            old_follow_up = client.get(versions_url + "/1/follow-up")
            assert old_follow_up.status_code == 409
            assert old_follow_up.json()["detail"]["code"] == (
                "APPLICATION_KIT_MANIFEST_CHANGED")

            operator_text = "Operator text kept when no artifact repaired"
            refused = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": operator_text,
                             "reviewed": True}],
            })
            assert refused.status_code == 409, refused.text
            assert refused.json()["detail"]["code"] == (
                "APPLICATION_KIT_MANIFEST_CHANGED")
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1]
            assert client.get(versions_url + "/latest").json() == partial_body
            assert client.get(versions_url + "/1").json() == partial_body
            with reopened.engine.connect() as connection:
                export = connection.execute(select(m.documents).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                ).order_by(m.documents.c.version.desc()).limit(1)).mappings().one()
            expected_bytes = (
                f"Question: {QUESTION}\nAnswer: {operator_text}\n"
            ).encode("utf-8")
            assert export["sha256"]["txt"] == hashlib.sha256(
                expected_bytes).hexdigest()
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/{export['id']}/txt")
            assert download.status_code == 200
            assert download.content == expected_bytes
    finally:
        reopened.engine.dispose()


def test_reopened_partial_repair_conflict_refuses_stale_repair_after_winner_appended(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="partial-conflict", applied=True)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        follow_up_bytes = client.get(versions_url + "/1/follow-up").content
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with reopened.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == f"{app_id}-cover-letter",
            ).values(sha256={"txt": "not-a-digest"}))
        failed = _mark_draft_answers_failed(first)
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        with _client(reopened, output) as client:
            partial = client.get(versions_url + "/latest").json()
            assert partial["manifest_id"] == failed_id
            assert partial["invalid_artifacts"] == [
                "cover_letter", "draft_answers"]

            winner = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": "Winner repair text",
                             "reviewed": True}],
            })
            assert winner.status_code == 200, winner.text
            winning = winner.json()
            assert winning["manifest_version"] == 2
            assert "invalid_artifacts" not in winning
            assert winning["artifacts"]["cover_letter"]["state"] == "missing"
            assert winning["artifacts"]["follow_up"] == (
                first["artifacts"]["follow_up"])

            loser_text = "Loser stale repair text"
            loser = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": loser_text,
                             "reviewed": True}],
            })
            assert loser.status_code == 409, loser.text
            assert loser.json()["detail"]["code"] == (
                "APPLICATION_KIT_MANIFEST_CHANGED")
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2]
            assert client.get(versions_url + "/latest").json() == winning
            assert client.get(versions_url + "/1").json() == partial
            assert client.get(versions_url + "/1/follow-up").content == follow_up_bytes
            assert client.get(versions_url + "/2/follow-up").content == follow_up_bytes
            with reopened.engine.connect() as connection:
                export_versions = connection.execute(select(
                    m.documents.c.version,
                ).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                ).order_by(m.documents.c.version)).scalars().all()
                assert export_versions == [1, 2]
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(m.applications.c.id == app_id)).one()
                assert tuple(application) == ("PREPARED", None)
                assert connection.execute(select(m.operations.c.id)).first() is None
                assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_repeated_partial_regeneration_preserves_answers_and_follow_up(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="repeat-partial", applied=False)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["follow_up"]["state"] == "missing"
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        failed = _mark_follow_up_unbound(
            _mark_draft_answers_failed(first))
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        with _client(reopened, output) as client:
            partial = client.get(versions_url + "/latest").json()
            assert partial["manifest_id"] == failed_id
            assert partial["invalid_artifacts"] == [
                "draft_answers", "follow_up"]
            old_follow_up = client.get(versions_url + "/1/follow-up")
            assert old_follow_up.status_code == 409
            assert old_follow_up.json()["detail"]["code"] == (
                "APPLICATION_KIT_MANIFEST_CHANGED")

            typed_text = "Typed partial answer preserved"
            writer_one = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert writer_one.status_code == 200, writer_one.text
            second = writer_one.json()
            assert second["manifest_version"] == 2
            assert "invalid_artifacts" not in second
            assert second["profile"] == first["profile"]
            assert second["job"] == first["job"]
            for name in ("tailored_resume", "cover_letter"):
                assert second["artifacts"][name] == first["artifacts"][name], name
            draft = second["artifacts"]["draft_answers"]
            typed_bytes = (
                f"Question: {QUESTION}\nAnswer: {typed_text}\n"
            ).encode("utf-8")
            assert draft["version"] == 2
            assert draft["sha256"]["txt"] == hashlib.sha256(
                typed_bytes).hexdigest()
            follow_up = second["artifacts"]["follow_up"]
            assert follow_up["state"] == "missing"
            assert not any(key in follow_up for key in (
                "artifact_id", "version", "sha256"))
            new_follow_up = client.get(versions_url + "/2/follow-up")
            assert new_follow_up.status_code == 404
            assert new_follow_up.json()["detail"]["code"] == (
                "APPLICATION_KIT_FOLLOW_UP_NOT_FOUND")
            assert client.get(versions_url + "/1").json() == partial
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2]
    finally:
        reopened.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            assert client.get(versions_url + "/latest").json() == second
            repeated_plain = client.post(manifest_url)
            assert repeated_plain.status_code == 200, repeated_plain.text
            assert repeated_plain.json() == second
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2]

            set_application_pipeline_status(
                reopened, PROFILE_ID, app_id, "APPLIED", "repeat-partial-status")
            writer_two = client.post(manifest_url)
            assert writer_two.status_code == 200, writer_two.text
            third = writer_two.json()
            assert third["manifest_version"] == 3
            assert "invalid_artifacts" not in third
            assert third["profile"] == first["profile"]
            assert third["job"] == first["job"]
            for name in ("tailored_resume", "cover_letter", "draft_answers"):
                assert third["artifacts"][name] == second["artifacts"][name], name
            new_follow_up = third["artifacts"]["follow_up"]
            assert new_follow_up["state"] == "review_required"
            downloaded = client.get(versions_url + "/3/follow-up")
            assert downloaded.status_code == 200, downloaded.text
            assert hashlib.sha256(downloaded.content).hexdigest() == (
                new_follow_up["sha256"]["txt"])
            assert client.get(versions_url + "/2/follow-up").status_code == 404
            assert client.get(versions_url + "/1/follow-up").status_code == 409
            assert client.get(versions_url + "/1").json() == partial
            assert client.get(versions_url + "/2").json() == second
            assert client.get(versions_url + "/latest").json() == third
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2, 3]

            stale_retry = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 2,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert stale_retry.status_code == 200, stale_retry.text
            assert stale_retry.json() == third
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2, 3]

            current_retry = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 3,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert current_retry.status_code == 200, current_retry.text
            assert current_retry.json() == third
            with reopened.engine.connect() as connection:
                export_versions = connection.execute(select(
                    m.documents.c.version,
                ).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                ).order_by(m.documents.c.version)).scalars().all()
                assert list(export_versions) == [1, 2]
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(m.applications.c.id == app_id)).one()
                assert tuple(application) == ("PREPARED", None)
                assert connection.execute(select(m.operations.c.id)).first() is None
                assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_competing_writers_different_artifacts_reuse_identical_winner(tmp_path):
    from services.applications import kit_manifest as kit_service

    store, database, output, app_id = _create_application(
        tmp_path, name="competing-writers", applied=False)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        failed = _mark_follow_up_unbound(
            _mark_draft_answers_failed(first))
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        with _client(reopened, output) as client:
            partial = client.get(versions_url + "/latest").json()
            assert partial["manifest_id"] == failed_id
            assert partial["invalid_artifacts"] == [
                "draft_answers", "follow_up"]
            original_prepare = (
                kit_service.prepare_application_kit_manifest_for_application)
            race = {"entered": False, "winner": None}

            def interleaved_prepare(*args, **kwargs):
                if race["entered"]:
                    return original_prepare(*args, **kwargs)
                race["entered"] = True
                set_application_pipeline_status(
                    reopened, PROFILE_ID, app_id, "APPLIED",
                    "competing-writers-status")
                winner_response = client.post(manifest_url)
                assert winner_response.status_code == 200, winner_response.text
                race["winner"] = winner_response.json()
                return original_prepare(*args, **kwargs)

            typed_text = "Competing typed answer"
            typed_bytes = (
                f"Question: {QUESTION}\nAnswer: {typed_text}\n"
            ).encode("utf-8")
            with patch(
                "services.applications.kit_manifest."
                "prepare_application_kit_manifest_for_application",
                new=interleaved_prepare,
            ):
                writer_one = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": 1,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
            assert writer_one.status_code == 200, writer_one.text
            winning = writer_one.json()
            assert race["winner"] is not None
            assert winning == race["winner"]
            assert winning["manifest_version"] == 2
            assert "invalid_artifacts" not in winning
            assert winning["profile"] == first["profile"]
            assert winning["job"] == first["job"]
            for name in ("tailored_resume", "cover_letter"):
                assert winning["artifacts"][name] == first["artifacts"][name], name
            draft = winning["artifacts"]["draft_answers"]
            assert draft["version"] == 2
            assert draft["sha256"]["txt"] == hashlib.sha256(
                typed_bytes).hexdigest()
            follow_up = winning["artifacts"]["follow_up"]
            assert follow_up["state"] == "review_required"
            downloaded = client.get(versions_url + "/2/follow-up")
            assert downloaded.status_code == 200, downloaded.text
            assert hashlib.sha256(downloaded.content).hexdigest() == (
                follow_up["sha256"]["txt"])
            assert client.get(versions_url + "/1/follow-up").status_code == 409
            assert client.get(versions_url + "/1").json() == partial
            assert client.get(versions_url + "/latest").json() == winning
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2]
            repeated = client.post(manifest_url)
            assert repeated.status_code == 200, repeated.text
            assert repeated.json() == winning
            with reopened.engine.connect() as connection:
                export_versions = connection.execute(select(
                    m.documents.c.version,
                ).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                ).order_by(m.documents.c.version)).scalars().all()
                assert list(export_versions) == [1, 2]
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(m.applications.c.id == app_id)).one()
                assert tuple(application) == ("PREPARED", None)
                assert connection.execute(select(m.operations.c.id)).first() is None
                assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_identical_retry_after_partial_repair_and_unrelated_valid_prep(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="retry-unrelated", applied=False)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["follow_up"]["state"] == "missing"
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        failed = _mark_follow_up_unbound(_mark_draft_answers_failed(first))
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        typed_text = "Typed partial answer across unrelated preparation"
        typed_bytes = (
            f"Question: {QUESTION}\nAnswer: {typed_text}\n"
        ).encode("utf-8")
        with _client(reopened, output) as client:
            partial = client.get(versions_url + "/latest").json()
            assert partial["manifest_id"] == failed_id
            assert partial["invalid_artifacts"] == [
                "draft_answers", "follow_up"]
            writer_one = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert writer_one.status_code == 200, writer_one.text
            second = writer_one.json()
            assert second["manifest_version"] == 2
            assert second["artifacts"]["draft_answers"]["version"] == 2
            assert second["artifacts"]["follow_up"]["state"] == "missing"
            assert client.get(versions_url + "/1/follow-up").status_code == 409
            assert client.get(versions_url + "/2/follow-up").status_code == 404
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2]

            with reopened.engine.begin() as connection:
                connection.execute(update(m.jobs).where(
                    m.jobs.c.id == "retry-unrelated-job",
                ).values(title="Unrelated Valid Preparation Changed Title"))
            unrelated = client.post(manifest_url)
            assert unrelated.status_code == 200, unrelated.text
            third = unrelated.json()
            assert third["manifest_version"] == 3
            assert third["job"]["fingerprint"] != first["job"]["fingerprint"]
            binding_fields = (
                "artifact_id", "version", "profile_id", "profile_version",
                "job_id", "job_fingerprint", "sha256", "source_facts")
            for name in ("tailored_resume", "cover_letter"):
                prior_artifact = second["artifacts"][name]
                next_artifact = third["artifacts"][name]
                for field in binding_fields:
                    assert next_artifact[field] == prior_artifact[field], (
                        name, field)
                assert "stale" in next_artifact["states"]
                assert next_artifact["state"] == "review_required"
            draft = third["artifacts"]["draft_answers"]
            assert draft["artifact_id"] == (
                second["artifacts"]["draft_answers"]["artifact_id"])
            assert draft["sha256"]["txt"] == hashlib.sha256(
                typed_bytes).hexdigest()
            assert "stale" in draft["states"]
            assert draft["state"] == "review_required"
            assert third["artifacts"]["follow_up"]["state"] == "missing"
            assert client.get(versions_url + "/1/follow-up").status_code == 409
            assert client.get(versions_url + "/2/follow-up").status_code == 404
            assert client.get(versions_url + "/3/follow-up").status_code == 404
            assert [row["manifest_version"] for row in _kit_rows_for(
                reopened, app_id)] == [1, 2, 3]
    finally:
        reopened.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            assert client.get(versions_url + "/latest").json() == third
            for stale_base in (1, 2):
                retry = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": stale_base,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
                assert retry.status_code == 200, retry.text
                assert retry.json() == third
                assert client.get(versions_url + "/latest").json() == third
                assert [row["manifest_version"] for row in _kit_rows_for(
                    reopened, app_id)] == [1, 2, 3]
            different = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": "Different text",
                             "reviewed": True}],
            })
            assert different.status_code == 409, different.text
            assert different.json()["detail"]["code"] == (
                "APPLICATION_KIT_MANIFEST_CHANGED")
            assert client.get(versions_url + "/1").json() == partial
            assert client.get(versions_url + "/2").json() == second
            assert client.get(versions_url + "/latest").json() == third
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/"
                f"{third['artifacts']['draft_answers']['artifact_id']}/txt")
            assert download.status_code == 200
            assert download.content == typed_bytes
            with reopened.engine.connect() as connection:
                export_versions = connection.execute(select(
                    m.documents.c.version,
                ).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                ).order_by(m.documents.c.version)).scalars().all()
                assert list(export_versions) == [1, 2]
                audits = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == app_id,
                    m.audit.c.action == "APPLICATION_KIT_PREPARED",
                )).all()
                assert len(audits) == 3
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(m.applications.c.id == app_id)).one()
                assert tuple(application) == ("PREPARED", None)
                assert connection.execute(select(m.operations.c.id)).first() is None
                assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_identical_retry_across_required_artifact_archive_and_restore(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="archive-retry", applied=False)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        failed = _mark_follow_up_unbound(_mark_draft_answers_failed(first))
        _replace_persisted_manifest(reopened, app_id, 1, failed)
        typed_text = "Pending identical edit across withdrawal"
        typed_bytes = (
            f"Question: {QUESTION}\nAnswer: {typed_text}\n"
        ).encode("utf-8")
        with _client(reopened, output) as client:
            writer_one = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert writer_one.status_code == 200, writer_one.text
            second = writer_one.json()
            assert second["manifest_version"] == 2
            assert second["artifacts"]["follow_up"]["state"] == "missing"
            with reopened.engine.begin() as connection:
                connection.execute(update(m.jobs).where(
                    m.jobs.c.id == "archive-retry-job",
                ).values(title="Unrelated Valid Preparation Before Withdrawal"))
            unrelated = client.post(manifest_url)
            assert unrelated.status_code == 200, unrelated.text
            third = unrelated.json()
            assert third["manifest_version"] == 3
            assert "stale" in third["artifacts"]["draft_answers"]["states"]
            rows_before = deepcopy(_kit_rows_for(reopened, app_id))
            assert [row["manifest_version"] for row in rows_before] == [1, 2, 3]

            cover_id = f"{app_id}-cover-letter"
            archived = client.post(
                f"/profiles/{PROFILE_ID}/document-library/{cover_id}/archive",
                headers={"Idempotency-Key": "archive-required-kit-artifact"},
            )
            assert archived.status_code == 200, archived.text
            archive_body = archived.json()
            assert archive_body["archived"] is True
            assert archive_body["changed"] is True

            rows_after_archive = deepcopy(_kit_rows_for(reopened, app_id))
            assert rows_after_archive == rows_before
            latest = client.get(versions_url + "/latest")
            assert latest.status_code == 200, latest.text
            partial = latest.json()
            assert partial["manifest_id"] == third["manifest_id"]
            assert partial["invalid_artifacts"] == ["cover_letter"]
            assert partial["profile"] == third["profile"]
            assert partial["job"] == third["job"]
            assert partial["artifacts"]["cover_letter"] == (
                third["artifacts"]["cover_letter"])
            for name in ("tailored_resume", "draft_answers", "follow_up"):
                assert partial["artifacts"][name] == third["artifacts"][name]

            for stale_base in (1, 2):
                refused = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": stale_base,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
                assert refused.status_code == 409, refused.text
                assert refused.json()["detail"]["code"] == (
                    "APPLICATION_KIT_MANIFEST_CHANGED")
            assert deepcopy(_kit_rows_for(reopened, app_id)) == rows_before
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/"
                f"{third['artifacts']['draft_answers']['artifact_id']}/txt")
            assert download.status_code == 200
            assert download.content == typed_bytes
            assert client.get(versions_url + "/1/follow-up").status_code == 409
            assert client.get(versions_url + "/2/follow-up").status_code == 404
            assert client.get(versions_url + "/3/follow-up").status_code == 404
            assert client.get(versions_url + "/1").json()["invalid_artifacts"] == [
                "cover_letter", "draft_answers", "follow_up"]
            assert client.get(versions_url + "/2").json()["invalid_artifacts"] == [
                "cover_letter"]

            restored = client.post(
                f"/profiles/{PROFILE_ID}/document-library/{cover_id}/restore",
                headers={"Idempotency-Key": "restore-required-kit-artifact"},
            )
            assert restored.status_code == 200, restored.text
            assert restored.json()["archived"] is False
            assert restored.json()["changed"] is True
            assert client.get(versions_url + "/latest").json() == third
            assert client.get(versions_url + "/1").json()["invalid_artifacts"] == [
                "draft_answers", "follow_up"]
            assert client.get(versions_url + "/2").json() == second

            for stale_base in (1, 2, 2):
                retry = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": stale_base,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
                assert retry.status_code == 200, retry.text
                assert retry.json() == third
            assert deepcopy(_kit_rows_for(reopened, app_id)) == rows_before
            with reopened.engine.connect() as connection:
                export_versions = connection.execute(select(
                    m.documents.c.version,
                ).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                ).order_by(m.documents.c.version)).scalars().all()
                assert list(export_versions) == [1, 2]
                audits = connection.execute(select(
                    m.audit.c.action,
                ).where(
                    m.audit.c.entity_id == app_id,
                    m.audit.c.action.in_((
                        "APPLICATION_KIT_PREPARED",
                        "APPLICATION_ANSWERS_EXPORTED",
                        "DOCUMENT_ARCHIVED",
                        "DOCUMENT_ARCHIVE_RESTORED",
                    )),
                )).scalars().all()
                assert audits.count("APPLICATION_KIT_PREPARED") == 3
                assert audits.count("APPLICATION_ANSWERS_EXPORTED") == 1
                assert audits.count("DOCUMENT_ARCHIVED") == 1
                assert audits.count("DOCUMENT_ARCHIVE_RESTORED") == 1
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(m.applications.c.id == app_id)).one()
                assert tuple(application) == ("PREPARED", None)
                assert connection.execute(select(m.operations.c.id)).first() is None
                assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_pending_edits_across_archive_withdrawal_before_regeneration_and_restoration(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="archive-before", applied=False)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        failed = _mark_follow_up_unbound(_mark_draft_answers_failed(first))
        _replace_persisted_manifest(reopened, app_id, 1, failed)
        typed_text = "Pending answer across withdrawal then restoration"
        typed_bytes = (
            f"Question: {QUESTION}\nAnswer: {typed_text}\n"
        ).encode("utf-8")
        with _client(reopened, output) as client:
            writer_one = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert writer_one.status_code == 200, writer_one.text
            second = writer_one.json()
            assert second["manifest_version"] == 2
            cover_id = f"{app_id}-cover-letter"
            cover_before = deepcopy(second["artifacts"]["cover_letter"])
            archived = client.post(
                f"/profiles/{PROFILE_ID}/document-library/{cover_id}/archive",
                headers={"Idempotency-Key": "archive-before-regeneration"},
            )
            assert archived.status_code == 200, archived.text
            assert archived.json()["archived"] is True
            partial_second = client.get(versions_url + "/2").json()
            assert partial_second["invalid_artifacts"] == ["cover_letter"]
            assert partial_second["manifest_id"] == second["manifest_id"]
            rows_after_archive = deepcopy(_kit_rows_for(reopened, app_id))

            with reopened.engine.begin() as connection:
                connection.execute(update(m.jobs).where(
                    m.jobs.c.id == "archive-before-job",
                ).values(title="Unrelated Regeneration While Withdrawn"))
            unrelated = client.post(manifest_url)
            assert unrelated.status_code == 200, unrelated.text
            third = unrelated.json()
            assert third["manifest_version"] == 3
            assert "invalid_artifacts" not in third
            withdrawn_cover = third["artifacts"]["cover_letter"]
            assert withdrawn_cover["state"] == "missing"
            assert withdrawn_cover["review_required"] is True
            assert withdrawn_cover["states"] == ["generation_failed"]
            assert withdrawn_cover["generation_error"] == "DOCUMENT_ARCHIVED"
            assert not any(key in withdrawn_cover for key in (
                "artifact_id", "version", "sha256"))
            draft = third["artifacts"]["draft_answers"]
            assert draft["artifact_id"] == (
                second["artifacts"]["draft_answers"]["artifact_id"])
            assert draft["sha256"]["txt"] == hashlib.sha256(
                typed_bytes).hexdigest()
            assert "stale" in draft["states"]
            assert third["artifacts"]["follow_up"]["state"] == "missing"
            assert deepcopy(_kit_rows_for(reopened, app_id))[:2] == rows_after_archive
            assert client.get(versions_url + "/2").json() == partial_second
            assert client.get(versions_url + "/1/follow-up").status_code == 409
            assert client.get(versions_url + "/2/follow-up").status_code == 404
            assert client.get(versions_url + "/3/follow-up").status_code == 404
    finally:
        reopened.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            assert client.get(versions_url + "/latest").json() == third
            rows_before_restore = deepcopy(_kit_rows_for(reopened, app_id))
            assert [row["manifest_version"] for row in rows_before_restore] == [
                1, 2, 3]
            for stale_base in (1, 2):
                retry = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": stale_base,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
                assert retry.status_code == 200, retry.text
                assert retry.json() == third
            assert deepcopy(_kit_rows_for(reopened, app_id)) == rows_before_restore
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/"
                f"{third['artifacts']['draft_answers']['artifact_id']}/txt")
            assert download.status_code == 200
            assert download.content == typed_bytes

            restored = client.post(
                f"/profiles/{PROFILE_ID}/document-library/{cover_id}/restore",
                headers={"Idempotency-Key": "restore-after-regeneration"},
            )
            assert restored.status_code == 200, restored.text
            assert restored.json()["archived"] is False
            assert restored.json()["changed"] is True
            assert client.get(versions_url + "/2").json() == second
            assert client.get(versions_url + "/latest").json() == third
            assert deepcopy(_kit_rows_for(reopened, app_id)) == rows_before_restore

            for stale_base in (1, 2):
                refused = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": stale_base,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
                assert refused.status_code == 409, refused.text
                assert refused.json()["detail"]["code"] == (
                    "APPLICATION_KIT_MANIFEST_CHANGED")
            assert deepcopy(_kit_rows_for(reopened, app_id)) == rows_before_restore

            recovered = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 3,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert recovered.status_code == 200, recovered.text
            fourth = recovered.json()
            assert fourth["manifest_version"] == 4
            assert "invalid_artifacts" not in fourth
            assert fourth["profile"] == second["profile"]
            assert fourth["job"] == third["job"]
            restored_cover = fourth["artifacts"]["cover_letter"]
            assert restored_cover["artifact_id"] == cover_before["artifact_id"]
            assert restored_cover["version"] == cover_before["version"]
            assert restored_cover["sha256"] == cover_before["sha256"]
            assert restored_cover["state"] == "review_required"
            assert "stale" in restored_cover["states"]
            draft_fourth = fourth["artifacts"]["draft_answers"]
            assert draft_fourth["version"] == 3
            assert draft_fourth["sha256"]["txt"] == hashlib.sha256(
                typed_bytes).hexdigest()
            assert fourth["artifacts"]["follow_up"]["state"] == "missing"
            for stale_base in (3, 4, 4):
                retry = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": stale_base,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
                assert retry.status_code == 200, retry.text
                assert retry.json() == fourth
            with reopened.engine.connect() as connection:
                rows = _kit_rows_for(reopened, app_id)
                assert [row["manifest_version"] for row in rows] == [1, 2, 3, 4]
                assert deepcopy(rows)[:3] == rows_before_restore
                export_versions = connection.execute(select(
                    m.documents.c.version,
                ).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                ).order_by(m.documents.c.version)).scalars().all()
                assert list(export_versions) == [1, 2, 3]
                audits = connection.execute(select(
                    m.audit.c.action,
                ).where(
                    m.audit.c.entity_id == app_id,
                    m.audit.c.action.in_((
                        "APPLICATION_KIT_PREPARED",
                        "APPLICATION_ANSWERS_EXPORTED",
                        "DOCUMENT_ARCHIVED",
                        "DOCUMENT_ARCHIVE_RESTORED",
                    )),
                )).scalars().all()
                assert audits.count("APPLICATION_KIT_PREPARED") == 4
                assert audits.count("APPLICATION_ANSWERS_EXPORTED") == 2
                assert audits.count("DOCUMENT_ARCHIVED") == 1
                assert audits.count("DOCUMENT_ARCHIVE_RESTORED") == 1
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(m.applications.c.id == app_id)).one()
                assert tuple(application) == ("PREPARED", None)
                assert connection.execute(select(m.operations.c.id)).first() is None
                assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()


def test_reopened_different_valid_document_selected_during_archive_withdrawal_rebinds_once(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="archive-select", applied=False)
    fingerprint, _ = _insert_mocked_documents(store, app_id)
    _insert_answer_export(store, app_id, fingerprint)
    version = store.profile(PROFILE_ID)["version"]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        failed = _mark_follow_up_unbound(_mark_draft_answers_failed(first))
        failed_id = _replace_persisted_manifest(reopened, app_id, 1, failed)
        typed_text = "Pending answer rebound to replacement document"
        typed_bytes = (
            f"Question: {QUESTION}\nAnswer: {typed_text}\n"
        ).encode("utf-8")
        with _client(reopened, output) as client:
            writer_one = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 1,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert writer_one.status_code == 200, writer_one.text
            second = writer_one.json()
            assert second["manifest_version"] == 2
            with reopened.engine.begin() as connection:
                connection.execute(update(m.jobs).where(
                    m.jobs.c.id == "archive-select-job",
                ).values(title="Unrelated Change Before Replacement Selection"))
            unrelated = client.post(manifest_url)
            assert unrelated.status_code == 200, unrelated.text
            third = unrelated.json()
            assert third["manifest_version"] == 3

            cover_a_id = f"{app_id}-cover-letter"
            archived = client.post(
                f"/profiles/{PROFILE_ID}/document-library/{cover_a_id}/archive",
                headers={"Idempotency-Key": "archive-selected-cover-a"},
            )
            assert archived.status_code == 200, archived.text
            assert archived.json()["archived"] is True
            partial = client.get(versions_url + "/latest").json()
            assert partial["manifest_id"] == third["manifest_id"]
            assert partial["invalid_artifacts"] == ["cover_letter"]

            rows_before = deepcopy(_kit_rows_for(reopened, app_id))
            replacement_id = f"0{cover_a_id}"
            replacement_digest = hashlib.sha256(
                b"replacement valid cover letter").hexdigest()
            with reopened.engine.begin() as connection:
                connection.execute(m.documents.insert().values(
                    id=replacement_id,
                    application_id=app_id,
                    kind="cover-letter",
                    version=1,
                    profile_version=version,
                    files={},
                    fact_ids=["python"],
                    sha256={"txt": replacement_digest},
                    template="fixture",
                    created_at="2026-12-27T00:00:00Z",
                    generation_context={
                        "job_fingerprint": third["job"]["fingerprint"],
                    },
                ))
    finally:
        reopened.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            assert client.get(versions_url + "/latest").json() == partial
            preview = client.get(manifest_url)
            assert preview.status_code == 200, preview.text
            preview_cover = preview.json()["artifacts"]["cover_letter"]
            assert preview_cover["artifact_id"] == replacement_id
            assert preview_cover["state"] == "ready"
            assert preview_cover["states"] == []
            assert preview_cover["sha256"] == {"txt": replacement_digest}

            for stale_base in (1, 2):
                refused = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": stale_base,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
                assert refused.status_code == 409, refused.text
                assert refused.json()["detail"]["code"] == (
                    "APPLICATION_KIT_MANIFEST_CHANGED")
            assert deepcopy(_kit_rows_for(reopened, app_id)) == rows_before
            download = client.get(
                f"/profiles/{PROFILE_ID}/documents/"
                f"{third['artifacts']['draft_answers']['artifact_id']}/txt")
            assert download.status_code == 200
            assert download.content == typed_bytes
            assert client.get(versions_url + "/1/follow-up").status_code == 409
            assert client.get(versions_url + "/2/follow-up").status_code == 404
            assert client.get(versions_url + "/3/follow-up").status_code == 404

            rebound = client.post(manifest_url, json={
                "generate": True,
                "expected_profile_version": version,
                "expected_manifest_version": 3,
                "answers": [{"question": QUESTION, "text": typed_text,
                             "reviewed": True}],
            })
            assert rebound.status_code == 200, rebound.text
            fourth = rebound.json()
            assert fourth["manifest_version"] == 4
            assert "invalid_artifacts" not in fourth
            assert fourth["profile"] == second["profile"]
            assert fourth["job"] == third["job"]
            rebound_cover = fourth["artifacts"]["cover_letter"]
            assert rebound_cover["artifact_id"] == replacement_id
            assert rebound_cover["state"] == "ready"
            assert rebound_cover["states"] == []
            assert rebound_cover["sha256"] == {"txt": replacement_digest}
            rebound_draft = fourth["artifacts"]["draft_answers"]
            assert rebound_draft["version"] == 3
            assert rebound_draft["sha256"]["txt"] == hashlib.sha256(
                typed_bytes).hexdigest()
            assert fourth["artifacts"]["follow_up"]["state"] == "missing"
            for stale_base in (3, 4, 4):
                retry = client.post(manifest_url, json={
                    "generate": True,
                    "expected_profile_version": version,
                    "expected_manifest_version": stale_base,
                    "answers": [{"question": QUESTION, "text": typed_text,
                                 "reviewed": True}],
                })
                assert retry.status_code == 200, retry.text
                assert retry.json() == fourth
            rows_after = deepcopy(_kit_rows_for(reopened, app_id))
            assert [row["manifest_version"] for row in rows_after] == [
                1, 2, 3, 4]
            assert rows_after[:3] == rows_before
            v1_readback = client.get(versions_url + "/1").json()
            assert v1_readback["manifest_id"] == failed_id
            assert v1_readback["invalid_artifacts"] == [
                "cover_letter", "draft_answers", "follow_up"]
            assert client.get(versions_url + "/2").json()["manifest_id"] == (
                second["manifest_id"])
            assert client.get(versions_url + "/2").json()["invalid_artifacts"] == [
                "cover_letter"]
            assert client.get(versions_url + "/latest").json() == fourth
            assert client.get(versions_url + "/3/follow-up").status_code == 404
            assert client.get(versions_url + "/4/follow-up").status_code == 404
            with reopened.engine.connect() as connection:
                export_versions = connection.execute(select(
                    m.documents.c.version,
                ).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                ).order_by(m.documents.c.version)).scalars().all()
                assert list(export_versions) == [1, 2, 3]
                audits = connection.execute(select(
                    m.audit.c.action,
                ).where(
                    m.audit.c.entity_id == app_id,
                    m.audit.c.action.in_((
                        "APPLICATION_KIT_PREPARED",
                        "APPLICATION_ANSWERS_EXPORTED",
                        "DOCUMENT_ARCHIVED",
                    )),
                )).scalars().all()
                assert audits.count("APPLICATION_KIT_PREPARED") == 4
                assert audits.count("APPLICATION_ANSWERS_EXPORTED") == 2
                assert audits.count("DOCUMENT_ARCHIVED") == 1
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                ).where(m.applications.c.id == app_id)).one()
                assert tuple(application) == ("PREPARED", None)
                assert connection.execute(select(m.operations.c.id)).first() is None
                assert connection.execute(select(m.attempts.c.id)).first() is None
    finally:
        reopened.engine.dispose()
