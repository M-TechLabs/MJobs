"""The optional local browser MCP bridge is disabled, closed, and non-executing."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from services.applications.application_adapter import (
    ConfiguredPrivateBrowserProfile, OperationEphemeralBrowserProfile,
)
from services.applications.browser_mcp_bridge import (
    LocalBrowserMcpBridge, main,
)
from services.applications.browser_mcp_contract import (
    BrowserMcpPolicy, BrowserMcpProposal, MockOwnedBrowserMcpAdapter,
    proposal_payload, validate_tool_call,
)


def _request(request_id, method, params=None):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _line(message):
    return json.dumps(message, separators=(",", ":"), sort_keys=True) + "\n"


class BrowserMcpBridgeTests(unittest.TestCase):
    def setUp(self):
        self.policy = BrowserMcpPolicy(enabled=True)
        self.profile = OperationEphemeralBrowserProfile("op-synthetic", "app-synthetic")
        self.capabilities = frozenset({
            "read_page_summary", "read_form_structure",
            "navigate_fixture", "propose_contact_fill",
        })
        self.adapter = MockOwnedBrowserMcpAdapter(
            capabilities=self.capabilities, policy=self.policy,
            browser_profile=self.profile,
        )
        self.bridge = LocalBrowserMcpBridge(adapter=self.adapter, policy=self.policy)

    def _handle(self, message, bridge=None):
        active = self.bridge if bridge is None else bridge
        line = active.handle_line(json.dumps(message, separators=(",", ":")))
        return None if line is None else json.loads(line)

    def test_bridge_is_disabled_by_default_and_requires_an_adapter(self):
        bridge = LocalBrowserMcpBridge()
        self.assertFalse(bridge.policy.enabled)
        self.assertIsNone(bridge.adapter)
        for request in (
            _request(1, "initialize", {"protocolVersion": "2024-11-05"}),
            _request(2, "tools/list", {}),
            _request(3, "tools/call", {
                "name": "mjobs.read", "arguments": {"resource": "page_summary"},
            }),
        ):
            response = self._handle(request, bridge)
            self.assertEqual(response["id"], request["id"])
            self.assertEqual(response["error"],
                             {"code": -32001, "message": "BROWSER_MCP_DISABLED"})
        self.assertIsNone(bridge.handle_line(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})))
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_ADAPTER_REQUIRED$"):
            LocalBrowserMcpBridge(policy=self.policy)

    def test_bridge_rejects_unsafe_or_mismatched_policy_and_invalid_adapter(self):
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_POLICY_UNSAFE$"):
            LocalBrowserMcpBridge(policy="enabled")
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_POLICY_MISMATCH$"):
            LocalBrowserMcpBridge(
                adapter=self.adapter, policy=BrowserMcpPolicy(enabled=True, local_only=False))
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_ADAPTER_INVALID$"):
            LocalBrowserMcpBridge(adapter=object(), policy=self.policy)
        unsafe_policy = BrowserMcpPolicy(enabled=True, local_only=False)
        unsafe_adapter = MockOwnedBrowserMcpAdapter(
            capabilities=frozenset({"read_page_summary"}), policy=unsafe_policy,
            browser_profile=self.profile,
        )
        unsafe_bridge = LocalBrowserMcpBridge(adapter=unsafe_adapter, policy=unsafe_policy)
        response = self._handle(_request(1, "tools/list", {}), unsafe_bridge)
        self.assertEqual(response["error"],
                         {"code": -32001, "message": "BROWSER_MCP_POLICY_UNSAFE"})

    def test_initialize_and_tools_list_expose_only_three_closed_tools(self):
        response = self._handle(_request(
            1, "initialize",
            {"protocolVersion": "2025-06-18", "clientInfo": {"name": "test", "version": "1"}},
        ))
        result = response["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["serverInfo"]["name"], "mjobs-browser-mcp")
        self.assertIn("proposal-only", result["instructions"])
        legacy = self._handle(_request(
            2, "initialize", {"protocolVersion": "1999-01-01"}))
        self.assertEqual(legacy["result"]["protocolVersion"], "2024-11-05")
        tools = self._handle(_request(3, "tools/list", {}))["result"]["tools"]
        names = [tool["name"] for tool in tools]
        self.assertEqual(names, ["mjobs.read", "mjobs.navigate", "mjobs.fill"])
        for tool in tools:
            self.assertIn("proposal", tool["description"])
            self.assertIs(tool["inputSchema"]["additionalProperties"], False)
            self.assertTrue(tool["inputSchema"]["required"])
        serialized = json.dumps(tools).lower()
        for forbidden in ("evaluate", "javascript", "shell", "filesystem", "captcha",
                          "fingerprint", "stealth", "bypass", "submit"):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(self._handle(_request(4, "ping", {}))["result"], {})

    def test_tool_calls_return_only_value_free_review_proposals(self):
        secret = "SYNTHETIC:BrowserMcpSecretMarker-402"
        fill = self._handle(_request(10, "tools/call", {
            "name": "mjobs.fill", "arguments": {"field": "email", "value": secret},
        }))
        self.assertFalse(fill["result"]["isError"])
        payload = fill["result"]["structuredContent"]
        self.assertEqual(payload["tool"], "mjobs.fill")
        self.assertEqual(payload["operation"], "propose_fill")
        self.assertIs(payload["review_required"], True)
        self.assertIs(payload["execution_available"], False)
        self.assertEqual(payload["profile_scope"], "OPERATION_EPHEMERAL_FIXTURE")
        self.assertEqual(len(payload["value_sha256"]), 64)
        self.assertNotIn("value", payload)
        raw = json.dumps(fill)
        self.assertNotIn(secret, raw)
        self.assertNotIn("BrowserMcpSecretMarker", raw)
        self.assertNotIn("op-synthetic", raw)
        self.assertNotIn("app-synthetic", raw)
        self.assertEqual(fill["result"]["content"][0]["text"], json.dumps(
            payload, sort_keys=True, separators=(",", ":")))

        read = self._handle(_request(11, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        }))
        self.assertFalse(read["result"]["isError"])
        self.assertIs(read["result"]["structuredContent"]["execution_available"], False)
        navigate = self._handle(_request(12, "tools/call", {
            "name": "mjobs.navigate", "arguments": {"target": "fixture://mjobs/application/one"},
        }))
        self.assertFalse(navigate["result"]["isError"])
        self.assertEqual(navigate["result"]["structuredContent"]["operation"], "navigate_fixture")
        self.assertIs(navigate["result"]["structuredContent"]["execution_available"], False)

    def test_tool_calls_fail_closed_for_unknown_tools_policy_and_bad_arguments(self):
        for forbidden in (
            "browser.evaluate", "mjobs.submit", "shell.exec", "filesystem.read",
            "browser.set_fingerprint", "captcha.solve", "access_control.bypass",
        ):
            with self.subTest(tool=forbidden):
                response = self._handle(_request(20, "tools/call", {
                    "name": forbidden, "arguments": {},
                }))
                self.assertEqual(response["error"],
                                 {"code": -32602, "message": "BROWSER_MCP_TOOL_INVALID"})
        invalid_arguments = self._handle(_request(21, "tools/call", {
            "name": "mjobs.read",
            "arguments": {"resource": "page_summary", "url": "https://example.com"},
        }))
        self.assertTrue(invalid_arguments["result"]["isError"])
        self.assertEqual(invalid_arguments["result"]["content"][0]["text"],
                         "BROWSER_MCP_ARGUMENTS_INVALID")
        bad_target = self._handle(_request(22, "tools/call", {
            "name": "mjobs.navigate", "arguments": {"target": "https://example.com/apply"},
        }))
        self.assertEqual(bad_target["result"]["content"][0]["text"],
                         "BROWSER_MCP_FIXTURE_TARGET_REQUIRED")
        bad_value = self._handle(_request(23, "tools/call", {
            "name": "mjobs.fill",
            "arguments": {"field": "email", "value": "person@example.com"},
        }))
        self.assertTrue(bad_value["result"]["isError"])
        self.assertEqual(bad_value["result"]["content"][0]["text"],
                         "BROWSER_MCP_SYNTHETIC_VALUE_REQUIRED")
        missing_arguments = self._handle(_request(24, "tools/call", {"name": "mjobs.read"}))
        self.assertEqual(missing_arguments["error"]["code"], -32602)

    def test_capability_denial_and_bad_proposals_never_execute(self):
        limited_adapter = MockOwnedBrowserMcpAdapter(
            capabilities=frozenset({"read_page_summary"}), policy=self.policy,
            browser_profile=self.profile,
        )
        bridge = LocalBrowserMcpBridge(adapter=limited_adapter, policy=self.policy)
        denied = self._handle(_request(30, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "form_structure"},
        }), bridge)
        self.assertTrue(denied["result"]["isError"])
        self.assertEqual(denied["result"]["content"][0]["text"],
                         "BROWSER_MCP_CAPABILITY_DENIED")

        class BadAdapter:
            capabilities = frozenset({"read_page_summary"})
            policy = self.policy

            def propose(self, tool, arguments):
                return BrowserMcpProposal(tool, "read_fixture_summary", False)

        bad_bridge = LocalBrowserMcpBridge(adapter=BadAdapter(), policy=self.policy)
        bad = self._handle(_request(31, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        }), bad_bridge)
        self.assertEqual(bad["result"]["content"][0]["text"], "BROWSER_MCP_PROPOSAL_INVALID")

        class LeakingAdapter:
            capabilities = frozenset({"read_page_summary"})
            policy = self.policy

            def propose(self, tool, arguments):
                raise ValueError("BROWSER_MCP_LEAK: value-marker")

        leaking_bridge = LocalBrowserMcpBridge(adapter=LeakingAdapter(), policy=self.policy)
        leaked = self._handle(_request(32, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        }), leaking_bridge)
        self.assertTrue(leaked["result"]["isError"])
        self.assertEqual(leaked["result"]["content"][0]["text"], "BROWSER_MCP_ADAPTER_FAILED")
        self.assertNotIn("value-marker", json.dumps(leaked))

        class FailingAdapter(LeakingAdapter):
            def propose(self, tool, arguments):
                raise RuntimeError("value-marker")

        failing_bridge = LocalBrowserMcpBridge(adapter=FailingAdapter(), policy=self.policy)
        failed = self._handle(_request(33, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        }), failing_bridge)
        self.assertEqual(failed["result"]["content"][0]["text"],
                         "BROWSER_MCP_ADAPTER_FAILED")
        self.assertNotIn("value-marker", json.dumps(failed))
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_PROPOSAL_INVALID$"):
            proposal_payload(BrowserMcpProposal(
                "mjobs.read", "read_fixture_summary", True, execution_available=True))

    def test_malformed_messages_are_bounded_static_errors(self):
        self.assertEqual(json.loads(self.bridge.handle_line(
            '{"jsonrpc":"2.0","id":40,"method":"ping","params":{"x":NaN}}'))["error"],
            {"code": -32700, "message": "BROWSER_MCP_PARSE_ERROR"})
        self.assertEqual(json.loads(self.bridge.handle_line("not json"))["error"],
                         {"code": -32700, "message": "BROWSER_MCP_PARSE_ERROR"})
        self.assertEqual(json.loads(self.bridge.handle_line("[]"))["error"],
                         {"code": -32600, "message": "BROWSER_MCP_INVALID_REQUEST"})
        self.assertEqual(self._handle({"jsonrpc": "1.0", "id": 41, "method": "ping"})["error"],
                         {"code": -32600, "message": "BROWSER_MCP_INVALID_REQUEST"})
        self.assertEqual(self._handle({"jsonrpc": "2.0", "id": 42, "method": "tools/unknown"})[
                             "error"], {"code": -32601, "message": "BROWSER_MCP_METHOD_NOT_FOUND"})
        self.assertIsNone(self._handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        oversized = self.bridge.handle_line(
            '{"jsonrpc":"2.0","id":43,"method":"ping","pad":"' + ("x" * 70_000) + '"}')
        self.assertEqual(json.loads(oversized)["error"],
                         {"code": -32002, "message": "BROWSER_MCP_MESSAGE_TOO_LARGE"})

    def test_serve_round_trips_json_lines_over_local_streams(self):
        source = io.StringIO("".join([
            _line(_request("a", "initialize", {"protocolVersion": "2024-11-05"})),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n",
            _line(_request("c", "tools/list", {})),
            _line(_request("d", "tools/call", {
                "name": "mjobs.read", "arguments": {"resource": "form_structure"},
            })),
        ]))
        sink = io.StringIO()
        self.bridge.serve(source, sink)
        lines = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual([line["id"] for line in lines], ["a", "c", "d"])
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "mjobs-browser-mcp")
        self.assertEqual([tool["name"] for tool in lines[1]["result"]["tools"]],
                         ["mjobs.read", "mjobs.navigate", "mjobs.fill"])
        self.assertIs(lines[2]["result"]["structuredContent"]["execution_available"], False)
        self.assertEqual(sink.getvalue().count("\n"), 3)

    def test_configured_private_profile_binding_is_projected_without_ids(self):
        profile = ConfiguredPrivateBrowserProfile("op-private-marker", "app-private-marker")
        adapter = MockOwnedBrowserMcpAdapter(
            capabilities=frozenset({"read_page_summary"}), policy=self.policy,
            browser_profile=profile,
        )
        bridge = LocalBrowserMcpBridge(adapter=adapter, policy=self.policy)
        response = self._handle(_request(50, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        }), bridge)
        payload = response["result"]["structuredContent"]
        self.assertEqual(payload["profile_scope"], "CONFIGURED_PRIVATE_PROFILE")
        raw = json.dumps(response)
        self.assertNotIn("op-private-marker", raw)
        self.assertNotIn("app-private-marker", raw)

    def test_standalone_main_is_disabled_by_default_and_opt_in_is_explicit(self):
        output, error = io.StringIO(), io.StringIO()
        code = main([], environ={}, stdin=io.StringIO(""), stdout=output, stderr=error)
        self.assertEqual(code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "BROWSER_MCP_DISABLED\n")

        env = {
            "MJOBS_BROWSER_MCP_ENABLED": "1",
            "MJOBS_BROWSER_MCP_PROFILE_KIND": "ephemeral",
            "MJOBS_BROWSER_MCP_OPERATION_ID": "op-env-marker",
            "MJOBS_BROWSER_MCP_APPLICATION_ID": "app-env-marker",
            "MJOBS_BROWSER_MCP_CAPABILITIES": "read_page_summary,propose_contact_fill",
        }
        source = io.StringIO("".join([
            _line(_request(1, "initialize", {"protocolVersion": "2024-11-05"})),
            _line(_request(2, "tools/call", {
                "name": "mjobs.fill",
                "arguments": {"field": "first_name", "value": "SYNTHETIC:EnvSecret"},
            })),
            _line(_request(3, "tools/call", {
                "name": "mjobs.read", "arguments": {"resource": "form_structure"},
            })),
        ]))
        output, error = io.StringIO(), io.StringIO()
        code = main([], environ=env, stdin=source, stdout=output, stderr=error)
        self.assertEqual(code, 0)
        self.assertEqual(error.getvalue(), "")
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(responses), 3)
        self.assertEqual(responses[1]["result"]["structuredContent"]["operation"], "propose_fill")
        self.assertEqual(responses[2]["result"]["content"][0]["text"],
                         "BROWSER_MCP_CAPABILITY_DENIED")
        self.assertNotIn("EnvSecret", output.getvalue())
        self.assertNotIn("op-env-marker", output.getvalue())

        for overrides, expected in (
            ({"MJOBS_BROWSER_MCP_PROFILE_KIND": "shared"}, "BROWSER_MCP_PROFILE_BINDING_INVALID"),
            ({"MJOBS_BROWSER_MCP_CAPABILITIES": "shell"},
             "BROWSER_MCP_CAPABILITIES_INVALID"),
            ({"MJOBS_BROWSER_MCP_OPERATION_ID": "op-env-marker\nleak"},
             "BROWSER_MCP_PROFILE_BINDING_INVALID"),
        ):
            output, error = io.StringIO(), io.StringIO()
            code = main([], environ={**env, **overrides}, stdin=io.StringIO(""),
                        stdout=output, stderr=error)
            self.assertEqual(code, 2)
            self.assertEqual(error.getvalue(), expected + "\n")
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn("leak", error.getvalue())

    def test_real_subprocess_stdio_is_disabled_without_opt_in(self):
        root = Path(__file__).resolve().parents[2]
        base_env = {key: value for key, value in os.environ.items()
                    if not key.startswith("MJOBS_BROWSER_MCP_")}
        disabled = subprocess.run(
            [sys.executable, "-m", "services.applications.browser_mcp_bridge"],
            input=_line(_request(1, "tools/list", {})),
            capture_output=True, text=True, encoding="utf-8", cwd=root,
            env=base_env, timeout=30, check=False,
        )
        self.assertEqual(disabled.returncode, 2)
        self.assertEqual(disabled.stdout, "")
        self.assertEqual(disabled.stderr.strip(), "BROWSER_MCP_DISABLED")

        enabled_env = {
            **base_env,
            "MJOBS_BROWSER_MCP_ENABLED": "1",
            "MJOBS_BROWSER_MCP_PROFILE_KIND": "configured-private",
            "MJOBS_BROWSER_MCP_OPERATION_ID": "op-subprocess",
            "MJOBS_BROWSER_MCP_APPLICATION_ID": "app-subprocess",
            "MJOBS_BROWSER_MCP_CAPABILITIES": "navigate_fixture",
        }
        enabled = subprocess.run(
            [sys.executable, "-m", "services.applications.browser_mcp_bridge"],
            input="".join([
                _line(_request(1, "initialize", {"protocolVersion": "2024-11-05"})),
                _line(_request(2, "tools/call", {
                    "name": "mjobs.navigate",
                    "arguments": {"target": "fixture://mjobs/application/one"},
                })),
            ]),
            capture_output=True, text=True, encoding="utf-8", cwd=root,
            env=enabled_env, timeout=30, check=False,
        )
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(enabled.stderr, "")
        responses = [json.loads(line) for line in enabled.stdout.splitlines()]
        self.assertEqual(len(responses), 2)
        payload = responses[1]["result"]["structuredContent"]
        self.assertEqual(payload["operation"], "navigate_fixture")
        self.assertEqual(payload["profile_scope"], "CONFIGURED_PRIVATE_PROFILE")
        self.assertIs(payload["execution_available"], False)


if __name__ == "__main__":
    unittest.main()
