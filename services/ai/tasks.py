"""Independent provider/model selection for each AI task."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import json
import os
import re
import threading
from types import MappingProxyType
from typing import Callable, Mapping

from services.ai.providers import (
    AIProvider, AIProviderDisabled, AIProviderError, AIProviderNotSentError,
    ProviderCapabilities, create_provider,
)
from services.ai.telemetry import fallback_attempt_context
from services.ai.structured_output import (
    ResultT, StructuredOutputError, output_schema_for, parse_structured_output,
)


class AITask(StrEnum):
    JOB_PARSING = "job_parsing"
    JOB_SCORING = "job_scoring"
    REQUIREMENT_EXTRACTION = "requirement_extraction"
    RESUME_TAILORING = "resume_tailoring"
    COVER_LETTERS = "cover_letters"
    FREE_FORM_ANSWERS = "free_form_answers"
    COMPANY_SUMMARIZATION = "company_summarization"
    SKILL_GAP_LEARNING_PLAN = "skill_gap_learning_plan"


AI_TASKS = tuple(task.value for task in AITask)
_FALLBACK_CAPABILITIES = MappingProxyType({
    "job_parsing": ("DETERMINISTIC", "Use normalized fields supplied by job-source parsers; do not invent missing fields."),
    "job_scoring": ("DETERMINISTIC", "Rule-based, explainable match scores and filters remain available."),
    "requirement_extraction": ("DETERMINISTIC", "Use explicit posting requirements; keep unrecognized qualifications unknown."),
    "resume_tailoring": ("DETERMINISTIC", "Select and reorder approved career facts with safe templates; do not add or rephrase claims."),
    "cover_letters": ("DETERMINISTIC", "Build a factual cover letter from the approved profile and job fields."),
    "free_form_answers": ("UNAVAILABLE", "No new answer is generated; review and reuse only explicitly approved saved answers."),
    "company_summarization": ("UNAVAILABLE", "No company summary is generated; source-grounded company facts remain available."),
    "skill_gap_learning_plan": ("DETERMINISTIC", "The existing deterministic skill-gap heatmap remains available when learning-plan AI is disabled or unavailable."),
})
if set(_FALLBACK_CAPABILITIES) != set(AI_TASKS):
    raise RuntimeError("AI_TASK_FALLBACK_POLICY_INCOMPLETE")
_SAFE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_SAFE_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_SECRET_PREFIXES = ("sk-", "sk_", "ghp_", "gho_", "hf_")
_FALLBACK_ELIGIBLE_CODES = frozenset({
    "AI_PROVIDER_CONCURRENCY_LIMIT",
    "AI_PROVIDER_RATE_LIMIT",
    "AI_PROVIDER_TIMEOUT",
    "AI_PROVIDER_UNAVAILABLE",
})
_MAX_FALLBACK_ATTEMPTS = 4
FALLBACK_CHAINS_ENV = "MJOBS_AI_FALLBACK_CHAINS"


@dataclass(frozen=True)
class TaskModelSelection:
    """Non-secret provider/model identifiers for one AI task."""

    provider: str = "disabled"
    model: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or not _SAFE_NAME.fullmatch(self.provider):
            raise ValueError("AI_PROVIDER_NAME_INVALID")
        if self.model is None:
            if self.provider != "disabled":
                raise ValueError("AI_MODEL_ID_REQUIRED")
            return
        if (self.provider == "disabled" or not isinstance(self.model, str)
                or not _SAFE_MODEL.fullmatch(self.model)
                or self.model.casefold().startswith(_SECRET_PREFIXES)):
            raise ValueError("AI_MODEL_ID_INVALID")

    def to_dict(self) -> dict[str, str | None]:
        return {"provider": self.provider, "model": self.model}


@dataclass(frozen=True)
class AITaskConfiguration:
    """Immutable complete mapping; omitted tasks remain explicitly disabled."""

    _selections: Mapping[str, TaskModelSelection]

    def __post_init__(self) -> None:
        if (not isinstance(self._selections, Mapping)
                or set(self._selections) != set(AI_TASKS)
                or any(not isinstance(value, TaskModelSelection)
                       for value in self._selections.values())):
            raise ValueError("AI_TASK_CONFIG_INVALID")
        object.__setattr__(self, "_selections", MappingProxyType(dict(self._selections)))

    @classmethod
    def default(cls) -> "AITaskConfiguration":
        return cls.from_mapping({})

    @classmethod
    def from_mapping(cls, configured: Mapping[str, object]) -> "AITaskConfiguration":
        if not isinstance(configured, Mapping):
            raise ValueError("AI_TASK_CONFIG_INVALID")
        unknown = set(configured) - set(AI_TASKS)
        if unknown:
            raise ValueError("AI_TASK_UNSUPPORTED")

        selections = {task: TaskModelSelection() for task in AI_TASKS}
        for task, value in configured.items():
            if not isinstance(value, Mapping) or set(value) - {"provider", "model"}:
                raise ValueError("AI_TASK_CONFIG_INVALID")
            try:
                selections[task] = TaskModelSelection(
                    provider=value.get("provider", "disabled"),
                    model=value.get("model"),
                )
            except (TypeError, ValueError) as error:
                raise ValueError(str(error)) from None
        return cls(MappingProxyType(selections))

    @property
    def tasks(self) -> tuple[str, ...]:
        return AI_TASKS

    def for_task(self, task: str | AITask) -> TaskModelSelection:
        if not isinstance(task, str) or task not in self._selections:
            raise ValueError("AI_TASK_UNSUPPORTED")
        return self._selections[task]

    def to_dict(self) -> dict[str, dict[str, str | None]]:
        return {task: selection.to_dict() for task, selection in self._selections.items()}

    def with_update(self, updates: Mapping[str, Mapping[str, object]]) -> "AITaskConfiguration":
        if not isinstance(updates, Mapping):
            raise ValueError("AI_TASK_CONFIG_INVALID")
        current = self.to_dict()
        for task, value in updates.items():
            if task not in AI_TASKS:
                raise ValueError("AI_TASK_UNSUPPORTED")
            if not isinstance(value, Mapping):
                raise ValueError("AI_TASK_CONFIG_INVALID")
            current[task] = dict(value)
        return self.from_mapping(current)


def fallback_capabilities() -> dict[str, dict[str, str]]:
    """Return explicit no-provider behavior for every configured AI task."""
    return {
        task: {"mode": mode, "description": description}
        for task, (mode, description) in _FALLBACK_CAPABILITIES.items()
    }


class AITaskRouter:
    """Pass each task's model choice to its selected, explicitly supported provider."""

    def __init__(self, configuration: AITaskConfiguration | None = None,
                 provider_factory: Callable[[str], AIProvider] = create_provider,
                 fallback_chains: Mapping[str, object] | None = None) -> None:
        self.configuration = configuration or AITaskConfiguration.default()
        self.provider_factory = provider_factory
        if fallback_chains is None:
            self.fallback_chains = load_fallback_chains_from_env(self.configuration)
        else:
            self.fallback_chains = self._validated_fallback_chains(
                fallback_chains, self.configuration
            )

    @staticmethod
    def _coerce_selection(value: object) -> TaskModelSelection:
        if isinstance(value, TaskModelSelection):
            selection = value
        elif isinstance(value, Mapping):
            if set(value) - {"provider", "model"}:
                raise ValueError("AI_TASK_CONFIG_INVALID")
            selection = TaskModelSelection(
                provider=value.get("provider", "disabled"),
                model=value.get("model"),
            )
        else:
            raise ValueError("AI_TASK_CONFIG_INVALID")
        if selection.provider == "disabled":
            raise ValueError("AI_TASK_CONFIG_INVALID")
        return selection

    @classmethod
    def _validated_fallback_chains(
        cls, chains: Mapping[str, object], configuration: AITaskConfiguration
    ) -> dict[str, tuple[TaskModelSelection, ...]]:
        if not isinstance(chains, Mapping):
            raise ValueError("AI_TASK_CONFIG_INVALID")
        result: dict[str, tuple[TaskModelSelection, ...]] = {}
        for task, raw_chain in chains.items():
            if not isinstance(task, str) or task not in AI_TASKS:
                raise ValueError("AI_TASK_UNSUPPORTED")
            if (isinstance(raw_chain, (str, bytes, Mapping))
                    or not isinstance(raw_chain, (list, tuple))
                    or len(raw_chain) > _MAX_FALLBACK_ATTEMPTS):
                raise ValueError("AI_TASK_CONFIG_INVALID")
            primary = configuration.for_task(task)
            if primary.provider == "disabled":
                raise ValueError("AI_TASK_CONFIG_INVALID")
            seen = {(primary.provider, primary.model)}
            selections: list[TaskModelSelection] = []
            for value in raw_chain:
                selection = cls._coerce_selection(value)
                key = (selection.provider, selection.model)
                if key in seen:
                    raise ValueError("AI_TASK_CONFIG_INVALID")
                seen.add(key)
                selections.append(selection)
            result[task] = tuple(selections)
        return result

    def selections_for_task(self, task: str | AITask) -> tuple[TaskModelSelection, ...]:
        primary = self.configuration.for_task(task)
        return (primary, *self.fallback_chains.get(str(task), ()))

    def get_task_summary(self) -> dict[str, dict[str, object]]:
        fallbacks = fallback_capabilities()
        return {
            task: {
                "task": task,
                "provider": self.configuration.for_task(task).provider,
                "model": self.configuration.for_task(task).model,
                "provider_fallback_chain": [
                    selection.to_dict()
                    for selection in self.fallback_chains.get(task, ())
                ],
                "fallback_mode": fallbacks[task]["mode"],
                "fallback_description": fallbacks[task]["description"],
            }
            for task in AI_TASKS
        }

    def generate(self, *, task: str | AITask, prompt: str, timeout_seconds: float) -> str:
        selections = self.selections_for_task(task)
        if selections[0].provider == "disabled":
            raise AIProviderDisabled()
        previous_code = None
        for index, selection in enumerate(selections):
            provider = self.provider_factory(selection.provider)
            request = dict(
                task=str(task), model=selection.model, prompt=prompt,
                timeout_seconds=timeout_seconds,
            )
            try:
                if index == 0:
                    return provider.generate(**request)
                reason = f"FALLBACK_{previous_code}" if previous_code else "FALLBACK"
                with fallback_attempt_context(reason):
                    return provider.generate(**request)
            except AIProviderNotSentError as error:
                if (error.code in _FALLBACK_ELIGIBLE_CODES
                        and index + 1 < len(selections)):
                    previous_code = error.code
                    continue
                raise

    def generate_structured(self, *, task: str | AITask, prompt: str,
                            timeout_seconds: float,
                            result_model: type[ResultT],
                            cancellation_event: threading.Event | None = None) -> ResultT:
        """Request a declared JSON schema and validate the untrusted response."""

        schema = output_schema_for(result_model)
        selections = self.selections_for_task(task)
        if selections[0].provider == "disabled":
            raise AIProviderDisabled()
        previous_code = None
        for index, selection in enumerate(selections):
            try:
                provider = self.provider_factory(selection.provider)
            except ValueError as error:
                if str(error) == "AI_PROVIDER_UNSUPPORTED":
                    raise
                raise StructuredOutputError("AI_STRUCTURED_PROVIDER_FAILED") from None
            except Exception:
                raise StructuredOutputError("AI_STRUCTURED_PROVIDER_FAILED") from None
            try:
                capabilities = getattr(provider, "capabilities", None)
            except Exception:
                raise StructuredOutputError("AI_STRUCTURED_OUTPUT_UNSUPPORTED") from None
            if (not isinstance(capabilities, ProviderCapabilities)
                    or capabilities.structured_output is not True):
                raise StructuredOutputError("AI_STRUCTURED_OUTPUT_UNSUPPORTED")
            try:
                request = dict(
                    task=str(task), model=selection.model, prompt=prompt,
                    timeout_seconds=timeout_seconds, response_schema=schema,
                )
                if cancellation_event is not None:
                    request["cancellation_event"] = cancellation_event
                if index == 0:
                    raw = provider.generate(**request)
                else:
                    reason = f"FALLBACK_{previous_code}" if previous_code else "FALLBACK"
                    with fallback_attempt_context(reason):
                        raw = provider.generate(**request)
            except AIProviderError as error:
                if (isinstance(error, AIProviderNotSentError)
                        and error.code in _FALLBACK_ELIGIBLE_CODES
                        and index + 1 < len(selections)):
                    previous_code = error.code
                    continue
                if isinstance(error, AIProviderNotSentError) or error.code in (
                        "AI_PROVIDER_TIMEOUT", "AI_PROVIDER_CANCELLED"):
                    raise
                raise StructuredOutputError("AI_STRUCTURED_PROVIDER_FAILED") from None
            except Exception:
                raise StructuredOutputError("AI_STRUCTURED_PROVIDER_FAILED") from None
            return parse_structured_output(raw, result_model)
        raise StructuredOutputError("AI_STRUCTURED_PROVIDER_FAILED")


