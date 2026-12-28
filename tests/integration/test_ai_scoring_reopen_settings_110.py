"""The ordinary queued scoring caller reads persisted, profile-scoped choices."""

import copy
import json

import httpx
from sqlalchemy import select, update

from packages.persistence import models
from packages.persistence.store import Store
from services.ai.providers import AIProviderNotSentError, OpenAICompatibleProvider
from services.ai.tasks import AI_TASKS, AITaskConfiguration, AITaskRouter
from services.data_export import export_profile_backup
from tests.integration import test_durable_ai_evaluation as durable
from tests.integration.test_spine import PROFILE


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


def test_restored_stale_disabled_task_row_does_not_pollute_settings_or_snapshot():
    case = durable.DurableAIEvaluationTests(methodName="runTest")
    case.setUp()
    try:
        source = copy.deepcopy(PROFILE)
        source.update(
            id="source", name="Synthetic source", email="source@example.invalid",
        )
        case.store.save_profile(source)
        source_settings = {
            task: {
                "provider": "openai-compatible",
                "model": f"synthetic-source-{task.replace('_', '-')}",
            }
            for task in AI_TASKS
        }
        case.store.save_ai_task_settings("source", source_settings)
        archived_variants = {
            "job_match": ("source-archived-job-match", "synthetic-source-archived-match"),
            "JOB_SCORING": ("source-archived-upper", "synthetic-source-archived-upper"),
            "job-scoring": ("source-archived-hyphen", "synthetic-source-archived-hyphen"),
            " job_scoring ": ("source-archived-space", "synthetic-source-archived-space"),
        }
        with case.store.engine.begin() as connection:
            for index, (task, (row_id, model)) in enumerate(archived_variants.items()):
                connection.execute(models.ai_task_settings.insert().values(
                    id=row_id,
                    profile_id="source",
                    task=task,
                    provider="openai-compatible",
                    model=model,
                    updated_at=f"2025-0{index + 1}-01T00:00:00+00:00",
                ))

        backup = export_profile_backup(case.store, "source", output_dir=case.root)
        preview = case.client.post("/profile-restores/preview", json={"backup": backup})
        assert preview.status_code == 200, preview.text
        restored = case.client.post("/profile-restores", json={
            "backup": backup,
            "request_id": "restored-stale-task-110",
            "expected_fingerprint": preview.json()["fingerprint"],
            "confirmed": True,
        })
        assert restored.status_code == 201, restored.text
        restored_id = restored.json()["profile_id"]

        with case.store.engine.connect() as connection:
            raw = {
                row["task"]: dict(row)
                for row in connection.execute(
                    select(models.ai_task_settings).where(
                        models.ai_task_settings.c.profile_id == restored_id,
                    )
                ).mappings()
            }
        assert raw["job_match"]["provider"] == "disabled"
        assert raw["job_match"]["model"] is None
        assert set(raw) == set(AI_TASKS) | set(archived_variants)
        for task in archived_variants:
            assert raw[task]["provider"] == "disabled"
            assert raw[task]["model"] is None
        restored_archived = {
            task: {
                "provider": raw[task]["provider"],
                "model": raw[task]["model"],
                "updated_at": raw[task]["updated_at"],
                "id": raw[task]["id"],
            }
            for task in archived_variants
        }

        read = case.client.get(f"/profiles/{restored_id}/ai-task-settings")
        assert read.status_code == 200, read.text
        assert set(read.json()["tasks"]) == set(AI_TASKS)
        assert all(selection == {"provider": "disabled", "model": None}
                   for selection in read.json()["tasks"].values())

        configured = {
            task: {
                "provider": "openai-compatible",
                "model": f"synthetic-restored-{task.replace('_', '-')}",
            }
            for task in AI_TASKS
        }
        saved = case.client.put(
            f"/profiles/{restored_id}/ai-task-settings",
            json={"tasks": configured},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["tasks"] == configured
        assert "job_match" not in saved.json()["tasks"]
        for task in archived_variants:
            assert task not in saved.json()["tasks"]
        assert case.store.ai_task_settings(restored_id) == configured
        with case.store.engine.connect() as connection:
            stale_rows = {
                row["task"]: {
                    "provider": row["provider"],
                    "model": row["model"],
                    "updated_at": row["updated_at"],
                    "id": row["id"],
                }
                for row in connection.execute(
                    select(models.ai_task_settings).where(
                        models.ai_task_settings.c.profile_id == restored_id,
                    )
                ).mappings()
                if row["task"] in archived_variants
            }
        assert stale_rows == restored_archived
        reopened = Store(case.url)
        try:
            assert reopened.ai_task_settings(restored_id) == configured
            assert AITaskConfiguration.from_mapping(
                reopened.ai_task_settings(restored_id),
            ).to_dict() == configured
        finally:
            reopened.engine.dispose()
        other_settings = case.client.get("/profiles/other/ai-task-settings")
        assert other_settings.status_code == 200, other_settings.text
        assert all(selection == {"provider": "disabled", "model": None}
                   for selection in other_settings.json()["tasks"].values())
        assert case.store.ai_task_settings("other") == {}
        with case.store.engine.connect() as connection:
            stale = connection.execute(
                select(models.ai_task_settings.c.provider, models.ai_task_settings.c.model)
                .where(
                    models.ai_task_settings.c.profile_id == restored_id,
                    models.ai_task_settings.c.task == "job_match",
                )
            ).one()
        assert stale == ("disabled", None)
        assert AITaskConfiguration.from_mapping(
            case.store.ai_task_settings(restored_id),
        ).to_dict() == configured
    finally:
        case.doCleanups()


def test_ordinary_scoring_retry_keeps_snapshot_with_stale_disabled_settings():
    case = durable.DurableAIEvaluationTests(methodName="runTest")
    case.setUp()
    requests = []
    attempts = {"count": 0}
    configurations = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "category": "REVIEW",
            "rationale": "Synthetic retried scoring result.",
            "job_evidence": [],
        })}}]})

    provider = OpenAICompatibleProvider(client_factory=lambda **options: httpx.Client(
        transport=httpx.MockTransport(respond), **options))

    class Router:
        def __init__(self, configuration):
            configurations.append(configuration.to_dict())
            self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider)

        def generate_structured(self, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise AIProviderNotSentError("AI_PROVIDER_CONCURRENCY_LIMIT")
            return self.router.generate_structured(**kwargs)

    def reopen():
        case.client.close()
        case.store.engine.dispose()
        case.store = Store(case.url)
        case.addCleanup(case.store.engine.dispose)
        case.client = case.new_client()

    try:
        case.router = Router
        with case.store.engine.begin() as connection:
            connection.execute(models.ai_task_settings.insert().values(
                id="stale-legacy-fixture-row-110",
                profile_id="fixture",
                task="job_match",
                provider="disabled",
                model=None,
                updated_at="2026-10-11T00:00:00+00:00",
            ))
        configured = {
            task: {
                "provider": "openai-compatible",
                "model": f"synthetic-retry-{task.replace('_', '-')}",
            }
            for task in AI_TASKS
        }
        saved = case.client.put(
            "/profiles/fixture/ai-task-settings", json={"tasks": configured},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["tasks"] == configured

        admitted = case.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "scoring-retry-stale-110-0001"},
        )
        assert admitted.status_code == 202, admitted.text
        operation_id = admitted.json()["operation_id"]
        first = case.run_worker(operation_id)
        assert first["status"] == "QUEUED", first
        assert first["error_category"] == "AI_PROVIDER_NOT_SENT_RETRYABLE"
        assert requests == []

        # Replay stale disabled settings while the admitted retry is waiting.
        disabled = {
            task: {"provider": "disabled", "model": None} for task in AI_TASKS
        }
        replayed = case.client.put(
            "/profiles/fixture/ai-task-settings", json={"tasks": disabled},
        )
        assert replayed.status_code == 200, replayed.text
        assert replayed.json()["tasks"] == disabled
        assert "job_match" not in replayed.json()["tasks"]
        with case.store.engine.begin() as connection:
            connection.execute(update(models.operations).where(
                models.operations.c.id == operation_id,
            ).values(next_attempt_at="2000-01-01T00:00:00+00:00"))
        reopen()

        second = case.run_worker(operation_id)
        assert second["status"] == "COMPLETED", second
        assert attempts["count"] == 2
        assert len(requests) == 1
        assert requests[0]["model"] == configured["job_scoring"]["model"]
        payload = json.dumps(requests[0])
        for task, selection in configured.items():
            if task != "job_scoring":
                assert selection["model"] not in payload
        assert configurations[-1] == configured
        with case.store.engine.connect() as connection:
            batch = connection.execute(
                select(models.ai_evaluation_batches).where(
                    models.ai_evaluation_batches.c.id == operation_id,
                )
            ).mappings().one()
        assert batch["snapshot"]["configuration"] == configured
        assert "job_match" not in batch["snapshot"]["configuration"]

        reopen()
        history = case.client.get("/profiles/fixture/ai-cost-plan/evaluations")
        assert history.status_code == 200, history.text
        run = history.json()["runs"][0]
        assert run["run_id"] == operation_id
        assert run["task_model"] == configured["job_scoring"]["model"]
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


