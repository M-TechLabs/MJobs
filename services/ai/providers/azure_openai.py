"""Azure OpenAI provider with deployment-aware routing, api-version handling, and telemetry."""

from __future__ import annotations

import json
from math import isfinite
import os
import re
import threading
import time
from typing import Callable, Mapping

import httpx

from services.ai.providers import AIProviderError, AIProviderNotSentError, ProviderCapabilities, _check_provider_cancellation
from services.ai.telemetry import (
    AIAdmissionCancelledError, AIBudgetExceededError, AIConcurrencyLimitError,
    AIRequestRateLimitError,
    estimate_attempt_liability_usd,
    get_default_telemetry_engine,
)
from services.ai.providers.endpoint_security import secure_base_url
from services.ai.providers.transport import request_guard


DEFAULT_AZURE_API_VERSION = "2024-02-15-preview"
DEFAULT_AZURE_BASE_URL = "https://example-resource.openai.azure.com"
MAX_PROMPT_CHARACTERS = 200_000
MAX_SCHEMA_BYTES = 256_000
MAX_REQUEST_BYTES = 512_000
MAX_RESPONSE_BYTES = 2_000_000
MAX_TIMEOUT_SECONDS = 300
MAX_OUTPUT_TOKENS = 4096
_TASK = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")


def _sanitize_azure_base_url(value: object) -> str:
    """Require HTTPS for remote providers; allow literal loopback HTTP."""
    return secure_base_url(value)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