def load_fallback_chains_from_env(
    configuration: AITaskConfiguration,
    env: Mapping[str, str] | None = None,
) -> dict[str, tuple[TaskModelSelection, ...]]:
    """Parse optional MJOBS_AI_FALLBACK_CHAINS without enabling disabled tasks."""
    source = os.environ if env is None else env
    raw = source.get(FALLBACK_CHAINS_ENV)
    if raw is None or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("AI_TASK_CONFIG_INVALID") from None
    if not isinstance(parsed, Mapping):
        raise ValueError("AI_TASK_CONFIG_INVALID")
    result: dict[str, tuple[TaskModelSelection, ...]] = {}
    for task, raw_chain in parsed.items():
        if not isinstance(task, str) or task not in AI_TASKS:
            raise ValueError("AI_TASK_UNSUPPORTED")
        if (isinstance(raw_chain, (str, bytes, Mapping))
                or not isinstance(raw_chain, (list, tuple))
                or len(raw_chain) > _MAX_FALLBACK_ATTEMPTS):
            raise ValueError("AI_TASK_CONFIG_INVALID")
        primary = configuration.for_task(task)
        seen: set[tuple[str, str | None]] = (
            set() if primary.provider == "disabled" else {(primary.provider, primary.model)}
        )
        selections: list[TaskModelSelection] = []
        for value in raw_chain:
            selection = AITaskRouter._coerce_selection(value)
            key = (selection.provider, selection.model)
            if key in seen:
                raise ValueError("AI_TASK_CONFIG_INVALID")
            seen.add(key)
            selections.append(selection)
        if primary.provider != "disabled" and selections:
            result[task] = tuple(selections)
    return result


__all__ = ["AI_TASKS", "AITask", "AITaskConfiguration", "AITaskRouter",
           "FALLBACK_CHAINS_ENV", "TaskModelSelection", "fallback_capabilities",
           "load_fallback_chains_from_env"]
