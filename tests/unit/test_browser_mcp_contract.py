"""The optional browser MCP contract is closed, offline, and non-executing."""
import unittest

from services.applications.browser_mcp_contract import (
    BrowserMcpPolicy, BrowserMcpRequest, InMemoryBrowserMcpTransport,
    BrowserMcpProposal, MockOwnedBrowserMcpAdapter, proposal_payload,
    tool_schemas, validate_tool_call,
)
from services.applications.application_adapter import (
    ConfiguredPrivateBrowserProfile, OperationEphemeralBrowserProfile,
)


class BrowserMcpContractTests(unittest.TestCase):
    def setUp(self):
        self.policy = BrowserMcpPolicy(enabled=True)

    def test_disabled_by_default_and_unknown_tools_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_DISABLED$"):
            validate_tool_call("mjobs.read", {"resource": "page_summary"})
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_DISABLED$"):
            validate_tool_call("mjobs.read", {"resource": "page_summary"},
                               policy=BrowserMcpPolicy(enabled=1))
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_TOOL_INVALID$"):
            validate_tool_call("browser.evaluate", {"script": "1+1"}, policy=self.policy)

    def test_schemas_are_closed_named_and_fresh(self):
        schemas = tool_schemas()
        self.assertEqual(set(schemas), {"mjobs.read", "mjobs.navigate", "mjobs.fill"})
        self.assertTrue(all(schema["additionalProperties"] is False for schema in schemas.values()))
        schemas["mjobs.read"]["properties"].clear()
        self.assertIn("resource", tool_schemas()["mjobs.read"]["properties"])

    def test_read_returns_only_review_required_proposal(self):
        result = validate_tool_call("mjobs.read", {"resource": "form_structure"}, policy=self.policy)
        self.assertEqual(result.operation, "read_fixture_summary")
        self.assertTrue(result.review_required)
        self.assertFalse(result.execution_available)

    def test_navigation_is_fixture_only_and_never_executes(self):
        result = validate_tool_call("mjobs.navigate", {"target": "fixture://mjobs/application/one"},
                                    policy=self.policy)
        self.assertEqual(result.operation, "navigate_fixture")
        self.assertFalse(result.execution_available)
        for target in (
            "https://example.com/apply", "fixture://other/path", "fixture://mjobs/path?token=x",
            "fixture://user:secret@mjobs/path", "fixture://mjobs/path#private",
        ):
            with self.subTest(target=target), self.assertRaisesRegex(
                    ValueError, "^BROWSER_MCP_FIXTURE_TARGET_REQUIRED$"):
                validate_tool_call("mjobs.navigate", {"target": target}, policy=self.policy)

    def test_fill_accepts_synthetic_values_only_and_redacts_value(self):
        result = validate_tool_call("mjobs.fill", {
            "field": "first_name", "value": "SYNTHETIC:Alex",
        }, policy=self.policy)
        self.assertEqual(result.operation, "propose_fill")
        self.assertTrue(result.review_required)
        self.assertFalse(result.execution_available)
        self.assertIsNone(getattr(result, "value", None))
        self.assertEqual(len(result.value_sha256), 64)
        self.assertNotIn("Alex", repr(result))
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_SYNTHETIC_VALUE_REQUIRED$"):
            validate_tool_call("mjobs.fill", {"field": "email", "value": "person@example.com"},
                               policy=self.policy)

    def test_extra_fields_and_unsafe_policy_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_ARGUMENTS_INVALID$"):
            validate_tool_call("mjobs.read", {"resource": "page_summary", "url": "https://x"},
                               policy=self.policy)
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_POLICY_UNSAFE$"):
            validate_tool_call("mjobs.read", {"resource": "page_summary"},
                               policy=BrowserMcpPolicy(enabled=True, local_only=False))
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_POLICY_UNSAFE$"):
            validate_tool_call("mjobs.read", {"resource": "page_summary"},
                               policy=BrowserMcpPolicy(enabled=True, external_submission=True))

    def test_in_memory_transport_is_versioned_and_records_only_proposals(self):
        transport = InMemoryBrowserMcpTransport(policy=self.policy)
        reply = transport.exchange(BrowserMcpRequest(
            1, "mjobs.fill", {"field": "email", "value": "SYNTHETIC:user@example.test"},
        ))
        self.assertEqual(reply.protocol_version, 1)
        self.assertEqual(reply.proposal.operation, "propose_fill")
        self.assertEqual(transport.proposals, (reply.proposal,))
        self.assertFalse(hasattr(transport, "requests"))
        self.assertFalse(reply.proposal.execution_available)

    def test_transport_rejects_bad_versions_and_default_disabled_policy(self):
        transport = InMemoryBrowserMcpTransport(policy=self.policy)
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_PROTOCOL_VERSION_INVALID$"):
            transport.exchange(BrowserMcpRequest(
                2, "mjobs.read", {"resource": "page_summary"},
            ))
        self.assertEqual(transport.proposals, ())
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_DISABLED$"):
            InMemoryBrowserMcpTransport().exchange(BrowserMcpRequest(
                1, "mjobs.read", {"resource": "page_summary"},
            ))

    def test_mock_adapter_is_disabled_and_has_no_capabilities_by_default(self):
        adapter = MockOwnedBrowserMcpAdapter()
        self.assertEqual(adapter.capabilities, frozenset())
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_DISABLED$"):
            adapter.propose("mjobs.read", {"resource": "page_summary"})

    def test_mock_adapter_requires_explicit_narrow_capability(self):
        adapter = MockOwnedBrowserMcpAdapter(
            capabilities=frozenset({"read_page_summary"}), policy=self.policy,
            browser_profile=OperationEphemeralBrowserProfile("op-synthetic", "app-synthetic"),
        )
        proposal = adapter.propose("mjobs.read", {"resource": "page_summary"})
        self.assertEqual(proposal.operation, "read_fixture_summary")
        self.assertFalse(proposal.execution_available)
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_CAPABILITY_DENIED$"):
            adapter.propose("mjobs.read", {"resource": "form_structure"})

    def test_mock_adapter_rejects_capabilities_outside_the_named_allowlist(self):
        for capabilities in (
            frozenset({"shell"}), frozenset({"evaluate_javascript"}),
            frozenset({"filesystem_read"}), frozenset({"submit_application"}),
        ):
            with self.subTest(capabilities=capabilities), self.assertRaisesRegex(
                    ValueError, "^BROWSER_MCP_CAPABILITIES_INVALID$"):
                MockOwnedBrowserMcpAdapter(capabilities=capabilities)

    def test_enabled_adapter_requires_existing_typed_profile_binding(self):
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_PROFILE_BINDING_REQUIRED$"):
            MockOwnedBrowserMcpAdapter(policy=self.policy)
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_PROFILE_BINDING_INVALID$"):
            MockOwnedBrowserMcpAdapter(policy=self.policy, browser_profile="C:/profile")
        for profile in (
            OperationEphemeralBrowserProfile("op-synthetic", "app-synthetic"),
            ConfiguredPrivateBrowserProfile("op-synthetic", "app-synthetic"),
        ):
            with self.subTest(profile=profile.scope):
                adapter = MockOwnedBrowserMcpAdapter(
                    policy=self.policy, browser_profile=profile,
                    capabilities=frozenset({"read_page_summary"}),
                )
                proposal = adapter.propose("mjobs.read", {"resource": "page_summary"})
                self.assertFalse(proposal.execution_available)
                self.assertEqual(proposal.profile_scope, profile.scope)
                payload = proposal_payload(proposal)
                self.assertEqual(payload["profile_scope"], profile.scope)
                serialized = str(payload)
                self.assertNotIn("op-synthetic", serialized)
                self.assertNotIn("app-synthetic", serialized)

    def test_proposal_payload_is_value_free_and_review_only(self):
        result = validate_tool_call("mjobs.fill", {
            "field": "first_name", "value": "SYNTHETIC:PrivateMarker",
        }, policy=self.policy)
        payload = proposal_payload(result)
        self.assertEqual(set(payload), {
            "tool", "operation", "review_required", "execution_available", "value_sha256",
        })
        self.assertIs(payload["review_required"], True)
        self.assertIs(payload["execution_available"], False)
        self.assertNotIn("PrivateMarker", str(payload))
        for broken in (
            BrowserMcpProposal("mjobs.fill", "propose_fill", False),
            BrowserMcpProposal("mjobs.fill", "propose_fill", True, execution_available=True),
        ):
            with self.subTest(proposal=broken), self.assertRaisesRegex(
                    ValueError, "^BROWSER_MCP_PROPOSAL_INVALID$"):
                proposal_payload(broken)


if __name__ == "__main__":
    unittest.main()
