"""Per-task AI routing keeps tasks independent and unsupported providers closed."""
import socket
import unittest
from unittest.mock import patch


class AITaskConfigurationTests(unittest.TestCase):
    def test_every_task_has_an_explicit_safe_no_ai_fallback(self):
        from services.ai.tasks import AI_TASKS, fallback_capabilities

        capabilities = fallback_capabilities()
        self.assertEqual(set(capabilities), set(AI_TASKS))
        self.assertEqual(capabilities["job_scoring"]["mode"], "DETERMINISTIC")
        self.assertEqual(capabilities["resume_tailoring"]["mode"], "DETERMINISTIC")
        self.assertEqual(capabilities["cover_letters"]["mode"], "DETERMINISTIC")
        self.assertEqual(capabilities["free_form_answers"]["mode"], "UNAVAILABLE")
        self.assertEqual(capabilities["company_summarization"]["mode"], "UNAVAILABLE")
        self.assertEqual(capabilities["skill_gap_learning_plan"]["mode"], "DETERMINISTIC")
        self.assertTrue(all(value["description"].strip() for value in capabilities.values()))

    def test_default_configuration_disables_every_task(self):
        from services.ai.providers import AIProviderDisabled
        from services.ai.tasks import AI_TASKS, AITaskConfiguration, AITaskRouter

        configuration = AITaskConfiguration.default()

        self.assertEqual(len(AI_TASKS), 8)
        self.assertEqual(set(configuration.tasks), set(AI_TASKS))
        for task in AI_TASKS:
            selection = configuration.for_task(task)
            self.assertEqual(selection.provider, "disabled")
            self.assertIsNone(selection.model)

        # Existing profiles that predate this task receive its disabled default.
        legacy = AITaskConfiguration.from_mapping({
            "job_scoring": {"provider": "openai", "model": "fixture-model"},
        })
        self.assertEqual(
            legacy.for_task("skill_gap_learning_plan").provider, "disabled",
        )
        self.assertIsNone(legacy.for_task("skill_gap_learning_plan").model)

        router = AITaskRouter(configuration)
        with patch.object(socket, "create_connection", side_effect=AssertionError("unexpected network")):
            with self.assertRaises(AIProviderDisabled):
                router.generate(task="job_scoring", prompt="private", timeout_seconds=1)

    def test_each_task_routes_its_own_provider_and_model(self):
        from services.ai.tasks import AI_TASKS, AITaskConfiguration, AITaskRouter

        mapping = {
            task: {"provider": "openai", "model": f"test-model-{index}"}
            for index, task in enumerate(AI_TASKS)
        }
        configuration = AITaskConfiguration.from_mapping(mapping)
        calls = []

        class RecordingProvider:
            def generate(self, *, task, model, prompt, timeout_seconds):
                calls.append((task, model, prompt, timeout_seconds))
                return f"result:{task}:{model}"

        router = AITaskRouter(configuration, provider_factory=lambda name: RecordingProvider())
        with patch.object(socket, "create_connection", side_effect=AssertionError("unexpected network")):
            for task in AI_TASKS:
                result = router.generate(task=task, prompt="synthetic", timeout_seconds=1)
                self.assertEqual(result, f"result:{task}:test-model-{AI_TASKS.index(task)}")

        self.assertEqual(
            calls,
            [(task, f"test-model-{AI_TASKS.index(task)}", "synthetic", 1) for task in AI_TASKS],
        )

    def test_unknown_task_is_rejected_without_echoing_input(self):
        from services.ai.tasks import AITaskConfiguration

        with self.assertRaises(ValueError) as error:
            AITaskConfiguration.default().for_task("private-task-name")

        self.assertEqual(str(error.exception), "AI_TASK_UNSUPPORTED")
        self.assertNotIn("private-task-name", str(error.exception))

    def test_model_identifiers_reject_secret_shaped_values_without_echoing(self):
        from services.ai.tasks import AITaskConfiguration

        with self.assertRaises(ValueError) as error:
            AITaskConfiguration.from_mapping({
                "job_scoring": {"provider": "openai", "model": "sk-live-private-token"},
            })

        self.assertEqual(str(error.exception), "AI_MODEL_ID_INVALID")
        self.assertNotIn("sk-live-private-token", str(error.exception))

    def test_enabled_provider_requires_a_model_identifier(self):
        from services.ai.tasks import AITaskConfiguration

        with self.assertRaises(ValueError) as error:
            AITaskConfiguration.from_mapping({
                "job_scoring": {"provider": "openai"},
            })

        self.assertEqual(str(error.exception), "AI_MODEL_ID_REQUIRED")

    def test_unimplemented_provider_fails_closed_before_generation(self):
        from services.ai.tasks import AITaskConfiguration, AITaskRouter

        configuration = AITaskConfiguration.from_mapping({
            "job_scoring": {"provider": "anthropic", "model": "model-x"},
        })
        router = AITaskRouter(configuration)
        with patch.object(socket, "create_connection", side_effect=AssertionError("unexpected network")):
            with self.assertRaises(ValueError) as error:
                router.generate(task="job_scoring", prompt="private prompt", timeout_seconds=1)

        self.assertEqual(str(error.exception), "AI_PROVIDER_UNSUPPORTED")
        self.assertNotIn("private prompt", str(error.exception))

    def test_configuration_serialization_and_roundtrip(self):
        from services.ai.tasks import AI_TASKS, AITaskConfiguration

        config = AITaskConfiguration.from_mapping({
            "job_scoring": {"provider": "openai", "model": "gpt-4o-mini"},
            "resume_tailoring": {"provider": "ollama", "model": "llama3.2"},
        })
        serialized = config.to_dict()

        self.assertEqual(len(serialized), len(AI_TASKS))
        self.assertEqual(serialized["job_scoring"], {"provider": "openai", "model": "gpt-4o-mini"})
        self.assertEqual(serialized["resume_tailoring"], {"provider": "ollama", "model": "llama3.2"})
        self.assertEqual(serialized["job_parsing"], {"provider": "disabled", "model": None})

        # Roundtrip reconstruction
        reconstructed = AITaskConfiguration.from_mapping(serialized)
        self.assertEqual(reconstructed.to_dict(), serialized)

    def test_with_update_returns_immutable_updated_configuration(self):
        from services.ai.tasks import AITaskConfiguration

        initial = AITaskConfiguration.default()
        updated = initial.with_update({
            "job_scoring": {"provider": "openai", "model": "gpt-4o-mini"},
        })

        self.assertEqual(initial.for_task("job_scoring").provider, "disabled")
        self.assertEqual(updated.for_task("job_scoring").provider, "openai")
        self.assertEqual(updated.for_task("job_scoring").model, "gpt-4o-mini")

        with self.assertRaises(ValueError) as error:
            initial.with_update({"invalid_task": {"provider": "openai", "model": "gpt-4o"}})
        self.assertEqual(str(error.exception), "AI_TASK_UNSUPPORTED")

    def test_router_get_task_summary_includes_fallbacks(self):
        from services.ai.tasks import AI_TASKS, AITaskConfiguration, AITaskRouter

        config = AITaskConfiguration.from_mapping({
            "job_scoring": {"provider": "openai", "model": "gpt-4o-mini"},
        })
        router = AITaskRouter(config)
        summary = router.get_task_summary()

        self.assertEqual(set(summary), set(AI_TASKS))
        self.assertEqual(summary["job_scoring"]["provider"], "openai")
        self.assertEqual(summary["job_scoring"]["model"], "gpt-4o-mini")
        self.assertEqual(summary["job_scoring"]["fallback_mode"], "DETERMINISTIC")
        self.assertEqual(summary["free_form_answers"]["provider"], "disabled")
        self.assertEqual(summary["free_form_answers"]["fallback_mode"], "UNAVAILABLE")


