"""Offline contract for a future least-privilege browser MCP integration.

This module deliberately has no MCP transport and no browser driver. It only
validates a small, closed tool request and returns a reviewable proposal. A
future host must supply its own authenticated local transport and execute only
through the existing owned browser operation boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit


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


def tool_schemas() -> dict[str, dict[str, Any]]:
    """Return fresh closed input-schema descriptions for the three named tools."""
    return {
        name: {"type": "object", "additionalProperties": False, "required": list(fields),
               "properties": {key: dict(value) for key, value in fields.items()}}
        for name, fields in _TOOLS.items()
    }


def validate_tool_call(tool: object, arguments: object, *, policy: BrowserMcpPolicy | None = None
                       ) -> BrowserMcpProposal:
    """Validate an offline fixture call and return a review-only proposal.

    No request can cause navigation, page reads, form fills, or submission.
    Fixture URLs use the reserved ``fixture://mjobs/...`` scheme and contain no
    credentials, query, or fragment. Fill values are never copied into a result.
    """
    active_policy = policy if policy is not None else BrowserMcpPolicy()
    if not isinstance(active_policy, BrowserMcpPolicy) or not active_policy.enabled:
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
