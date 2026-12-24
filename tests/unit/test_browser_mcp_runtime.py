"""Owned local fixture runtime and single-use review gating for MCP tools."""
import io
import json
import unittest

from services.applications.application_adapter import OperationEphemeralBrowserProfile
from services.applications.browser_mcp_bridge import LocalBrowserMcpBridge, main
from services.applications.browser_mcp_contract import (
    BrowserMcpPolicy, BrowserMcpProposal, proposal_payload,
)
from services.applications.browser_mcp_runtime import FixtureBrowserMcpRuntime


CONTACT_FIELDS = [
    {
        "index": 0, "tag": "input", "name": "first_name", "id": "first_name",
        "input_type": "text", "semantic_field_id": "first_name",
        "semantic_classification": "standard", "sensitivity": "STANDARD",
        "offline_eligible": True, "ambiguous": False, "review_reason": None,
    },
    {
        "index": 1, "tag": "input", "name": "email", "id": "email",
        "input_type": "email", "semantic_field_id": "email",
        "semantic_classification": "standard", "sensitivity": "STANDARD",
        "offline_eligible": False, "ambiguous": False, "review_reason": None,
    },
    {
        "index": 2, "tag": "input", "name": "ssn", "id": "ssn",
        "input_type": "text", "semantic_field_id": None,
        "semantic_classification": None, "sensitivity": "SENSITIVE",
        "offline_eligible": False, "ambiguous": False,
        "review_reason": "SENSITIVE_FIELD",
    },
    {
        "index": 3, "tag": "input", "name": "password", "id": "password",
        "input_type": "password", "semantic_field_id": None,
        "semantic_classification": None, "sensitivity": "CREDENTIAL",
        "offline_eligible": False, "ambiguous": False,
        "review_reason": "CREDENTIAL_FIELD",
    },
]


class FakeFixtureSession:
    def __init__(self):
        self.path = "/application/contact"
        self.navigate_calls = []
        self.fill_calls = []
        self.closed = False

    def page_path(self):
        return self.path

    def validate_target(self, target):
        if target == "fixture://mjobs/application/contact":
            return "/application/contact"
        if target == "fixture://mjobs/application/review":
            return "/application/review"
        raise ValueError("BROWSER_MCP_TARGET_NOT_ALLOWED")

    def page_summary(self):
        if self.path == "/application/contact":
            return {
                "kind": "page_summary",
                "page_path": self.path,
                "fixture_url": "fixture://mjobs" + self.path,
                "title": "MJobs local application fixture",
                "form_count": 1,
                "field_count": len(CONTACT_FIELDS),
            }
        return {
            "kind": "page_summary",
            "page_path": self.path,
            "fixture_url": "fixture://mjobs" + self.path,
            "title": "MJobs local review fixture",
            "form_count": 0,
            "field_count": 0,
        }

    def form_structure(self):
        if self.path == "/application/contact":
            return {
                "kind": "form_structure",
                "page_path": self.path,
                "fixture_url": "fixture://mjobs" + self.path,
                "status": "PASS",
                "reason": None,
                "fields": [dict(field) for field in CONTACT_FIELDS],
            }
        return {
            "kind": "form_structure",
            "page_path": self.path,
            "fixture_url": "fixture://mjobs" + self.path,
            "status": "UNKNOWN",
            "reason": "NO_FORM",
            "fields": [],
        }

    def field_exists(self, field_name):
        return self.path == "/application/contact" and field_name in {
            "first_name", "last_name", "email", "phone"}

    def navigate(self, path):
        self.navigate_calls.append(path)
        self.path = path

    def fill(self, field_name, value):
        self.fill_calls.append((field_name, value))

    def close(self):
        self.closed = True


def _request(request_id, method, params=None):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


class BrowserMcpRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.policy = BrowserMcpPolicy(enabled=True)
        self.profile = OperationEphemeralBrowserProfile("op-runtime", "app-runtime")
        self.session = FakeFixtureSession()
        self.capabilities = frozenset({
            "read_page_summary", "read_form_structure",
            "navigate_fixture", "propose_contact_fill",
        })
        self.runtime = FixtureBrowserMcpRuntime(
            session=self.session, policy=self.policy,
            capabilities=self.capabilities, browser_profile=self.profile,
        )
        self.bridge = LocalBrowserMcpBridge(adapter=self.runtime, policy=self.policy)

    def _handle(self, message, bridge=None):
        active = self.bridge if bridge is None else bridge
        line = active.handle_line(json.dumps(message, separators=(",", ":")))
        return None if line is None else json.loads(line)

    def _call(self, request_id, name, arguments):
        return self._handle(_request(request_id, "tools/call", {
            "name": name, "arguments": arguments,
        }))

    def test_read_tools_execute_bounded_value_free_dom_reads(self):
        summary = self._call(1, "mjobs.read", {"resource": "page_summary"})
        self.assertFalse(summary["result"]["isError"])
        payload = summary["result"]["structuredContent"]
        self.assertEqual(payload["operation"], "read_fixture_summary")
        self.assertEqual(payload["profile_scope"], "OPERATION_EPHEMERAL_FIXTURE")
        self.assertEqual(payload["observation"], {
            "kind": "page_summary",
            "page_path": "/application/contact",
            "fixture_url": "fixture://mjobs/application/contact",
            "title": "MJobs local application fixture",
            "form_count": 1,
            "field_count": 4,
        })
        serialized = json.dumps(summary)
        self.assertNotIn("op-runtime", serialized)
        self.assertNotIn("app-runtime", serialized)

        form = self._call(2, "mjobs.read", {"resource": "form_structure"})
        self.assertFalse(form["result"]["isError"])
        observation = form["result"]["structuredContent"]["observation"]
        self.assertEqual(observation["status"], "PASS")
        self.assertEqual(observation["page_path"], "/application/contact")
        fields = observation["fields"]
        self.assertEqual([field["name"] for field in fields],
                         ["first_name", "email", "ssn", "password"])
        self.assertEqual(fields[2]["review_reason"], "SENSITIVE_FIELD")
        self.assertEqual(fields[3]["review_reason"], "CREDENTIAL_FIELD")
        self.assertNotIn("value", json.dumps(observation).lower())

    def test_consequential_tools_only_propose_until_reviewed_and_are_single_use(self):
        secret = "SYNTHETIC:RuntimeSecretMarker-402"
        fill = self._call(10, "mjobs.fill", {
            "field": "first_name", "value": secret,
        })
        self.assertFalse(fill["result"]["isError"])
        payload = fill["result"]["structuredContent"]
        self.assertEqual(payload["operation"], "propose_fill")
        self.assertIs(payload["execution_available"], False)
        self.assertEqual(len(payload["proposal_id"]), 64)
        self.assertNotIn(secret, json.dumps(fill))
        self.assertNotIn("RuntimeSecretMarker", json.dumps(fill))
        self.assertEqual(self.session.fill_calls, [])

        rejected = self.runtime.review_proposal(
            payload["proposal_id"], reviewer_id="local-reviewer", approved=False)
        self.assertEqual(rejected["result_code"], "USER_REJECTED")
        self.assertEqual(self.session.fill_calls, [])
        with self.assertRaisesRegex(
                ValueError, "^BROWSER_MCP_PROPOSAL_ALREADY_REVIEWED$"):
            self.runtime.review_proposal(
                payload["proposal_id"], reviewer_id="local-reviewer", approved=True)
        self.assertEqual(self.session.fill_calls, [])

        second = self._call(11, "mjobs.fill", {
            "field": "email", "value": secret,
        })["result"]["structuredContent"]
        executed = self.runtime.review_proposal(
            second["proposal_id"], reviewer_id="local-reviewer", approved=True)
        self.assertEqual(executed["result_code"], "EXECUTED")
        self.assertEqual(self.session.fill_calls, [("email", secret)])
        self.assertNotIn(secret, json.dumps(executed))
        self.assertNotIn("RuntimeSecretMarker", json.dumps(executed))
        with self.assertRaisesRegex(
                ValueError, "^BROWSER_MCP_PROPOSAL_ALREADY_REVIEWED$"):
            self.runtime.review_proposal(
                second["proposal_id"], reviewer_id="local-reviewer", approved=True)
        self.assertEqual(len(self.session.fill_calls), 1)

        navigate = self._call(12, "mjobs.navigate", {
            "target": "fixture://mjobs/application/review",
        })
        nav_payload = navigate["result"]["structuredContent"]
        self.assertEqual(nav_payload["operation"], "navigate_fixture")
        self.assertIs(nav_payload["execution_available"], False)
        self.assertEqual(self.session.navigate_calls, [])
        self.assertEqual(self.session.page_path(), "/application/contact")
        result = self.runtime.review_proposal(
            nav_payload["proposal_id"], reviewer_id="local-reviewer", approved=True)
        self.assertEqual(result["result_code"], "EXECUTED")
        self.assertEqual(self.session.navigate_calls, ["/application/review"])
        read = self._call(13, "mjobs.read", {"resource": "page_summary"})
        self.assertEqual(
            read["result"]["structuredContent"]["observation"]["page_path"],
            "/application/review")
        form = self._call(14, "mjobs.read", {"resource": "form_structure"})
        self.assertEqual(
            form["result"]["structuredContent"]["observation"]["reason"], "NO_FORM")

    def test_stale_and_invalid_reviews_never_mutate_the_page(self):
        stale = self._call(20, "mjobs.fill", {
            "field": "first_name", "value": "SYNTHETIC:Stale",
        })["result"]["structuredContent"]
        nav = self._call(21, "mjobs.navigate", {
            "target": "fixture://mjobs/application/review",
        })["result"]["structuredContent"]
        self.runtime.review_proposal(
            nav["proposal_id"], reviewer_id="reviewer", approved=True)
        result = self.runtime.review_proposal(
            stale["proposal_id"], reviewer_id="reviewer", approved=True)
        self.assertEqual(result["result_code"], "PROPOSAL_STALE")
        self.assertEqual(self.session.fill_calls, [])
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_REVIEW_INVALID$"):
            self.runtime.review_proposal("not-an-id", reviewer_id="reviewer", approved=True)
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_REVIEW_INVALID$"):
            self.runtime.review_proposal("0" * 64, reviewer_id="", approved=True)
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_PROPOSAL_UNAVAILABLE$"):
            self.runtime.review_proposal("0" * 64, reviewer_id="reviewer", approved=True)

    def test_denied_capabilities_targets_fields_and_policies_fail_closed(self):
        limited = FixtureBrowserMcpRuntime(
            session=FakeFixtureSession(), policy=self.policy,
            capabilities=frozenset({"read_page_summary"}),
            browser_profile=self.profile,
        )
        limited_bridge = LocalBrowserMcpBridge(adapter=limited, policy=self.policy)
        denied = self._handle(_request(30, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "form_structure"},
        }), limited_bridge)
        self.assertEqual(denied["result"]["content"][0]["text"],
                         "BROWSER_MCP_CAPABILITY_DENIED")
        denied_nav = self._handle(_request(31, "tools/call", {
            "name": "mjobs.navigate",
            "arguments": {"target": "fixture://mjobs/application/review"},
        }), limited_bridge)
        self.assertEqual(denied_nav["result"]["content"][0]["text"],
                         "BROWSER_MCP_CAPABILITY_DENIED")

        bad_target = self._call(32, "mjobs.navigate", {
            "target": "fixture://mjobs/application/not-allowed",
        })
        self.assertEqual(bad_target["result"]["content"][0]["text"],
                         "BROWSER_MCP_TARGET_NOT_ALLOWED")
        missing_field = self._call(33, "mjobs.fill", {
            "field": "middle_name", "value": "SYNTHETIC:Missing",
        })
        self.assertEqual(missing_field["result"]["content"][0]["text"],
                         "BROWSER_MCP_FIELD_NOT_ALLOWED")
        with self.assertRaisesRegex(
                ValueError, "^BROWSER_MCP_CAPABILITIES_INVALID$"):
            FixtureBrowserMcpRuntime(
                session=FakeFixtureSession(), policy=self.policy,
                capabilities=frozenset({"shell"}), browser_profile=self.profile)
        with self.assertRaisesRegex(
                ValueError, "^BROWSER_MCP_PROFILE_BINDING_REQUIRED$"):
            FixtureBrowserMcpRuntime(
                session=FakeFixtureSession(), policy=self.policy,
                capabilities=self.capabilities)
        with self.assertRaisesRegex(
                ValueError, "^BROWSER_MCP_PROFILE_BINDING_INVALID$"):
            FixtureBrowserMcpRuntime(
                session=FakeFixtureSession(), policy=self.policy,
                capabilities=self.capabilities, browser_profile="private")

    def test_standalone_runtime_configuration_fails_closed_before_browser_launch(self):
        base = {
            "MJOBS_BROWSER_MCP_ENABLED": "1",
            "MJOBS_BROWSER_MCP_RUNTIME": "fixture",
            "MJOBS_BROWSER_MCP_PROFILE_KIND": "ephemeral",
            "MJOBS_BROWSER_MCP_OPERATION_ID": "op-runtime",
            "MJOBS_BROWSER_MCP_APPLICATION_ID": "app-runtime",
            "MJOBS_BROWSER_MCP_CAPABILITIES": "read_page_summary",
        }
        for overrides, expected in (
            ({"MJOBS_BROWSER_MCP_RUNTIME": "unknown"},
             "BROWSER_MCP_CONFIGURATION_INVALID"),
            ({"MJOBS_BROWSER_MCP_PROFILE_KIND": "configured-private"},
             "BROWSER_MCP_PROFILE_BINDING_INVALID"),
            ({"MJOBS_BROWSER_MCP_CAPABILITIES": "shell"},
             "BROWSER_MCP_CAPABILITIES_INVALID"),
        ):
            with self.subTest(expected=expected):
                output, error = io.StringIO(), io.StringIO()
                code = main([], environ={**base, **overrides},
                            stdin=io.StringIO(""), stdout=output, stderr=error)
                self.assertEqual(code, 2)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(error.getvalue(), expected + "\n")

    def test_observation_payload_rejects_extra_or_unbounded_data(self):
        good = {
            "kind": "page_summary",
            "page_path": "/application/contact",
            "fixture_url": "fixture://mjobs/application/contact",
            "title": "Fixture",
            "form_count": 1,
            "field_count": 2,
        }
        proposal = BrowserMcpProposal(
            "mjobs.read", "read_fixture_summary", True,
            profile_scope="OPERATION_EPHEMERAL_FIXTURE", observation=good)
        payload = proposal_payload(proposal)
        self.assertEqual(payload["observation"], good)
        payload["observation"]["title"] = "mutated"
        self.assertEqual(proposal.observation["title"], "Fixture")

        for broken in (
            {**good, "value": "SYNTHETIC:Leak"},
            {**good, "page_path": "/application/../secret"},
            {**good, "fixture_url": "fixture://mjobs/other"},
            {**good, "form_count": True},
            {**good, "title": "x" * 201},
            {"kind": "form_structure", "page_path": "/application/contact",
             "fixture_url": "fixture://mjobs/application/contact",
             "status": "PASS", "reason": None, "fields": [{"name": "x"}]},
        ):
            with self.subTest(broken=list(broken)):
                with self.assertRaisesRegex(
                        ValueError, "^BROWSER_MCP_PROPOSAL_INVALID$"):
                    proposal_payload(BrowserMcpProposal(
                        "mjobs.read", "read_fixture_summary", True,
                        observation=broken))
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_PROPOSAL_INVALID$"):
            proposal_payload(BrowserMcpProposal(
                "mjobs.fill", "propose_fill", True, observation=good))
        with self.assertRaisesRegex(ValueError, "^BROWSER_MCP_PROPOSAL_INVALID$"):
            proposal_payload(BrowserMcpProposal(
                "mjobs.navigate", "navigate_fixture", True, proposal_id="XYZ"))


if __name__ == "__main__":
    unittest.main()
