"""Deterministic provider contracts and safe diagnostics for issues 340-342."""

from __future__ import annotations

import unittest

import httpx

from services.ai.providers import (
    AIProviderError,
    AzureOpenAIProvider,
    OpenAICompatibleProvider,
    OpenAIProvider,
    ProviderCapabilities,
)


class AIProviderChildContractTests(unittest.TestCase):
    def test_each_remote_provider_declares_only_its_supported_capabilities(self):
        expected = ProviderCapabilities(
            text_generation=True,
            structured_output=True,
            streaming=False,
        )

        for provider_type, name in (
            (OpenAICompatibleProvider, "openai-compatible"),
            (OpenAIProvider, "openai"),
            (AzureOpenAIProvider, "azure-openai"),
        ):
            with self.subTest(provider=name):
                provider = provider_type(
                    base_url="https://fixture.example/v1" if provider_type is not AzureOpenAIProvider
                    else "https://fixture-resource.example",
                    api_key="benign-api-key-marker",
                )
                self.assertEqual(provider.name, name)
                self.assertEqual(provider.capabilities, expected)

    def test_mocked_transport_errors_project_to_fixed_sanitized_diagnostic(self):
        markers = (
            "benign-api-key-marker",
            "benign-prompt-marker",
            "benign-upstream-detail-marker",
        )

        def client_factory(**kwargs):
            def handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(502, text=" ".join(markers))

            return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

        for provider_type, name in (
            (OpenAICompatibleProvider, "openai-compatible"),
            (OpenAIProvider, "openai"),
            (AzureOpenAIProvider, "azure-openai"),
        ):
            with self.subTest(provider=name):
                provider = provider_type(
                    base_url="https://fixture.example/v1" if provider_type is not AzureOpenAIProvider
                    else "https://fixture-resource.example",
                    api_key=markers[0],
                    client_factory=client_factory,
                )
                with self.assertRaises(AIProviderError) as raised:
                    provider.generate(
                        task="job_scoring",
                        model="fixture-deployment",
                        prompt=markers[1],
                        timeout_seconds=1,
                    )

                self.assertEqual(raised.exception.code, "AI_PROVIDER_HTTP_ERROR")
                self.assertEqual(str(raised.exception), "AI_PROVIDER_HTTP_ERROR")
                for marker in markers:
                    self.assertNotIn(marker, str(raised.exception))

    def test_openai_http_error_does_not_echo_credentials_prompt_or_upstream_body(self):
        markers = (
            "openai-api-key-marker",
            "openai-prompt-marker",
            "openai-upstream-detail-marker",
        )

        def client_factory(**kwargs):
            def handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(502, text=" ".join(markers))

            return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

        provider = OpenAIProvider(
            api_key=markers[0],
            client_factory=client_factory,
        )
        with self.assertRaises(AIProviderError) as raised:
            provider.generate(
                task="job_scoring",
                model="fixture-model",
                prompt=markers[1],
                timeout_seconds=1,
            )

        self.assertEqual(raised.exception.code, "AI_PROVIDER_HTTP_ERROR")
        self.assertEqual(str(raised.exception), "AI_PROVIDER_HTTP_ERROR")
        for marker in markers:
            self.assertNotIn(marker, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
