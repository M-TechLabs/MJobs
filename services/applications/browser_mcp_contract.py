"""Offline contract for a future least-privilege browser MCP integration.

This module deliberately has no browser driver. It validates a small, closed
tool request and returns a reviewable proposal. The optional local JSON-RPC
transport lives in ``services.applications.browser_mcp_bridge``; execution,
when ever implemented, must stay behind the existing owned browser operation
boundary.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping, Protocol
from urllib.parse import urlsplit

from services.applications.application_adapter import (
    ConfiguredPrivateBrowserProfile, OperationEphemeralBrowserProfile,
)


_TOOLS = {
    "mjobs.read": {"resource": {"type": "string", "enum": ["page_summary", "form_structure"]}},
    "mjobs.navigate": {"target": {"type": "string", "format": "fixture-url"}},
    "mjobs.fill": {
        "field": {"type": "string", "enum": ["first_name", "middle_name", "last_name", "email", "phone"]},
        "value": {"type": "string", "maxLength": 160},
    },
}


@dataclass(frozen=True, slots=True)
class BrowserMcpPolicy:
    """Explicit opt-in. Defaults preserve the bridge-off state."""

    enabled: bool = False
    local_only: bool = True
    review_only: bool = True
    external_submission: bool = False


@dataclass(frozen=True, slots=True)
class BrowserMcpProposal:
    """Value-free proposal metadata; never an executable browser command."""

    tool: str
    operation: str
    review_required: bool
    execution_available: bool = False
    value_sha256: str | None = None
    profile_scope: str | None = None


@dataclass(frozen=True, slots=True)
class BrowserMcpRequest:
    """Versioned in-process envelope; arguments are never persisted by this module."""

    protocol_version: int
    tool: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class BrowserMcpReply:
    protocol_version: int
    proposal: BrowserMcpProposal


class BrowserMcpTransport(Protocol):
    """Injection seam for a future locally authenticated, non-browser transport."""

    def exchange(self, request: BrowserMcpRequest) -> BrowserMcpReply: ...


class BrowserMcpAdapter(Protocol):
    """Proposal-only boundary for a future adapter over an owned browser operation."""

    @property
    def capabilities(self) -> frozenset[str]: ...

    def propose(self, tool: object, arguments: object) -> BrowserMcpProposal: ...


def _required_capability(tool: str, arguments: Mapping[str, Any]) -> str:
    if tool == "mjobs.read":
        return "read_" + arguments.get("resource", "")
    if tool == "mjobs.navigate":
        return "navigate_fixture"
    if tool == "mjobs.fill":
        return "propose_contact_fill"
    return ""


class MockOwnedBrowserMcpAdapter:
    """Injected fixture adapter that can propose only explicitly granted capabilities."""

    _ALLOWED_CAPABILITIES = frozenset({
        "read_page_summary", "read_form_structure", "navigate_fixture", "propose_contact_fill",
    })

    def __init__(self, *, capabilities: frozenset[str] = frozenset(),
                 policy: BrowserMcpPolicy | None = None,
                 browser_profile: OperationEphemeralBrowserProfile | ConfiguredPrivateBrowserProfile | None = None):
        if (not isinstance(capabilities, frozenset)
                or not capabilities.issubset(self._ALLOWED_CAPABILITIES)):
            raise ValueError("BROWSER_MCP_CAPABILITIES_INVALID")
        self._capabilities = capabilities
        if policy is not None and not isinstance(policy, BrowserMcpPolicy):
            raise ValueError("BROWSER_MCP_POLICY_UNSAFE")
        self._policy = policy if policy is not None else BrowserMcpPolicy()
        allowed_profiles = (OperationEphemeralBrowserProfile, ConfiguredPrivateBrowserProfile)
        if browser_profile is not None and not isinstance(browser_profile, allowed_profiles):
            raise ValueError("BROWSER_MCP_PROFILE_BINDING_INVALID")
        if self._policy.enabled is True and browser_profile is None:
            raise ValueError("BROWSER_MCP_PROFILE_BINDING_REQUIRED")
        self._browser_profile = browser_profile

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    @property
    def policy(self) -> BrowserMcpPolicy:
        return self._policy

    def propose(self, tool: object, arguments: object) -> BrowserMcpProposal:
        proposal = validate_tool_call(tool, arguments, policy=self._policy)
        capability = _required_capability(tool, arguments)
        if capability not in self._capabilities:
            raise ValueError("BROWSER_MCP_CAPABILITY_DENIED")
        profile_scope = (
            self._browser_profile.scope if self._browser_profile is not None else None
        )
        return replace(proposal, profile_scope=profile_scope)


class InMemoryBrowserMcpTransport:
    """Test-only in-process stand-in; retains proposal metadata, never arguments."""

    def __init__(self, *, policy: BrowserMcpPolicy | None = None):
        self._policy = policy if policy is not None else BrowserMcpPolicy()
        self._proposals: list[BrowserMcpProposal] = []

    @property
    def proposals(self) -> tuple[BrowserMcpProposal, ...]:
        return tuple(self._proposals)

    def exchange(self, request: BrowserMcpRequest) -> BrowserMcpReply:
        if (not isinstance(request, BrowserMcpRequest) or type(request.protocol_version) is not int
                or request.protocol_version != 1):
            raise ValueError("BROWSER_MCP_PROTOCOL_VERSION_INVALID")
        proposal = validate_tool_call(request.tool, request.arguments, policy=self._policy)
        self._proposals.append(proposal)
        return BrowserMcpReply(1, proposal)


def tool_schemas() -> dict[str, dict[str, Any]]:
    """Return fresh closed input-schema descriptions for the three named tools."""
    return {
        name: {"type": "object", "additionalProperties": False, "required": list(fields),
               "properties": {key: dict(value) for key, value in fields.items()}}
        for name, fields in _TOOLS.items()
    }


def proposal_payload(proposal: BrowserMcpProposal) -> dict[str, Any]:
    """Return value-free, JSON-ready proposal metadata.

    Only fixed proposal fields and the fill-value hash may cross a transport
    boundary. Raw arguments, profile ids and filesystem paths never do.
    """
    if (not isinstance(proposal, BrowserMcpProposal)
            or not isinstance(proposal.tool, str) or not isinstance(proposal.operation, str)
            or proposal.review_required is not True
            or proposal.execution_available is not False
            or (proposal.value_sha256 is not None
                and (not isinstance(proposal.value_sha256, str)
                     or len(proposal.value_sha256) != 64))
            or (proposal.profile_scope is not None
                and not isinstance(proposal.profile_scope, str))):
        raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
    payload: dict[str, Any] = {
        "tool": proposal.tool,
        "operation": proposal.operation,
        "review_required": True,
        "execution_available": False,
    }
    if proposal.value_sha256 is not None:
        payload["value_sha256"] = proposal.value_sha256
    if proposal.profile_scope is not None:
        payload["profile_scope"] = proposal.profile_scope
    return payload


def validate_tool_call(tool: object, arguments: object, *, policy: BrowserMcpPolicy | None = None
                       ) -> BrowserMcpProposal:
    """Validate an offline fixture call and return a review-only proposal.

    No request can cause navigation, page reads, form fills, or submission.
    Fixture URLs use the reserved ``fixture://mjobs/...`` scheme and contain no
    credentials, query, or fragment. Fill values are never copied into a result.
    """
    active_policy = policy if policy is not None else BrowserMcpPolicy()
    if (not isinstance(active_policy, BrowserMcpPolicy)
            or active_policy.enabled is not True):
        raise ValueError("BROWSER_MCP_DISABLED")
    if (active_policy.local_only is not True or active_policy.review_only is not True
            or active_policy.external_submission is not False):
        raise ValueError("BROWSER_MCP_POLICY_UNSAFE")
    if not isinstance(tool, str) or tool not in _TOOLS or not isinstance(arguments, Mapping):
        raise ValueError("BROWSER_MCP_TOOL_INVALID")
    fields = _TOOLS[tool]
    if set(arguments) != set(fields):
        raise ValueError("BROWSER_MCP_ARGUMENTS_INVALID")
    for name, schema in fields.items():
        value = arguments[name]
        if schema["type"] == "string" and not isinstance(value, str):
            raise ValueError("BROWSER_MCP_ARGUMENTS_INVALID")
        if "enum" in schema and value not in schema["enum"]:
            raise ValueError("BROWSER_MCP_ARGUMENTS_INVALID")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ValueError("BROWSER_MCP_ARGUMENTS_INVALID")
    if tool == "mjobs.navigate":
        parsed = urlsplit(arguments["target"])
        if (parsed.scheme != "fixture" or parsed.netloc != "mjobs" or not parsed.path.startswith("/")
                or parsed.query or parsed.fragment or parsed.username or parsed.password):
            raise ValueError("BROWSER_MCP_FIXTURE_TARGET_REQUIRED")
        return BrowserMcpProposal(tool, "navigate_fixture", True)
    if tool == "mjobs.fill":
        if not arguments["value"].startswith("SYNTHETIC:"):
            raise ValueError("BROWSER_MCP_SYNTHETIC_VALUE_REQUIRED")
        import hashlib
        digest = hashlib.sha256(arguments["value"].encode("utf-8")).hexdigest()
        return BrowserMcpProposal(tool, "propose_fill", True, value_sha256=digest)
    return BrowserMcpProposal(tool, "read_fixture_summary", True)
