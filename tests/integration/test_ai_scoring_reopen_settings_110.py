"""The ordinary queued scoring caller reads persisted, profile-scoped choices."""

import json

import httpx
from sqlalchemy import select

from packages.persistence import models
from packages.persistence.store import Store
from services.ai.providers import OpenAICompatibleProvider
from services.ai.tasks import AI_TASKS, AITaskRouter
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


def test_admitted_scoring_snapshot_survives_reassignment_beside_other_tasks_and_restart():
    case = durable.DurableAIEvaluationTests(methodName="runTest")
    case.setUp()
    requests = []
    configurations = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "category": "REVIEW",
            "rationale": "Synthetic admitted scoring result.",
            "job_evidence": [],
        })}}]})

    provider = OpenAICompatibleProvider(client_factory=lambda **options: httpx.Client(
        transport=httpx.MockTransport(respond), **options))

    class Router:
        def __init__(self, configuration):
            configurations.append(configuration.to_dict())
            self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider)

        def generate_structured(self, **kwargs):
            return self.router.generate_structured(**kwargs)

    def reopen():
        case.client.close()
        case.store.engine.dispose()
        case.store = Store(case.url)
        case.addCleanup(case.store.engine.dispose)
        case.client = case.new_client()

    def read_tasks():
        response = case.client.get("/profiles/fixture/ai-task-settings")
        assert response.status_code == 200, response.text
        return response.json()["tasks"]

    def save_tasks(tasks):
        response = case.client.put(
            "/profiles/fixture/ai-task-settings", json={"tasks": tasks},
        )
        assert response.status_code == 200, response.text
        return response.json()["tasks"]

    try:
        case.router = Router
        admitted = {
            task: {
                "provider": "openai-compatible",
                "model": f"synthetic-{task.replace('_', '-')}-admitted",
            }
            for task in AI_TASKS
        }
        reassigned = {
            **admitted,
            "job_scoring": {
                "provider": "openai-compatible",
                "model": "synthetic-scoring-reassigned",
            },
        }
        assert save_tasks(admitted) == admitted
        reopen()

        first_admission = case.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "scoring-snapshot-admitted-110"},
        )
        assert first_admission.status_code == 202, first_admission.text
        first_run_id = first_admission.json()["operation_id"]

        # Reassign scoring next to other tasks after admission and restart the API.
        assert save_tasks(reassigned) == reassigned
        reopen()
        assert read_tasks() == reassigned
        first_result = case.run_worker(first_run_id)
        assert first_result["status"] == "COMPLETED", first_result
        assert requests[-1]["model"] == admitted["job_scoring"]["model"]
        first_payload = json.dumps(requests[-1])
        assert reassigned["job_scoring"]["model"] not in first_payload
        for task, selection in admitted.items():
            if task != "job_scoring":
                assert selection["model"] not in first_payload
        assert configurations[-1] == admitted

        # A later admission uses the persisted reassigned model; disabling
        # scoring afterward remains independent of that admitted snapshot.
        reopen()
        second_admission = case.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "scoring-snapshot-reassigned-110"},
        )
        assert second_admission.status_code == 202, second_admission.text
        second_run_id = second_admission.json()["operation_id"]
        disabled = {
            **reassigned,
            "job_scoring": {"provider": "disabled", "model": None},
        }
        assert save_tasks(disabled) == disabled
        reopen()
        assert read_tasks() == disabled
        second_result = case.run_worker(second_run_id)
        assert second_result["status"] == "COMPLETED", second_result
        assert requests[-1]["model"] == reassigned["job_scoring"]["model"]
        assert configurations[-1] == reassigned

        refused = case.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "scoring-snapshot-disabled-110"},
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "AI_PROVIDER_DISABLED"
        assert len(requests) == 2

        reopen()
        history = case.client.get("/profiles/fixture/ai-cost-plan/evaluations")
        assert history.status_code == 200, history.text
        runs = {
            run["run_id"]: (run["task_provider"], run["task_model"])
            for run in history.json()["runs"]
        }
        assert runs == {
            first_run_id: ("openai-compatible", admitted["job_scoring"]["model"]),
            second_run_id: ("openai-compatible", reassigned["job_scoring"]["model"]),
        }
        other = case.client.get("/profiles/other/ai-cost-plan/evaluations")
        assert other.status_code == 200, other.text
        assert other.json()["runs"] == []
    finally:
        case.doCleanups()