class AzureOpenAIProvider:
    """Safe, bounded provider for Azure OpenAI service deployments."""

    name = "azure-openai"
    capabilities = ProviderCapabilities(text_generation=True, structured_output=True, streaming=False)

    def __init__(
        self,
        base_url: str = DEFAULT_AZURE_BASE_URL,
        api_key: str | None = None,
        api_version: str = DEFAULT_AZURE_API_VERSION,
        client_factory: Callable[..., httpx.Client] = httpx.Client,
    ) -> None:
        self.base_url = _sanitize_azure_base_url(base_url)
        self.api_version = api_version.strip() if isinstance(api_version, str) and api_version.strip() else DEFAULT_AZURE_API_VERSION
        self._api_key = api_key if isinstance(api_key, str) and api_key.strip() else None
        self._client_factory = client_factory

    @classmethod
    def from_environment(cls) -> "AzureOpenAIProvider":
        url = os.environ.get("AZURE_OPENAI_ENDPOINT") or os.environ.get("MJOBS_AZURE_OPENAI_BASE_URL") or DEFAULT_AZURE_BASE_URL
        key = os.environ.get("AZURE_OPENAI_API_KEY") or os.environ.get("MJOBS_AZURE_OPENAI_API_KEY")
        version = os.environ.get("AZURE_OPENAI_API_VERSION") or DEFAULT_AZURE_API_VERSION
        return cls(base_url=url, api_key=key, api_version=version)

    def get_deployment_endpoint(self, deployment: str) -> str:
        """Construct deployment-specific chat completions endpoint with api-version query."""
        clean_deployment = deployment.strip()
        return f"{self.base_url}/openai/deployments/{clean_deployment}/chat/completions?api-version={self.api_version}"

    def generate(
        self,
        *,
        task: str,
        model: str | None = None,
        prompt: str,
        timeout_seconds: float,
        response_schema: Mapping[str, object] | None = None,
        cancellation_event: threading.Event | None = None,
    ) -> str:
        if (
            not isinstance(task, str)
            or not _TASK.fullmatch(task)
            or not isinstance(model, str)
            or not _MODEL.fullmatch(model)
            or not isinstance(prompt, str)
            or not prompt.strip()
            or len(prompt) > MAX_PROMPT_CHARACTERS
            or type(timeout_seconds) not in (int, float)
            or not 0 < timeout_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise AIProviderError("AI_PROVIDER_REQUEST_INVALID")

        endpoint = self.get_deployment_endpoint(model)

        payload: dict[str, object] = {
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "max_tokens": MAX_OUTPUT_TOKENS,
        }

        if response_schema is not None:
            if not isinstance(response_schema, Mapping):
                raise AIProviderError("AI_PROVIDER_REQUEST_INVALID")
            try:
                schema = dict(response_schema)
                encoded_schema = json.dumps(
                    schema,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            except (TypeError, ValueError, RecursionError):
                raise AIProviderError("AI_PROVIDER_REQUEST_INVALID") from None
            if len(encoded_schema) > MAX_SCHEMA_BYTES:
                raise AIProviderError("AI_PROVIDER_REQUEST_INVALID")
            payload["response_format"] = {"type": "json_object"}

        try:
            encoded_request = json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise AIProviderError("AI_PROVIDER_REQUEST_INVALID") from None

        if len(encoded_request) > MAX_REQUEST_BYTES:
            raise AIProviderError("AI_PROVIDER_REQUEST_INVALID")

        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["api-key"] = self._api_key

        start_time = time.monotonic()
        deadline = start_time + float(timeout_seconds)
        engine = get_default_telemetry_engine()
        request_sent = False
        prompt_tokens = None
        completion_tokens = None
        billed_cost_usd = None
        provider_request_id = None
        recorded = False

        def record_attempt(status, error_code=None):
            nonlocal recorded
            if recorded:
                return
            # A telemetry sink can fail after writing; retrying could double count.
            recorded = True
            try:
                engine.record_attempt(
                    task=task, provider=self.name, model=model,
                    latency_ms=(time.monotonic() - start_time) * 1000,
                    status=status, error_code=error_code,
                    request_sent=request_sent,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    billed_cost_usd=billed_cost_usd,
                    provider_request_id=provider_request_id,
                )
            except Exception:
                pass  # Telemetry failure must not expose or replace inference results.

        try:
            _check_provider_cancellation(cancellation_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AIProviderError("AI_PROVIDER_TIMEOUT")
            with engine.acquire_slot(
                self.name, task, timeout_seconds=remaining,
                cancellation_event=cancellation_event,
                liability_usd=estimate_attempt_liability_usd(
                    model, prompt, provider=self.name, max_output_tokens=MAX_OUTPUT_TOKENS
                ),
            ):
                try:
                    try:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise AIProviderError("AI_PROVIDER_TIMEOUT")
                        client = self._client_factory(
                            trust_env=False,
                            timeout=httpx.Timeout(remaining),
                        )
                        with client, request_guard(client, deadline=deadline,
                                                   cancellation_event=cancellation_event) as guard:
                            guard.check()
                            # This marks transport dispatch, not proof of remote receipt.
                            engine.mark_request_sent()
                            request_sent = True
                            with client.stream("POST", endpoint, json=payload, headers=headers,
                                               follow_redirects=False, extensions={"trace": guard.trace}) as response:
                                guard.bind_response(response)
                                # The guard latches the first interruption and owns
                                # socket cleanup; later observer polls cannot replace it.
                                guard.check()
                                if not 200 <= response.status_code < 300:
                                    raise AIProviderError("AI_PROVIDER_HTTP_ERROR")
                                body = bytearray()
                                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                                    guard.check()
                                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                                        raise AIProviderError("AI_PROVIDER_RESPONSE_TOO_LARGE")
                                    body.extend(chunk)
                                guard.check()
                    except AIProviderError:
                        raise
                    except httpx.TimeoutException:
                        _check_provider_cancellation(cancellation_event)
                        raise AIProviderError("AI_PROVIDER_TIMEOUT") from None
                    except httpx.TransportError:
                        _check_provider_cancellation(cancellation_event)
                        raise AIProviderError("AI_PROVIDER_UNAVAILABLE") from None
                    except Exception:
                        _check_provider_cancellation(cancellation_event)
                        raise AIProviderError("AI_PROVIDER_UNAVAILABLE") from None

                    _check_provider_cancellation(cancellation_event)
                    try:
                        envelope = json.loads(
                            body.decode("utf-8"),
                            object_pairs_hook=_unique_object,
                            parse_constant=_reject_constant,
                        )
                        if not isinstance(envelope, dict):
                            raise ValueError("response must be a JSON object")
                        envelope_id = envelope.get("id")
                        if isinstance(envelope_id, str):
                            provider_request_id = envelope_id

                        # Usage is independently valid even when generated content is not.
                        usage = envelope.get("usage")
                        if isinstance(usage, dict):
                            p_tok = usage.get("prompt_tokens")
                            c_tok = usage.get("completion_tokens")
                            if type(p_tok) is int and p_tok >= 0:
                                prompt_tokens = p_tok
                            if type(c_tok) is int and c_tok >= 0:
                                completion_tokens = c_tok
                            cost_value = usage.get("cost")
                            if (type(cost_value) in (int, float)
                                    and isfinite(float(cost_value))
                                    and 0 <= float(cost_value) <= 1_000_000):
                                billed_cost_usd = float(cost_value)

                        choices = envelope.get("choices")
                        if not isinstance(choices, list) or len(choices) == 0:
                            raise ValueError("missing choices in response")
                        first_choice = choices[0]
                        if not isinstance(first_choice, dict):
                            raise ValueError("choice must be an object")
                        message = first_choice.get("message")
                        if not isinstance(message, dict):
                            raise ValueError("choice message must be an object")
                        content = message.get("content")
                        if not isinstance(content, str) or not content.strip():
                            raise ValueError("message content must be a non-empty string")
                    except Exception:
                        raise AIProviderError("AI_PROVIDER_RESPONSE_INVALID") from None

                    record_attempt("SUCCESS")
                    return content.strip()
                except Exception as error:
                    code = (
                        error.code if isinstance(error, AIProviderError)
                        else "AI_PROVIDER_RATE_LIMIT" if isinstance(error, AIRequestRateLimitError)
                        else "AI_PROVIDER_UNAVAILABLE"
                    )
                    # Settle known usage while the slot is held, before another call can
                    # pass the budget check. The outer handler will not record it twice.
                    record_attempt("FAILED", code)
                    raise AIProviderError(code) from None
        except Exception as error:
            if isinstance(error, AIBudgetExceededError):
                code, status = "AI_PROVIDER_BUDGET_EXCEEDED", "BUDGET_STOP"
            elif isinstance(error, AIConcurrencyLimitError):
                code, status = "AI_PROVIDER_CONCURRENCY_LIMIT", "RATE_LIMITED"
            elif isinstance(error, AIRequestRateLimitError):
                code, status = "AI_PROVIDER_RATE_LIMIT", "RATE_LIMITED"
            elif isinstance(error, AIAdmissionCancelledError):
                code, status = "AI_PROVIDER_CANCELLED", "FAILED"
            elif isinstance(error, AIProviderError):
                code, status = error.code, "FAILED"
            else:
                code, status = "AI_PROVIDER_UNAVAILABLE", "FAILED"
            record_attempt(status, code)
            if not request_sent:
                raise AIProviderNotSentError(code) from None
            raise AIProviderError(code) from None


__all__ = ["AzureOpenAIProvider"]
