"""Optional local-only JSON-RPC/stdio MCP bridge for least-privilege browser tools.

The bridge is disabled by default and has no network listener. A host may
inject an already-bound :class:`BrowserMcpAdapter` and pass local text streams
to :meth:`LocalBrowserMcpBridge.serve`. The standalone module entrypoint is
disabled unless ``MJOBS_BROWSER_MCP_ENABLED=1`` and an explicit profile/
capability configuration is supplied. The default mock adapter never executes
page work; opting into ``MJOBS_BROWSER_MCP_RUNTIME=fixture`` selects the owned
headless local fixture runtime, where read tools inspect bounded value-free DOM
metadata and navigation/fill remain single-use review proposals. An explicit
``MJOBS_BROWSER_MCP_APPLICATION_ORIGIN`` may bind it to one HTTP loopback MJobs
origin; all other origins remain blocked. No external site access or
application submission is available here. With
``MJOBS_BROWSER_MCP_PROFILE_KIND=configured-private`` the fixture runtime
launches the application's pinned persistent BrowserProfile selected by
``MJOBS_BROWSER_MCP_APPLICATION_ROOT`` under the existing ownership lifecycle;
its sidecar metadata is written only after a clean owned-session end.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Mapping, TextIO

from services.applications.application_adapter import (
    ConfiguredPrivateBrowserProfile, OperationEphemeralBrowserProfile,
)
from services.applications.browser_mcp_contract import (
    BrowserMcpAdapter, BrowserMcpPolicy, BrowserMcpProposal,
    MockOwnedBrowserMcpAdapter, proposal_payload, tool_schemas,
)


SERVER_NAME = "mjobs-browser-mcp"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
MAX_MESSAGE_BYTES = 65_536

_TOOL_DESCRIPTIONS = {
    "mjobs.read": (
        "Validate a read proposal for the bound MJobs fixture context. "
        "Returns review metadata only; never reads or executes page content."
    ),
    "mjobs.navigate": (
        "Validate a fixture-only navigation proposal for the bound MJobs "
        "context. Never navigates or executes a browser command."
    ),
    "mjobs.fill": (
        "Validate a synthetic contact-field fill proposal. Only the SHA-256 "
        "of the synthetic value is returned; nothing is filled or executed."
    ),
}

_POLICY_SAFE_ERROR = "BROWSER_MCP_POLICY_UNSAFE"
_DISABLED_ERROR = "BROWSER_MCP_DISABLED"
_INTERNAL_ERROR = "BROWSER_MCP_INTERNAL_ERROR"
_KNOWN_TOOL_ERRORS = frozenset({
    "BROWSER_MCP_DISABLED",
    "BROWSER_MCP_POLICY_UNSAFE",
    "BROWSER_MCP_TOOL_INVALID",
    "BROWSER_MCP_ARGUMENTS_INVALID",
    "BROWSER_MCP_FIXTURE_TARGET_REQUIRED",
    "BROWSER_MCP_SYNTHETIC_VALUE_REQUIRED",
    "BROWSER_MCP_CAPABILITIES_INVALID",
    "BROWSER_MCP_PROFILE_BINDING_INVALID",
    "BROWSER_MCP_PROFILE_BINDING_REQUIRED",
    "BROWSER_MCP_CAPABILITY_DENIED",
    "BROWSER_MCP_PROTOCOL_VERSION_INVALID",
    "BROWSER_MCP_PROPOSAL_INVALID",
    "BROWSER_MCP_ADAPTER_REQUIRED",
    "BROWSER_MCP_TARGET_NOT_ALLOWED",
    "BROWSER_MCP_FIELD_NOT_ALLOWED",
    "BROWSER_MCP_PAGE_UNAVAILABLE",
    "BROWSER_MCP_NAVIGATION_FAILED",
    "BROWSER_MCP_FILL_FAILED",
    "BROWSER_MCP_PROPOSAL_LIMIT_REACHED",
    "BROWSER_MCP_PROPOSAL_UNAVAILABLE",
    "BROWSER_MCP_PROPOSAL_ALREADY_REVIEWED",
    "BROWSER_MCP_OPERATION_TIMEOUT",
    "BROWSER_MCP_RUNTIME_UNAVAILABLE",
    "BROWSER_MCP_PROFILE_UNAVAILABLE",
    "BROWSER_MCP_CONFIGURATION_INVALID",
})
_KNOWN_CONFIGURATION_ERRORS = frozenset({
    "BROWSER_MCP_CAPABILITIES_INVALID",
    "BROWSER_MCP_PROFILE_BINDING_INVALID",
    "BROWSER_MCP_PROFILE_BINDING_REQUIRED",
    "BROWSER_MCP_POLICY_UNSAFE",
    "BROWSER_MCP_POLICY_MISMATCH",
    "BROWSER_MCP_ADAPTER_INVALID",
    "BROWSER_MCP_ADAPTER_REQUIRED",
    "BROWSER_MCP_RUNTIME_UNAVAILABLE",
    "BROWSER_MCP_PROFILE_UNAVAILABLE",
    "BROWSER_MCP_OPERATION_TIMEOUT",
    "BROWSER_MCP_CONFIGURATION_INVALID",
})


def _reject_json_constant(_value: str):
    raise ValueError("BROWSER_MCP_PARSE_ERROR")


def _error(request_id: object, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _result(request_id: object, result: object) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _tool_error(code: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": code}],
        "isError": True,
    }


class LocalBrowserMcpBridge:
    """Line-delimited JSON-RPC 2.0 MCP bridge over caller-supplied local streams."""

    def __init__(self, *, adapter: BrowserMcpAdapter | None = None,
                 policy: BrowserMcpPolicy | None = None):
        if policy is not None and not isinstance(policy, BrowserMcpPolicy):
            raise ValueError(_POLICY_SAFE_ERROR)
        self._policy = policy if policy is not None else BrowserMcpPolicy()
        if adapter is not None:
            capabilities = getattr(adapter, "capabilities", None)
            if (not isinstance(capabilities, frozenset)
                    or any(not isinstance(item, str) for item in capabilities)
                    or not callable(getattr(adapter, "propose", None))):
                raise ValueError("BROWSER_MCP_ADAPTER_INVALID")
            adapter_policy = getattr(adapter, "policy", None)
            if adapter_policy is not None and adapter_policy != self._policy:
                raise ValueError("BROWSER_MCP_POLICY_MISMATCH")
        if self._policy.enabled and adapter is None:
            raise ValueError("BROWSER_MCP_ADAPTER_REQUIRED")
        self._adapter = adapter

    @property
    def policy(self) -> BrowserMcpPolicy:
        return self._policy

    @property
    def adapter(self) -> BrowserMcpAdapter | None:
        return self._adapter

    def _policy_error(self) -> str | None:
        if self._policy.enabled is not True:
            return _DISABLED_ERROR
        if (self._policy.local_only is not True or self._policy.review_only is not True
                or self._policy.external_submission is not False):
            return _POLICY_SAFE_ERROR
        return None

    def _tools(self) -> list[dict[str, Any]]:
        schemas = tool_schemas()
        return [{
            "name": name,
            "description": _TOOL_DESCRIPTIONS[name],
            "inputSchema": schemas[name],
        } for name in schemas]

    def _call_tool(self, params: object) -> dict[str, Any]:
        if (not isinstance(params, Mapping)
                or set(params) != {"name", "arguments"}
                or not isinstance(params.get("name"), str)
                or not isinstance(params.get("arguments"), Mapping)):
            return _error(None, -32602, "BROWSER_MCP_ARGUMENTS_INVALID")
        name = params["name"]
        if name not in _TOOL_DESCRIPTIONS:
            return _error(None, -32602, "BROWSER_MCP_TOOL_INVALID")
        adapter = self._adapter
        if adapter is None:
            return _tool_error("BROWSER_MCP_ADAPTER_REQUIRED")
        try:
            proposal = adapter.propose(name, params["arguments"])
            if (not isinstance(proposal, BrowserMcpProposal)
                    or proposal.tool != name
                    or proposal.review_required is not True
                    or proposal.execution_available is not False):
                return _tool_error("BROWSER_MCP_PROPOSAL_INVALID")
            payload = proposal_payload(proposal)
        except ValueError as exc:
            code = str(exc)
            if code not in _KNOWN_TOOL_ERRORS:
                return _tool_error("BROWSER_MCP_ADAPTER_FAILED")
            if code == "BROWSER_MCP_TOOL_INVALID":
                return _error(None, -32602, code)
            return _tool_error(code)
        except Exception:
            return _tool_error("BROWSER_MCP_ADAPTER_FAILED")
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": False,
        }

    def _dispatch(self, method: str, params: object) -> dict[str, Any]:
        if method == "initialize":
            if params is not None and not isinstance(params, Mapping):
                return _error(None, -32602, "BROWSER_MCP_ARGUMENTS_INVALID")
            requested = params.get("protocolVersion") if isinstance(params, Mapping) else None
            if requested is not None and not isinstance(requested, str):
                return _error(None, -32602, "BROWSER_MCP_PROTOCOL_VERSION_INVALID")
            version = (requested if requested in SUPPORTED_PROTOCOL_VERSIONS
                       else DEFAULT_PROTOCOL_VERSION)
            return _result(None, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "Local proposal-only MJobs browser bridge. Tools validate "
                    "requests and return review metadata; no browser action or "
                    "application submission is executed."
                ),
            })
        if method == "ping":
            return _result(None, {})
        if method == "tools/list":
            if params is not None and not isinstance(params, Mapping):
                return _error(None, -32602, "BROWSER_MCP_ARGUMENTS_INVALID")
            return _result(None, {"tools": self._tools()})
        if method == "tools/call":
            result = self._call_tool(params)
            if "error" in result:
                return result
            return _result(None, result)
        return _error(None, -32601, "BROWSER_MCP_METHOD_NOT_FOUND")

    def handle_message(self, message: object) -> dict[str, Any] | None:
        """Handle one decoded JSON-RPC value; return None for notifications."""
        if not isinstance(message, dict):
            return _error(None, -32600, "BROWSER_MCP_INVALID_REQUEST")
        has_id = "id" in message
        request_id = message.get("id")
        if has_id and (isinstance(request_id, bool)
                       or not isinstance(request_id, (str, int, type(None)))):
            return _error(None, -32600, "BROWSER_MCP_INVALID_REQUEST")
        if message.get("jsonrpc") != "2.0":
            return _error(request_id if has_id else None, -32600, "BROWSER_MCP_INVALID_REQUEST")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _error(request_id if has_id else None, -32600, "BROWSER_MCP_INVALID_REQUEST")
        if not has_id:
            return None
        policy_error = self._policy_error()
        if policy_error is not None:
            return _error(request_id, -32001, policy_error)
        response = self._dispatch(method, message.get("params"))
        response["id"] = request_id
        return response

    def handle_line(self, line: str) -> str | None:
        """Handle one JSON text line; return an encoded response or None."""
        if not isinstance(line, str):
            return json.dumps(_error(None, -32600, "BROWSER_MCP_INVALID_REQUEST"),
                              separators=(",", ":"), sort_keys=True)
        if not line.strip():
            return None
        if len(line.encode("utf-8", errors="replace")) > MAX_MESSAGE_BYTES:
            return json.dumps(_error(None, -32002, "BROWSER_MCP_MESSAGE_TOO_LARGE"),
                              separators=(",", ":"), sort_keys=True)
        try:
            message = json.loads(line, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
            return json.dumps(_error(None, -32700, "BROWSER_MCP_PARSE_ERROR"),
                              separators=(",", ":"), sort_keys=True)
        response = self.handle_message(message)
        if response is None:
            return None
        try:
            return json.dumps(response, ensure_ascii=True, allow_nan=False,
                              separators=(",", ":"), sort_keys=True)
        except (TypeError, ValueError, RecursionError):
            fallback_id = (
                message.get("id")
                if isinstance(message, dict)
                and (message.get("id") is None
                     or (not isinstance(message.get("id"), bool)
                         and isinstance(message.get("id"), (str, int))))
                else None
            )
            return json.dumps(_error(fallback_id, -32603, _INTERNAL_ERROR),
                              separators=(",", ":"), sort_keys=True)

    def serve(self, instream: TextIO | None = None,
              outstream: TextIO | None = None) -> None:
        """Serve newline-delimited JSON-RPC messages on local text streams."""
        source = sys.stdin if instream is None else instream
        sink = sys.stdout if outstream is None else outstream
        while True:
            line = source.readline(MAX_MESSAGE_BYTES + 1)
            if line == "":
                return
            if len(line) > MAX_MESSAGE_BYTES and not line.endswith("\n"):
                while True:
                    tail = source.readline(MAX_MESSAGE_BYTES + 1)
                    if tail == "" or tail.endswith("\n"):
                        break
                response = json.dumps(
                    _error(None, -32002, "BROWSER_MCP_MESSAGE_TOO_LARGE"),
                    separators=(",", ":"), sort_keys=True,
                )
            else:
                response = self.handle_line(line)
            if response is not None:
                sink.write(response + "\n")
                sink.flush()


def _configured_capabilities(raw: str | None) -> frozenset[str]:
    if raw is None or not raw.strip():
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def main(argv: list[str] | None = None, *, environ: Mapping[str, str] | None = None,
         stdin: TextIO | None = None, stdout: TextIO | None = None,
         stderr: TextIO | None = None) -> int:
    """Run the optional local stdio bridge; disabled unless explicitly configured."""
    del argv
    env = os.environ if environ is None else environ
    error_stream = sys.stderr if stderr is None else stderr
    if env.get("MJOBS_BROWSER_MCP_ENABLED") != "1":
        error_stream.write(_DISABLED_ERROR + "\n")
        error_stream.flush()
        return 2
    runtime_mode = env.get("MJOBS_BROWSER_MCP_RUNTIME", "")
    if not runtime_mode:
        runtime_mode = "mock"
    kind = env.get("MJOBS_BROWSER_MCP_PROFILE_KIND")
    operation_id = env.get("MJOBS_BROWSER_MCP_OPERATION_ID", "")
    application_id = env.get("MJOBS_BROWSER_MCP_APPLICATION_ID", "")
    if (not isinstance(operation_id, str) or not operation_id.strip()
            or operation_id != operation_id.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in operation_id)
            or not isinstance(application_id, str) or not application_id.strip()
            or application_id != application_id.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in application_id)
            or len(operation_id) > 128 or len(application_id) > 128):
        error_stream.write("BROWSER_MCP_PROFILE_BINDING_INVALID\n")
        error_stream.flush()
        return 2
    if kind == "ephemeral":
        profile: OperationEphemeralBrowserProfile | ConfiguredPrivateBrowserProfile = (
            OperationEphemeralBrowserProfile(operation_id, application_id)
        )
    elif kind == "configured-private":
        profile = ConfiguredPrivateBrowserProfile(operation_id, application_id)
    else:
        error_stream.write("BROWSER_MCP_PROFILE_BINDING_INVALID\n")
        error_stream.flush()
        return 2
    policy = BrowserMcpPolicy(enabled=True)
    try:
        capabilities = _configured_capabilities(
            env.get("MJOBS_BROWSER_MCP_CAPABILITIES"))
        if runtime_mode == "mock":
            adapter = MockOwnedBrowserMcpAdapter(
                capabilities=capabilities,
                policy=policy,
                browser_profile=profile,
            )
        elif runtime_mode in {"fixture", "local-fixture"}:
            from services.applications.browser_mcp_runtime import (
                FixtureBrowserMcpRuntime, PlaywrightFixtureSession,
            )
            adapter = FixtureBrowserMcpRuntime(
                session_factory=lambda **kwargs: PlaywrightFixtureSession(
                    application_origin=env.get(
                        "MJOBS_BROWSER_MCP_APPLICATION_ORIGIN") or None,
                    **kwargs,
                ),
                capabilities=capabilities,
                policy=policy,
                browser_profile=profile,
                application_root=env.get("MJOBS_BROWSER_MCP_APPLICATION_ROOT"),
            )
        else:
            error_stream.write("BROWSER_MCP_CONFIGURATION_INVALID\n")
            error_stream.flush()
            return 2
        bridge = LocalBrowserMcpBridge(adapter=adapter, policy=policy)
    except ValueError as exc:
        code = str(exc)
        if code not in _KNOWN_CONFIGURATION_ERRORS:
            code = "BROWSER_MCP_CONFIGURATION_INVALID"
        error_stream.write(code + "\n")
        error_stream.flush()
        return 2
    try:
        bridge.serve(stdin, stdout)
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