def test_scoring_reassignment_next_to_other_tasks_persists_across_api_and_worker_restart():
    case = durable.DurableAIEvaluationTests(methodName="runTest")
    case.setUp()
    requests = []
    configurations = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "category": "REVIEW",
            "rationale": "Synthetic reassigned scoring result.",
            "job_evidence": [],
        })}}]})

    provider = OpenAICompatibleProvider(client_factory=lambda **options: httpx.Client(
        transport=httpx.MockTransport(respond), **options))

    class Router:
        def __init__(self, configuration):
            configurations.append(configuration.to_dict())
            self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider)

        def generate_structured(self, **kwargs):
            return self.router.generate_structured(**kwargs)

    def reopen():
        case.client.close()
        case.store.engine.dispose()
        case.store = Store(case.url)
        case.addCleanup(case.store.engine.dispose)
        case.client = case.new_client()

    def read_tasks():
        response = case.client.get("/profiles/fixture/ai-task-settings")
        assert response.status_code == 200, response.text
        return response.json()["tasks"]

    def save_tasks(tasks):
        response = case.client.put(
            "/profiles/fixture/ai-task-settings", json={"tasks": tasks},
        )
        assert response.status_code == 200, response.text
        return response.json()["tasks"]

    try:
        case.router = Router
        initial = {
            task: {
                "provider": "openai-compatible",
                "model": f"synthetic-{task.replace('_', '-')}-one",
            }
            for task in AI_TASKS
        }
        assert save_tasks(initial) == initial
        reopen()
        assert read_tasks() == initial

        first_admission = case.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "scoring-reassignment-first-110"},
        )
        assert first_admission.status_code == 202, first_admission.text
        first_run_id = first_admission.json()["operation_id"]
        first_result = case.run_worker(first_run_id)
        assert first_result["status"] == "COMPLETED", first_result
        assert len(requests) == 1
        assert requests[0]["model"] == initial["job_scoring"]["model"]
        serialized = json.dumps(requests[0])
        for task, selection in initial.items():
            if task != "job_scoring":
                assert selection["model"] not in serialized

        # Reassign only scoring next to the other unchanged task selections.
        reassigned = read_tasks()
        reassigned["job_scoring"] = {
            "provider": "openai-compatible",
            "model": "synthetic-scoring-reassigned-two",
        }
        assert save_tasks(reassigned) == reassigned
        reopen()
        reopened = read_tasks()
        assert reopened == reassigned
        assert {task: selection for task, selection in reopened.items()
                if task != "job_scoring"} == {
            task: selection for task, selection in initial.items()
            if task != "job_scoring"
        }
        assert case.store.ai_task_settings("fixture") == reassigned

        second_admission = case.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "scoring-reassignment-second-110"},
        )
        assert second_admission.status_code == 202, second_admission.text
        second_run_id = second_admission.json()["operation_id"]
        second_result = case.run_worker(second_run_id)
        assert second_result["status"] == "COMPLETED", second_result
        assert len(requests) == 2
        assert requests[1]["model"] == reassigned["job_scoring"]["model"]
        second_payload = json.dumps(requests[1])
        assert initial["job_scoring"]["model"] not in second_payload
        for task, selection in reassigned.items():
            if task != "job_scoring":
                assert selection["model"] not in second_payload
        assert len(configurations) == 2
        assert configurations[0]["job_scoring"] == initial["job_scoring"]
        assert configurations[1] == reassigned

        reopen()
        history = case.client.get("/profiles/fixture/ai-cost-plan/evaluations")
        assert history.status_code == 200, history.text
        runs = {
            run["run_id"]: (run["task_provider"], run["task_model"])
            for run in history.json()["runs"]
        }
        assert runs == {
            first_run_id: ("openai-compatible", initial["job_scoring"]["model"]),
            second_run_id: ("openai-compatible", reassigned["job_scoring"]["model"]),
        }
        other = case.client.get("/profiles/other/ai-cost-plan/evaluations")
        assert other.status_code == 200, other.text
        assert other.json()["runs"] == []
        other_settings = case.client.get("/profiles/other/ai-task-settings")
        assert other_settings.status_code == 200, other_settings.text
        assert all(selection == {"provider": "disabled", "model": None}
                   for selection in other_settings.json()["tasks"].values())
    finally:
        case.doCleanups()
