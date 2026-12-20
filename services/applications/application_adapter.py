"""Typed application execution context for owned mock application paths.

This is an in-memory contract only. Applicant values and prepared document
metadata stay on the execution side of the boundary and are never serialized
by this module.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

from packages.domain.safety import Fact, Policy
from services.applications.form_analysis import count_page_selector


_ACCESS_BARRIER_SELECTORS = (
    '[data-intervention]', '[data-auth-required]', '[data-sitekey]',
    'iframe[src*="captcha" i]', 'iframe[src*="turnstile" i]',
    'iframe[src*="challenges.cloudflare.com" i]',
    '[class*="captcha" i]', '[id*="captcha" i]',
    '[class*="challenge" i]', '[id*="challenge" i]',
    '[data-cf-chl]',
)


def access_barrier_analysis(page: Any, *, check=None) -> dict[str, Any] | None:
    """Return a value-free intervention result when a recognized barrier exists."""
    for selector in _ACCESS_BARRIER_SELECTORS:
        if count_page_selector(page, selector, check=check):
            return {
                "status": "USER_INTERVENTION_REQUIRED",
                "reason": "ACCESS_BARRIER_DETECTED",
                "fields": [],
            }
    return None


@runtime_checkable
class ApplicationAdapter(Protocol):
    """The narrow adapter operations used by the controlled native flow."""

    provider: str

    def capabilities(self) -> dict[str, bool]: ...

    def analyze_page(self, page: Any, *, check=None) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class ContextBoundApplicationAdapter:
    """Bind an existing review-first provider adapter to one normalized run."""

    implementation: ApplicationAdapter = field(repr=False)
    context: "ApplicationContext" = field(repr=False)
    native_provider: str

    @property
    def provider(self) -> str:
        return self.implementation.provider

    def capabilities(self) -> dict[str, bool]:
        return self.implementation.capabilities()

    def analyze_page(self, page: Any, *, check=None) -> dict[str, Any]:
        route = self.context.route
        if (self.provider != self.native_provider
                or route.get("provider") != "mock-ats"
                or not isinstance(route.get("url"), str)
                or f"/ats/native/{self.native_provider}/" not in route["url"]
                or self.context.browser_profile.scope != "OPERATION_EPHEMERAL_FIXTURE"):
            raise ValueError("APPLICATION_ADAPTER_CONTEXT_MISMATCH")
        barrier = access_barrier_analysis(page, check=check)
        if barrier is not None:
            return barrier
        return self.implementation.analyze_page(page, check=check)


def bind_application_adapter(implementation: ApplicationAdapter, context: "ApplicationContext",
                             native_provider: str) -> ContextBoundApplicationAdapter:
    if (not isinstance(implementation, ApplicationAdapter)
            or not isinstance(context, ApplicationContext)
            or not isinstance(native_provider, str)):
        raise ValueError("APPLICATION_ADAPTER_BINDING_INVALID")
    return ContextBoundApplicationAdapter(implementation, context, native_provider)


@dataclass(frozen=True, slots=True)
class OperationEphemeralBrowserProfile:
    """Explicitly identify a fresh, cookie-free, one-operation browser context."""

    operation_id: str
    application_id: str
    scope: str = "OPERATION_EPHEMERAL_FIXTURE"

    def __post_init__(self) -> None:
        if not self.operation_id or not self.application_id:
            raise ValueError("APPLICATION_CONTEXT_BROWSER_BINDING_INVALID")
        if self.scope != "OPERATION_EPHEMERAL_FIXTURE":
            raise ValueError("APPLICATION_CONTEXT_BROWSER_SCOPE_INVALID")


@dataclass(frozen=True, slots=True)
class ConfiguredPrivateBrowserProfile:
    """Represent the existing pinned private profile selected by the mock flow."""

    operation_id: str
    application_id: str
    scope: str = "CONFIGURED_PRIVATE_PROFILE"

    def __post_init__(self) -> None:
        if not self.operation_id or not self.application_id:
            raise ValueError("APPLICATION_CONTEXT_BROWSER_BINDING_INVALID")
        if self.scope != "CONFIGURED_PRIVATE_PROFILE":
            raise ValueError("APPLICATION_CONTEXT_BROWSER_SCOPE_INVALID")


@dataclass(frozen=True, slots=True)
class CurrentAutomationPolicy:
    """Resolve only through the central policy at the existing authorization point."""

    submission_requested: bool
    authority: str = "CENTRAL_CONFIGURED_SUBMISSION_POLICY"

    def resolve_for_submission(self) -> Policy:
        if not self.submission_requested:
            raise ValueError("APPLICATION_CONTEXT_SUBMISSION_NOT_REQUESTED")
        from services.applications.configuration import configured_submission_policy

        policy = configured_submission_policy()
        if not isinstance(policy, Policy) or policy.external_submissions_enabled is not False:
            raise ValueError("APPLICATION_CONTEXT_POLICY_INVALID")
        return policy


@dataclass(frozen=True, slots=True)
class ApplicationContext:
    """Normalized inputs for one adapter execution; never persist this object."""

    profile: Mapping[str, Any] = field(repr=False)
    job: Mapping[str, Any] = field(repr=False)
    route: Mapping[str, Any] = field(repr=False)
    resume: Mapping[str, Any] = field(repr=False)
    cover_letter: Mapping[str, Any] = field(repr=False)
    answer_bank: Mapping[str, Fact] = field(repr=False)
    browser_profile: OperationEphemeralBrowserProfile | ConfiguredPrivateBrowserProfile
    automation_policy: CurrentAutomationPolicy

    def evidence_projection(self) -> dict[str, Any]:
        """Return identity and hashes only, suitable for a local fixture receipt."""
        return {
            "profile": {
                "id": self.profile["id"],
                "version": self.profile["version"],
                "sha256": _sha256(self.profile),
            },
            "job": {"id": self.job["id"]},
            "route": {
                "id": self.route["id"],
                "sha256": _sha256(self.route),
                "url_sha256": hashlib.sha256(self.route["url"].encode()).hexdigest(),
            },
            "resume": _document_projection(self.resume),
            "cover_letter": _document_projection(self.cover_letter),
            "answer_bank": {
                "slots": [
                    {"slot": slot, "answer_id": fact.id,
                     "text_sha256": hashlib.sha256(fact.text.encode()).hexdigest(),
                     "source_sha256": hashlib.sha256(fact.source.encode()).hexdigest(),
                     "verified": fact.verified, "user_approved": fact.user_approved,
                     "confidence": fact.confidence}
                    for slot, fact in sorted(self.answer_bank.items())
                ],
            },
            "browser_profile": {
                "scope": self.browser_profile.scope,
                "operation_id": self.browser_profile.operation_id,
                "application_id": self.browser_profile.application_id,
            },
            "automation_policy": {
                "authority": self.automation_policy.authority,
                "submission_requested": self.automation_policy.submission_requested,
                "external_submissions_enabled": False,
            },
        }


def normalize_application_context(*, application, operation_id, profile, job, route, documents,
                                  answer_bank, browser_profile, automation_policy) -> ApplicationContext:
    """Validate and normalize the eight already-authorized execution inputs."""
    if (not isinstance(application, Mapping) or not isinstance(profile, Mapping)
            or not isinstance(job, Mapping) or not isinstance(route, Mapping)
            or not isinstance(documents, (list, tuple))
            or not isinstance(answer_bank, Mapping)
            or not isinstance(browser_profile, (OperationEphemeralBrowserProfile,
                                                ConfiguredPrivateBrowserProfile))
            or not isinstance(automation_policy, CurrentAutomationPolicy)):
        raise ValueError("APPLICATION_CONTEXT_INVALID")
    if (application.get("target") != "MOCK"
            or profile.get("id") != application.get("profile_id")
            or profile.get("version") != application.get("profile_version")
            or job.get("id") != application.get("job_id")
            or route.get("id") != application.get("route_id")
            or route.get("job_id") != application.get("job_id")
            or browser_profile.application_id != application.get("id")
            or browser_profile.operation_id != operation_id):
        raise ValueError("APPLICATION_CONTEXT_BINDING_MISMATCH")
    by_kind = {row.get("kind"): row for row in documents if isinstance(row, Mapping)}
    if (len(by_kind) != 2 or set(by_kind) != {"resume", "cover-letter"}
            or any(row.get("application_id") != application.get("id")
                   or row.get("version") != application.get("document_version")
                   for row in by_kind.values())
            or any(not isinstance(value, Fact) or value.verified is not True
                   or value.user_approved is not True or value.confidence < 80
                   for value in answer_bank.values())):
        raise ValueError("APPLICATION_CONTEXT_MATERIALS_INVALID")
    return ApplicationContext(
        profile=dict(profile), job=dict(job), route=dict(route),
        resume=dict(by_kind["resume"]), cover_letter=dict(by_kind["cover-letter"]),
        answer_bank=dict(answer_bank), browser_profile=browser_profile,
        automation_policy=automation_policy,
    )


def _document_projection(document: Mapping[str, Any]) -> dict[str, Any]:
    files = document.get("sha256")
    if not isinstance(files, Mapping):
        raise ValueError("APPLICATION_CONTEXT_DOCUMENT_HASHES_INVALID")
    return {"id": document["id"], "kind": document["kind"],
            "version": document["version"],
            "files": {key: value for key, value in sorted(files.items())}}


def _sha256(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()