def test_active_and_archived_rows_protect_current_assignment_and_retry_snapshot():
    case = durable.DurableAIEvaluationTests(methodName="runTest")
    case.setUp()
    requests = []
    attempts = {"count": 0}
    configurations = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "category": "REVIEW",
            "rationale": "Synthetic archived-row retry result.",
            "job_evidence": [],
        })}}]})

    provider = OpenAICompatibleProvider(client_factory=lambda **options: httpx.Client(
        transport=httpx.MockTransport(respond), **options))

    class Router:
        def __init__(self, configuration):
            configurations.append(configuration.to_dict())
            self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider)

        def generate_structured(self, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise AIProviderNotSentError("AI_PROVIDER_CONCURRENCY_LIMIT")
            return self.router.generate_structured(**kwargs)

    def reopen():
        case.client.close()
        case.store.engine.dispose()
        case.store = Store(case.url)
        case.addCleanup(case.store.engine.dispose)
        case.client = case.new_client()

    def archived_rows():
        with case.store.engine.connect() as connection:
            return {
                row["task"]: dict(row)
                for row in connection.execute(
                    select(models.ai_task_settings).where(
                        models.ai_task_settings.c.profile_id == "fixture",
                        models.ai_task_settings.c.task.in_(
                            ("job_match", "Job_Scoring", "JOB_SCORING",
                             "job-scoring", " job_scoring "),
                        ),
                    )
                ).mappings()
            }

    try:
        case.router = Router
        archived = {
            "job_match": {
                "id": "archived-legacy-scoring-row-110",
                "task": "job_match",
                "provider": "openai-compatible",
                "model": "synthetic-archived-legacy-scoring",
                "updated_at": "2025-01-01T00:00:00+00:00",
            },
            "Job_Scoring": {
                "id": "archived-case-conflict-row-110",
                "task": "Job_Scoring",
                "provider": "openai-compatible",
                "model": "synthetic-archived-case-scoring",
                "updated_at": "2025-02-01T00:00:00+00:00",
            },
            "JOB_SCORING": {
                "id": "archived-upper-conflict-row-110",
                "task": "JOB_SCORING",
                "provider": "openai-compatible",
                "model": "synthetic-archived-upper-scoring",
                "updated_at": "2025-03-01T00:00:00+00:00",
            },
            "job-scoring": {
                "id": "archived-hyphen-conflict-row-110",
                "task": "job-scoring",
                "provider": "openai-compatible",
                "model": "synthetic-archived-hyphen-scoring",
                "updated_at": "2025-04-01T00:00:00+00:00",
            },
            " job_scoring ": {
                "id": "archived-space-conflict-row-110",
                "task": " job_scoring ",
                "provider": "openai-compatible",
                "model": "synthetic-archived-space-scoring",
                "updated_at": "2025-05-01T00:00:00+00:00",
            },
        }
        with case.store.engine.begin() as connection:
            for expected in archived.values():
                connection.execute(models.ai_task_settings.insert().values(
                    profile_id="fixture", **expected,
                ))
            connection.execute(models.ai_task_settings.insert().values(
                id="other-archived-variant-row-110",
                profile_id="other",
                task="JOB_SCORING",
                provider="openai-compatible",
                model="synthetic-other-archived-scoring",
                updated_at="2025-06-01T00:00:00+00:00",
            ))
        before_archived = archived_rows()
        for task, expected in archived.items():
            row = before_archived[task]
            assert row["id"] == expected["id"]
            assert row["provider"] == expected["provider"]
            assert row["model"] == expected["model"]
            assert row["updated_at"] == expected["updated_at"]

        admitted_scoring = {
            "provider": "openai-compatible",
            "model": "synthetic-admitted-scoring",
        }
        admitted_tasks = {
            task: {
                "provider": "openai-compatible",
                "model": f"synthetic-admitted-{task.replace('_', '-')}",
            }
            for task in AI_TASKS
        }
        admitted_tasks["job_scoring"] = admitted_scoring
        saved = case.client.put(
            "/profiles/fixture/ai-task-settings", json={"tasks": admitted_tasks},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["tasks"] == admitted_tasks
        assert "job_match" not in saved.json()["tasks"]
        assert "Job_Scoring" not in saved.json()["tasks"]

        # Replaying archived legacy keys must neither overwrite the current
        # scoring assignment nor mutate the stored archived rows.
        replayed = case.store.save_ai_task_settings("fixture", {
            "job_match": {"provider": "disabled", "model": None},
            "Job_Scoring": {"provider": "disabled", "model": None},
            "JOB_SCORING": {"provider": "disabled", "model": None},
            "job-scoring": {"provider": "disabled", "model": None},
            " job_scoring ": {"provider": "disabled", "model": None},
        })
        assert replayed == admitted_tasks
        assert archived_rows() == before_archived
        assert case.client.get(
            "/profiles/fixture/ai-task-settings",
        ).json()["tasks"] == admitted_tasks

        admitted = case.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "scoring-archived-retry-110-0001"},
        )
        assert admitted.status_code == 202, admitted.text
        operation_id = admitted.json()["operation_id"]
        first = case.run_worker(operation_id)
        assert first["status"] == "QUEUED", first
        assert first["error_category"] == "AI_PROVIDER_NOT_SENT_RETRYABLE"
        assert requests == []

        reassigned_tasks = {
            **admitted_tasks,
            "job_scoring": {
                "provider": "openai-compatible",
                "model": "synthetic-reassigned-scoring",
            },
        }
        reassigned = case.client.put(
            "/profiles/fixture/ai-task-settings",
            json={"tasks": reassigned_tasks},
        )
        assert reassigned.status_code == 200, reassigned.text
        assert reassigned.json()["tasks"] == reassigned_tasks
        assert archived_rows() == before_archived
        with case.store.engine.begin() as connection:
            connection.execute(update(models.operations).where(
                models.operations.c.id == operation_id,
            ).values(next_attempt_at="2000-01-01T00:00:00+00:00"))
        reopen()

        second = case.run_worker(operation_id)
        assert second["status"] == "COMPLETED", second
        assert attempts["count"] == 2
        assert len(requests) == 1
        assert requests[0]["model"] == admitted_scoring["model"]
        assert configurations[-1] == admitted_tasks
        with case.store.engine.connect() as connection:
            batch = connection.execute(
                select(models.ai_evaluation_batches).where(
                    models.ai_evaluation_batches.c.id == operation_id,
                )
            ).mappings().one()
        assert batch["snapshot"]["configuration"] == admitted_tasks
        assert archived_rows() == before_archived

        reopen()
        current = case.client.get("/profiles/fixture/ai-task-settings")
        assert current.status_code == 200, current.text
        assert current.json()["tasks"] == reassigned_tasks
        assert case.store.ai_task_settings("fixture") == reassigned_tasks
        history = case.client.get("/profiles/fixture/ai-cost-plan/evaluations")
        assert history.status_code == 200, history.text
        run = history.json()["runs"][0]
        assert run["run_id"] == operation_id
        assert run["task_model"] == admitted_scoring["model"]
        assert archived_rows() == before_archived
        assert case.store.ai_task_settings("other") == {}
        other_settings = case.client.get("/profiles/other/ai-task-settings")
        assert other_settings.status_code == 200, other_settings.text
        assert all(selection == {"provider": "disabled", "model": None}
                   for selection in other_settings.json()["tasks"].values())
        with case.store.engine.connect() as connection:
            other_archived = connection.execute(
                select(models.ai_task_settings.c.provider, models.ai_task_settings.c.model,
                       models.ai_task_settings.c.updated_at).where(
                    models.ai_task_settings.c.profile_id == "other",
                    models.ai_task_settings.c.task == "JOB_SCORING",
                )
            ).one()
        assert tuple(other_archived) == (
            "openai-compatible", "synthetic-other-archived-scoring",
            "2025-06-01T00:00:00+00:00",
        )
    finally:
        case.doCleanups()