class AITaskFallbackChainBehaviourTests(unittest.TestCase):
    def _configuration(self):
        from services.ai.tasks import AITaskConfiguration

        return AITaskConfiguration.from_mapping({
            "job_scoring": {"provider": "openai", "model": "gpt-4o"},
        })

    def test_configuration_and_selection_validation_paths(self):
        from services.ai.tasks import AITaskConfiguration, TaskModelSelection

        with self.assertRaises(ValueError) as error:
            TaskModelSelection(provider="INVALID PROVIDER", model="model-a")
        self.assertEqual(str(error.exception), "AI_PROVIDER_NAME_INVALID")
        with self.assertRaises(ValueError):
            AITaskConfiguration({})
        with self.assertRaises(ValueError):
            AITaskConfiguration.from_mapping("not-a-mapping")
        with self.assertRaises(ValueError) as error:
            AITaskConfiguration.from_mapping({"unknown_task": {}})
        self.assertEqual(str(error.exception), "AI_TASK_UNSUPPORTED")
        with self.assertRaises(ValueError):
            AITaskConfiguration.from_mapping({
                "job_scoring": {"provider": "openai", "model": "gpt-4o", "extra": 1},
            })
        with self.assertRaises(ValueError):
            AITaskConfiguration.default().with_update("not-a-mapping")
        with self.assertRaises(ValueError):
            AITaskConfiguration.default().with_update({"job_scoring": "not-a-mapping"})

    def test_fallback_chain_validation_rejects_unsafe_or_ambiguous_chains(self):
        from services.ai.tasks import AITaskConfiguration, AITaskRouter

        config = self._configuration()
        invalid_chains = (
            ["not-a-mapping"],
            {"unknown_task": [{"provider": "local", "model": "model-a"}]},
            {"job_scoring": "not-a-sequence"},
            {"job_scoring": {"provider": "local", "model": "model-a"}},
            {"job_scoring": [{"provider": "local", "model": "model-a", "extra": 1}]},
            {"job_scoring": [123]},
            {"job_scoring": [{"provider": "disabled", "model": None}]},
            {"job_scoring": [{"provider": "openai", "model": "gpt-4o"}]},
            {"job_scoring": [
                {"provider": "local", "model": "model-a"},
                {"provider": "local", "model": "model-a"},
            ]},
            {"job_scoring": [{"provider": "local", "model": "model-a"}] * 5},
        )
        for chains in invalid_chains:
            with self.subTest(chains=chains), self.assertRaises(ValueError):
                AITaskRouter(config, fallback_chains=chains)
        with self.assertRaises(ValueError) as error:
            AITaskRouter(AITaskConfiguration.default(), fallback_chains={
                "job_scoring": [{"provider": "local", "model": "model-a"}],
            })
        self.assertEqual(str(error.exception), "AI_TASK_CONFIG_INVALID")

    def test_valid_fallback_chain_supports_selection_objects_and_summary(self):
        from services.ai.tasks import AITaskRouter, TaskModelSelection

        config = self._configuration()
        fallback = TaskModelSelection(provider="local", model="local-a")
        router = AITaskRouter(config, fallback_chains={"job_scoring": [fallback]})
        self.assertEqual(
            router.selections_for_task("job_scoring"),
            (config.for_task("job_scoring"), fallback),
        )
        summary = router.get_task_summary()["job_scoring"]
        self.assertEqual(
            summary["provider_fallback_chain"],
            [{"provider": "local", "model": "local-a"}],
        )
        self.assertEqual(summary["fallback_mode"], "DETERMINISTIC")

    def test_generate_falls_back_only_on_not_sent_transient_failure(self):
        from services.ai.providers import AIProviderNotSentError, ProviderCapabilities
        from services.ai.tasks import AITaskRouter

        class Provider:
            capabilities = ProviderCapabilities(text_generation=True, structured_output=True)

            def __init__(self, *, result=None, error=None):
                self.result = result
                self.error = error
                self.calls = []

            def generate(self, **kwargs):
                self.calls.append(kwargs)
                if self.error is not None:
                    raise self.error
                return self.result

        primary = Provider(error=AIProviderNotSentError("AI_PROVIDER_RATE_LIMIT"))
        fallback = Provider(result="fallback-output")
        router = AITaskRouter(
            self._configuration(),
            provider_factory=lambda name: {"openai": primary, "local": fallback}[name],
            fallback_chains={"job_scoring": [{"provider": "local", "model": "local-a"}]},
        )
        self.assertEqual(
            router.generate(task="job_scoring", prompt="synthetic", timeout_seconds=1),
            "fallback-output",
        )
        self.assertEqual((len(primary.calls), len(fallback.calls)), (1, 1))
        self.assertEqual(fallback.calls[0]["model"], "local-a")

        blocked_primary = Provider(
            error=AIProviderNotSentError("AI_PROVIDER_BUDGET_EXCEEDED"))
        blocked_fallback = Provider(result="must-not-run")
        blocked_router = AITaskRouter(
            self._configuration(),
            provider_factory=lambda name: {
                "openai": blocked_primary, "local": blocked_fallback,
            }[name],
            fallback_chains={"job_scoring": [{"provider": "local", "model": "local-a"}]},
        )
        with self.assertRaises(AIProviderNotSentError) as error:
            blocked_router.generate(task="job_scoring", prompt="synthetic", timeout_seconds=1)
        self.assertEqual(error.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(blocked_fallback.calls, [])

    def test_generate_structured_falls_back_with_cancellation_and_maps_failures(self):
        import threading

        from services.ai.providers import (
            AIProviderError, AIProviderNotSentError, ProviderCapabilities,
        )
        from services.ai.structured_output import StrictAIResult, StructuredOutputError
        from services.ai.tasks import AITaskRouter

        class Score(StrictAIResult):
            score: int

        class Provider:
            capabilities = ProviderCapabilities(text_generation=True, structured_output=True)

            def __init__(self, *, result=None, error=None):
                self.result = result
                self.error = error
                self.calls = []

            def generate(self, **kwargs):
                self.calls.append(kwargs)
                if self.error is not None:
                    raise self.error
                return self.result

        primary = Provider(error=AIProviderNotSentError("AI_PROVIDER_TIMEOUT"))
        fallback = Provider(result='{"score": 7}')
        cancel = threading.Event()
        router = AITaskRouter(
            self._configuration(),
            provider_factory=lambda name: {"openai": primary, "local": fallback}[name],
            fallback_chains={"job_scoring": [{"provider": "local", "model": "local-a"}]},
        )
        result = router.generate_structured(
            task="job_scoring", prompt="synthetic", timeout_seconds=1,
            result_model=Score, cancellation_event=cancel,
        )
        self.assertEqual(result.score, 7)
        self.assertIs(fallback.calls[0]["cancellation_event"], cancel)

        def factory_error(error):
            def factory(_name):
                raise error
            return factory

        with self.assertRaises(ValueError) as error:
            AITaskRouter(
                self._configuration(),
                provider_factory=factory_error(ValueError("AI_PROVIDER_UNSUPPORTED")),
            ).generate_structured(
                task="job_scoring", prompt="synthetic", timeout_seconds=1, result_model=Score)
        self.assertEqual(str(error.exception), "AI_PROVIDER_UNSUPPORTED")
        for factory in (
            factory_error(ValueError("other failure")),
            factory_error(RuntimeError("private factory failure")),
        ):
            with self.subTest(factory=factory), self.assertRaises(StructuredOutputError) as error:
                AITaskRouter(self._configuration(), provider_factory=factory).generate_structured(
                    task="job_scoring", prompt="synthetic", timeout_seconds=1,
                    result_model=Score,
                )
            self.assertEqual(error.exception.code, "AI_STRUCTURED_PROVIDER_FAILED")

        class BrokenCapabilities:
            @property
            def capabilities(self):
                raise RuntimeError("private capability failure")

        with self.assertRaises(StructuredOutputError) as error:
            AITaskRouter(
                self._configuration(),
                provider_factory=lambda _name: BrokenCapabilities(),
            ).generate_structured(
                task="job_scoring", prompt="synthetic", timeout_seconds=1, result_model=Score)
        self.assertEqual(error.exception.code, "AI_STRUCTURED_OUTPUT_UNSUPPORTED")

        for error, expected_code in (
            (AIProviderError("AI_PROVIDER_TIMEOUT"), "AI_PROVIDER_TIMEOUT"),
            (AIProviderError("AI_PROVIDER_HTTP_ERROR"), "AI_STRUCTURED_PROVIDER_FAILED"),
            (RuntimeError("private provider failure"), "AI_STRUCTURED_PROVIDER_FAILED"),
        ):
            with self.subTest(error=type(error).__name__), self.assertRaises(
                    (AIProviderError, StructuredOutputError)) as raised:
                AITaskRouter(
                    self._configuration(),
                    provider_factory=lambda _name, error=error: Provider(error=error),
                ).generate_structured(
                    task="job_scoring", prompt="synthetic", timeout_seconds=1,
                    result_model=Score,
                )
            self.assertEqual(
                getattr(raised.exception, "code", str(raised.exception)), expected_code)

        transient = AIProviderNotSentError("AI_PROVIDER_RATE_LIMIT")
        with self.assertRaises(AIProviderNotSentError) as raised:
            AITaskRouter(
                self._configuration(),
                provider_factory=lambda _name: Provider(error=transient),
                fallback_chains={"job_scoring": [{"provider": "local", "model": "local-a"}]},
            ).generate_structured(
                task="job_scoring", prompt="synthetic", timeout_seconds=1, result_model=Score)
        self.assertEqual(raised.exception.code, "AI_PROVIDER_RATE_LIMIT")


if __name__ == "__main__":
    unittest.main()
