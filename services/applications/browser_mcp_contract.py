"""Offline contract for the optional least-privilege browser MCP integration.

This module deliberately has no browser driver. It validates a small, closed
tool request and returns a reviewable proposal. The optional local JSON-RPC
transport lives in ``services.applications.browser_mcp_bridge`` and the owned
headless local fixture runtime lives in
``services.applications.browser_mcp_runtime``.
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
    proposal_id: str | None = None
    observation: Mapping[str, Any] | None = None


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
                and not isinstance(proposal.profile_scope, str))
            or (proposal.proposal_id is not None
                and (not isinstance(proposal.proposal_id, str)
                     or len(proposal.proposal_id) != 64
                     or any(character not in "0123456789abcdef"
                            for character in proposal.proposal_id)))
            or (proposal.observation is not None and proposal.tool != "mjobs.read")):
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
    if proposal.proposal_id is not None:
        payload["proposal_id"] = proposal.proposal_id
    if proposal.observation is not None:
        payload["observation"] = _observation_payload(proposal.observation)
    return payload


_READ_OBSERVATION_FIELDS = frozenset({
    "index", "tag", "name", "id", "input_type", "semantic_field_id",
    "semantic_classification", "sensitivity", "offline_eligible", "ambiguous",
    "review_reason",
})
_PAGE_PATH_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/_-")


def _bounded_optional_text(value: object, limit: int) -> bool:
    return value is None or (isinstance(value, str) and len(value) <= limit
                             and all(ord(character) >= 32 and ord(character) != 127
                                     for character in value))


def _valid_page_path(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 256
            and value.startswith("/") and value != "/" and ".." not in value
            and all(character in _PAGE_PATH_CHARACTERS for character in value))


def _observation_payload(observation: object) -> dict[str, Any]:
    """Validate a bounded, value-free read observation for transport."""
    if not isinstance(observation, Mapping) or not isinstance(observation.get("kind"), str):
        raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
    kind = observation["kind"]
    page_path = observation.get("page_path")
    fixture_url = observation.get("fixture_url")
    if (not _valid_page_path(page_path) or not isinstance(fixture_url, str)
            or fixture_url != "fixture://mjobs" + page_path):
        raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
    if kind == "page_summary":
        if set(observation) != {
                "kind", "page_path", "fixture_url", "title", "form_count", "field_count"}:
            raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
        title = observation["title"]
        form_count = observation["form_count"]
        field_count = observation["field_count"]
        if (not isinstance(title, str) or len(title) > 200
                or any(ord(character) < 32 and character not in "\t" for character in title)
                or type(form_count) is not int or not 0 <= form_count <= 101
                or type(field_count) is not int or not 0 <= field_count <= 101):
            raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
        return {
            "kind": "page_summary",
            "page_path": page_path,
            "fixture_url": fixture_url,
            "title": title,
            "form_count": form_count,
            "field_count": field_count,
        }
    if kind == "form_structure":
        if set(observation) != {
                "kind", "page_path", "fixture_url", "status", "reason", "fields"}:
            raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
        status = observation["status"]
        reason = observation["reason"]
        fields = observation["fields"]
        if (not isinstance(status, str) or status not in {"PASS", "UNKNOWN"}
                or not _bounded_optional_text(reason, 64)
                or not isinstance(fields, list) or len(fields) > 101):
            raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
        copied = []
        for field in fields:
            if not isinstance(field, Mapping):
                raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
            tag = field.get("tag")
            classification = field.get("semantic_classification")
            sensitivity = field.get("sensitivity")
            if (not isinstance(field, Mapping) or set(field) != _READ_OBSERVATION_FIELDS
                    or type(field["index"]) is not int or not 0 <= field["index"] <= 100
                    or not isinstance(tag, str) or tag not in {"input", "select", "textarea"}
                    or not _bounded_optional_text(field["name"], 200)
                    or not _bounded_optional_text(field["id"], 200)
                    or not _bounded_optional_text(field["input_type"], 64)
                    or not _bounded_optional_text(field["semantic_field_id"], 64)
                    or not (classification is None
                            or (isinstance(classification, str)
                                and classification in {"standard", "sensitive"}))
                    or not isinstance(sensitivity, str)
                    or sensitivity not in {"STANDARD", "SENSITIVE", "CREDENTIAL", "UNKNOWN"}
                    or type(field["offline_eligible"]) is not bool
                    or type(field["ambiguous"]) is not bool
                    or not _bounded_optional_text(field["review_reason"], 64)):
                raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")
            copied.append({key: field[key] for key in sorted(_READ_OBSERVATION_FIELDS)})
        return {
            "kind": "form_structure",
            "page_path": page_path,
            "fixture_url": fixture_url,
            "status": status,
            "reason": reason,
            "fields": copied,
        }
    raise ValueError("BROWSER_MCP_PROPOSAL_INVALID")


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
