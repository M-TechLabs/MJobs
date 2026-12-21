"""Provider-neutral contracts and safe provider selection."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Mapping, NoReturn, Protocol


@dataclass(frozen=True)
class ProviderCapabilities:
    """Explicit operations a provider supports; all default to unsupported."""

    text_generation: bool = False
    structured_output: bool = False
    streaming: bool = False


class AIProvider(Protocol):
    """Small provider contract shared by matching and document services."""

    name: str
    capabilities: ProviderCapabilities

    def generate(self, *, task: str, model: str | None = None, prompt: str,
                 timeout_seconds: float,
                 response_schema: Mapping[str, object] | None = None,
                 cancellation_event: threading.Event | None = None) -> str: ...


class AIProviderDisabled(RuntimeError):
    """Raised when code requests generation from the explicitly disabled provider."""

    code = "AI_PROVIDER_DISABLED"

    def __init__(self) -> None:
        # Deliberately omit task, prompt, and provider configuration from the error.
        super().__init__(self.code)


class AIProviderError(RuntimeError):
    """Safe provider failure containing only a stable result code."""

    _CODES = {
        "AI_PROVIDER_CONFIGURATION_INVALID",
        "AI_PROVIDER_CANCELLED",
        "AI_PROVIDER_REQUEST_INVALID",
        "AI_PROVIDER_RESPONSE_INVALID",
        "AI_PROVIDER_RESPONSE_TOO_LARGE",
        "AI_PROVIDER_TIMEOUT",
        "AI_PROVIDER_UNAVAILABLE",
        "AI_PROVIDER_HTTP_ERROR",
        "AI_PROVIDER_BUDGET_EXCEEDED",
        "AI_PROVIDER_CONCURRENCY_LIMIT",
        "AI_PROVIDER_RATE_LIMIT",
    }

    def __init__(self, code: str) -> None:
        self.code = code if code in self._CODES else "AI_PROVIDER_RESPONSE_INVALID"
        super().__init__(self.code)


class AIProviderNotSentError(AIProviderError):
    """Typed proof that a provider adapter failed before entering transport."""

    request_sent = False


def _check_provider_cancellation(cancellation_event: threading.Event | None) -> None:
    """Check a caller-owned observer without exposing its implementation details."""
    if cancellation_event is None:
        return
    try:
        cancelled = bool(cancellation_event.is_set())
    except Exception:
        raise AIProviderError("AI_PROVIDER_UNAVAILABLE") from None
    if cancelled:
        raise AIProviderError("AI_PROVIDER_CANCELLED")


class DisabledAIProvider:
    """No-op provider that declares no capabilities and never performs I/O."""

    name = "disabled"
    capabilities = ProviderCapabilities()

    def generate(self, *, task: str, model: str | None = None, prompt: str,
                 timeout_seconds: float,
                 response_schema: Mapping[str, object] | None = None,
                 cancellation_event: threading.Event | None = None) -> NoReturn:
        raise AIProviderDisabled()


SUPPORTED_PROVIDER_NAMES = (
    "disabled", "ollama", "openai", "openai-compatible", "local", "azure-openai", "azure",
)


def create_provider(name: str) -> AIProvider:
    """Return only explicitly declared providers; reject unknown values safely."""

    # Configuration can come from user edited settings. Validate its type before
    # membership checks so malformed containers or objects cannot leak incidental
    # TypeError/ValueError details through the provider-selection boundary.
    if not isinstance(name, str) or name not in SUPPORTED_PROVIDER_NAMES:
        raise ValueError("AI_PROVIDER_UNSUPPORTED")
    if name == "disabled":
        return DisabledAIProvider()
    if name == "ollama":
        return OllamaProvider.from_environment()
    if name == "openai":
        return OpenAIProvider.from_environment()
    if name == "openai-compatible":
        return OpenAICompatibleProvider.from_environment()
    if name == "local":
        return LocalEndpointProvider.from_environment()
    if name in ("azure-openai", "azure"):
        return AzureOpenAIProvider.from_environment()
    raise ValueError("AI_PROVIDER_UNSUPPORTED")


from services.ai.providers.azure_openai import AzureOpenAIProvider
from services.ai.providers.local_endpoint import LocalEndpointProvider
from services.ai.providers.ollama import OllamaProvider
from services.ai.providers.openai import OpenAIProvider
from services.ai.providers.openai_compatible import OpenAICompatibleProvider


__all__ = [
    "AIProvider",
    "AIProviderDisabled",
    "AIProviderError",
    "AIProviderNotSentError",
    "AzureOpenAIProvider",
    "DisabledAIProvider",
    "LocalEndpointProvider",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "OpenAIProvider",
    "ProviderCapabilities",
    "SUPPORTED_PROVIDER_NAMES",
    "create_provider",
]
