"""Issue #110: manual captures consume the saved extraction choice after reopening."""

import json
from contextlib import contextmanager
from unittest.mock import Mock

import httpx
from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from services.ai.providers import OllamaProvider


def test_manual_capture_uses_reopened_profile_extraction_settings(tmp_path, monkeypatch):
    database_url = f"sqlite:///{(tmp_path / 'capture.db').as_posix()}"
    first_model = "synthetic-extract-first"
    second_model = "synthetic-extract-second"
    strengths = {first_model: "PREFERRED", second_model: "NICE_TO_HAVE"}
    calls = []

    def generate(_provider, *, task, model, **_options):
        calls.append((task, model))
        return json.dumps({"items": [
            {"skill": "Windows Server", "strength": "REQUIRED"},
            {"skill": "Docker", "strength": strengths[model]},
        ]})

    blocked_http = Mock(side_effect=AssertionError("Unexpected external HTTP request"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked_http)
    monkeypatch.setenv("MJOBS_OLLAMA_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("MJOBS_AI_FALLBACK_CHAINS", raising=False)
    monkeypatch.setattr(OllamaProvider, "generate", generate)

    @contextmanager
    def open_workspace():
        store = Store(database_url)
        try:
            app = create_app(store, "http://127.0.0.1:1", tmp_path, operation_mode="FIXTURE")
            with TestClient(app) as client:
                yield client
        finally:
            store.engine.dispose()

    def save_choice(client, model):
        choice = {"provider": "ollama" if model else "disabled", "model": model}
        response = client.put("/profiles/fixture/ai-task-settings", json={
            "tasks": {"requirement_extraction": choice},
        })
        assert response.status_code == 200, response.text
        return choice

    def capture(client, request_id, profile_id, *, preferred=(), nice_to_have=()):
        response = client.post("/jobs/manual", json={
            "request_id": request_id,
            "profile_id": profile_id,
            "title": "Systems Administrator",
            "company": "Synthetic Company",
            "description": "Required: Windows Server. Docker is used by the team.",
            "reference_url": f"https://jobs.example.test/{request_id}",
        })
        assert response.status_code == 201, response.text
        job = response.json()["job"]
        attributes = job["attributes"]
        assert attributes["required_skills"] == ["Windows Server"]
        assert attributes["preferred_skills"] == list(preferred)
        assert attributes["nice_to_have_skills"] == list(nice_to_have)
        return job["id"], attributes

    store = Store(database_url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        for profile_id in ("fixture", "other"):
            store.save_profile({
                "id": profile_id, "name": f"Synthetic {profile_id}",
                "email": f"{profile_id}@example.test", "facts": [], "answers": [],
            })
    finally:
        store.engine.dispose()

    with open_workspace() as client:
        save_choice(client, first_model)
    with open_workspace() as client:
        capture(client, "extract-first", "fixture", preferred=("Docker",))
        capture(client, "extract-other-profile", "other")
        second_choice = save_choice(client, second_model)
    with open_workspace() as client:
        settings = client.get("/profiles/fixture/ai-task-settings")
        assert settings.status_code == 200, settings.text
        assert settings.json()["tasks"]["requirement_extraction"] == second_choice
        job_id, attributes = capture(client, "extract-second", "fixture", nice_to_have=("Docker",))
        save_choice(client, None)
    with open_workspace() as client:
        previous_job = client.get(f"/jobs/{job_id}", params={"profile_id": "fixture"})
        assert previous_job.status_code == 200, previous_job.text
        assert previous_job.json()["attributes"] == attributes
        capture(client, "extract-disabled", "fixture")

    assert calls == [("requirement_extraction", first_model), ("requirement_extraction", second_model)]
    blocked_http.assert_not_called()
