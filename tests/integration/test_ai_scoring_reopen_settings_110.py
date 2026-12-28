"""The ordinary queued scoring caller reads persisted, profile-scoped choices."""

import json

import httpx
from sqlalchemy import select

from packages.persistence import models
from packages.persistence.store import Store
from services.ai.providers import OpenAICompatibleProvider
from services.ai.tasks import AITaskRouter
from tests.integration import test_durable_ai_evaluation as durable


def test_scoring_after_store_reopen_refuses_disabled_then_uses_saved_model():
    case = durable.DurableAIEvaluationTests(methodName="runTest")
    case.setUp()
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "category": "REVIEW", "rationale": "Synthetic advisory result.", "job_evidence": [],
        })}}]})

    provider = OpenAICompatibleProvider(client_factory=lambda **options: httpx.Client(
        transport=httpx.MockTransport(respond), **options))

    class Router:
        def __init__(self, configuration):
            self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider)

        def generate_structured(self, **kwargs):
            return self.router.generate_structured(**kwargs)

    def reopen():
        case.client.close()
        case.store.engine.dispose()
        case.store = Store(case.url)
        case.addCleanup(case.store.engine.dispose)
        case.client = case.new_client()

    try:
        case.router = Router
        other_settings = case.store.ai_task_settings("other")
        disabled = case.client.put("/profiles/fixture/ai-task-settings", json={"tasks": {
            "job_scoring": {"provider": "disabled", "model": None},
        }})
        assert disabled.status_code == 200, disabled.text
        reopen()
        assert case.store.ai_task_settings("fixture")["job_scoring"] == {
            "provider": "disabled", "model": None,
        }
        refused = case.client.post("/profiles/fixture/ai-cost-plan/evaluate/queued", json={
            "request_id": "scoring-reopened-disabled-110",
        })
        assert refused.status_code == 409, refused.text
        with case.store.engine.connect() as connection:
            operations = connection.execute(select(models.operations.c.id).where(
                models.operations.c.kind == "AI_EVALUATE_QUEUED")).all()
        assert operations == []
        assert requests == []

        saved = case.client.put("/profiles/fixture/ai-task-settings", json={"tasks": {
            "job_scoring": {"provider": "openai-compatible", "model": "synthetic-scoring-reopened"},
            "cover_letters": {"provider": "openai-compatible", "model": "synthetic-other-task"},
        }})
        assert saved.status_code == 200, saved.text
        reopen()
        assert case.store.ai_task_settings("other") == other_settings
        queued = case.client.post("/profiles/fixture/ai-cost-plan/evaluate/queued", json={
            "request_id": "scoring-reopened-enabled-110",
        })
        assert queued.status_code == 202, queued.text
        result = case.run_worker(queued.json()["operation_id"])
        assert result["status"] == "COMPLETED", result
        assert len(requests) == 1
        assert requests[0]["model"] == "synthetic-scoring-reopened"
        assert "synthetic-other-task" not in json.dumps(requests[0])
        reopen()
        history_url = "/profiles/fixture/ai-cost-plan/evaluations"
        history = case.client.get(history_url)
        assert history.status_code == 200, history.text
        run = history.json()["runs"][0]
        assert run["run_id"] == queued.json()["operation_id"]
        assert run["task_provider"] == "openai-compatible"
        assert run["task_model"] == "synthetic-scoring-reopened"
        evaluation = run["evaluations"][0]
        assert evaluation["input_status"] == "CURRENT"
        assert evaluation["category"] == "REVIEW"
        assert evaluation["rationale"] == "Synthetic advisory result."
        other = case.client.get(history_url.replace("/fixture/", "/other/"))
        assert other.status_code == 200, other.text
        assert other.json()["runs"] == []
    finally:
        case.doCleanups()
