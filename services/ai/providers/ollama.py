"""Loopback-only Ollama provider with bounded, sanitized HTTP behavior."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
from typing import Callable, Mapping
from urllib.parse import urlsplit

import httpx

from services.ai.providers import AIProviderError, AIProviderNotSentError, ProviderCapabilities, _check_provider_cancellation
from services.ai.telemetry import (
    AIAdmissionCancelledError, AIBudgetExceededError, AIConcurrencyLimitError,
    AIRequestRateLimitError, get_default_telemetry_engine,
)
from services.ai.providers.transport import request_guard


DEFAULT_BASE_URL = "http://127.0.0.1:11434"
MAX_PROMPT_CHARACTERS = 200_000
MAX_SCHEMA_BYTES = 256_000
MAX_REQUEST_BYTES = 512_000
MAX_RESPONSE_BYTES = 2_000_000
MAX_TIMEOUT_SECONDS = 300
_TASK = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")


def _base_origin(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        raise AIProviderError("AI_PROVIDER_CONFIGURATION_INVALID")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        address = ipaddress.ip_address(host) if host is not None else None
    except (ValueError, TypeError):
        raise AIProviderError("AI_PROVIDER_CONFIGURATION_INVALID") from None
    if (parsed.scheme != "http" or address is None or not address.is_loopback
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise AIProviderError("AI_PROVIDER_CONFIGURATION_INVALID")
    if port is not None and not 1 <= port <= 65535:
        raise AIProviderError("AI_PROVIDER_CONFIGURATION_INVALID")
    return f"http://{parsed.netloc}"


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


class OllamaProvider:
    """Use only an explicitly loopback IP endpoint; never consult proxy env vars."""

    name = "ollama"
    capabilities = ProviderCapabilities(text_generation=True, structured_output=True)

    def __init__(self, base_url: str = DEFAULT_BASE_URL,
                 client_factory: Callable[..., httpx.Client] = httpx.Client) -> None:
        self.base_url = _base_origin(base_url)
        self.endpoint = f"{self.base_url}/api/generate"
        self._client_factory = client_factory

    @classmethod
    def from_environment(cls) -> "OllamaProvider":
        return cls(os.environ.get("MJOBS_OLLAMA_BASE_URL", DEFAULT_BASE_URL))

    def generate(self, *, task: str, model: str | None = None, prompt: str,
                 timeout_seconds: float,
                 response_schema: Mapping[str, object] | None = None,
                 cancellation_event: threading.Event | None = None) -> str:
        if (not isinstance(task, str) or not _TASK.fullmatch(task)
                or not isinstance(model, str) or not _MODEL.fullmatch(model)
                or not isinstance(prompt, str) or not prompt.strip()
                or len(prompt) > MAX_PROMPT_CHARACTERS
                or type(timeout_seconds) not in (int, float)
                or not 0 < timeout_seconds <= MAX_TIMEOUT_SECONDS):
            raise AIProviderError("AI_PROVIDER_REQUEST_INVALID")

        payload: dict[str, object] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
        }
        if response_schema is not None:
            if not isinstance(response_schema, Mapping):
                raise AIProviderError("AI_PROVIDER_REQUEST_INVALID")
            try:
                schema = dict(response_schema)
                encoded_schema = json.dumps(
                    schema, ensure_ascii=False, allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            except (TypeError, ValueError, RecursionError):
                raise AIProviderError("AI_PROVIDER_REQUEST_INVALID") from None
            if len(encoded_schema) > MAX_SCHEMA_BYTES:
                raise AIProviderError("AI_PROVIDER_REQUEST_INVALID")
            payload["format"] = schema

        try:
            encoded_request = json.dumps(
                payload, ensure_ascii=False, allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise AIProviderError("AI_PROVIDER_REQUEST_INVALID") from None
        if len(encoded_request) > MAX_REQUEST_BYTES:
            raise AIProviderError("AI_PROVIDER_REQUEST_INVALID")

        if cancellation_event is not None and cancellation_event.is_set():
            raise AIProviderError("AI_PROVIDER_CANCELLED")

        start_time = time.monotonic()
        deadline = start_time + float(timeout_seconds)
        engine = get_default_telemetry_engine()
        request_sent = False
        prompt_tokens = None
        completion_tokens = None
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
                )
            except Exception:
                pass  # Telemetry must not expose or replace inference results.

        try:
            _check_provider_cancellation(cancellation_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AIProviderError("AI_PROVIDER_TIMEOUT")
            with engine.acquire_slot(
                self.name, task, timeout_seconds=remaining,
                cancellation_event=cancellation_event,
            ):
                try:
                    try:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise AIProviderError("AI_PROVIDER_TIMEOUT")
                        client = self._client_factory(
                            trust_env=False, timeout=httpx.Timeout(remaining),
                        )
                        with client, request_guard(
                            client, deadline=deadline, cancellation_event=cancellation_event,
                        ) as guard:
                            guard.check()
                            # This records dispatch, not proof of remote receipt.
                            engine.mark_request_sent()
                            request_sent = True
                            with client.stream(
                                "POST", self.endpoint, json=payload,
                                extensions={"trace": guard.trace},
                            ) as response:
                                guard.bind_response(response)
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
                            body.decode("utf-8"), object_pairs_hook=_unique_object,
                            parse_constant=_reject_constant,
                        )
                        if not isinstance(envelope, dict):
                            raise ValueError("response must be an object")
                        # Ollama reports these counts in /api/generate; invalid values stay unknown.
                        p_count = envelope.get("prompt_eval_count")
                        e_count = envelope.get("eval_count")
                        if type(p_count) is int and p_count >= 0:
                            prompt_tokens = p_count
                        if type(e_count) is int and e_count >= 0:
                            completion_tokens = e_count
                        if (type(envelope.get("done")) is not bool
                                or envelope["done"] is not True
                                or not isinstance(envelope.get("response"), str)
                                or not envelope["response"].strip()):
                            raise ValueError("invalid provider response")
                    except Exception:
                        raise AIProviderError("AI_PROVIDER_RESPONSE_INVALID") from None

                    record_attempt("SUCCESS")
                    return envelope["response"]
                except Exception as error:
                    code = (
                        error.code if isinstance(error, AIProviderError)
                        else "AI_PROVIDER_RATE_LIMIT" if isinstance(error, AIRequestRateLimitError)
                        else "AI_PROVIDER_UNAVAILABLE"
                    )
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


__all__ = ["OllamaProvider"]
