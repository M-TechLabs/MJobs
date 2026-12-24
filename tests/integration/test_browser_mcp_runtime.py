"""Real headless fixture page checks for the optional local browser MCP runtime."""
import io
import json

from services.applications.application_adapter import OperationEphemeralBrowserProfile
from services.applications.browser_mcp_bridge import LocalBrowserMcpBridge, main
from services.applications.browser_mcp_contract import BrowserMcpPolicy
from services.applications.browser_mcp_runtime import (
    FixtureBrowserMcpRuntime, PlaywrightFixtureSession,
)


def _request(request_id, method, params=None):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _line(message):
    return json.dumps(message, separators=(",", ":"), sort_keys=True) + "\n"


def _handle(bridge, request_id, method, params=None):
    line = bridge.handle_line(json.dumps(
        _request(request_id, method, params), separators=(",", ":")))
    return json.loads(line)


def test_real_owned_fixture_page_read_fill_and_navigation_review():
    policy = BrowserMcpPolicy(enabled=True)
    profile = OperationEphemeralBrowserProfile("op-integration", "app-integration")
    runtime = FixtureBrowserMcpRuntime(
        session_factory=lambda: PlaywrightFixtureSession(timeout_ms=10000),
        policy=policy,
        capabilities=frozenset({
            "read_page_summary", "read_form_structure",
            "navigate_fixture", "propose_contact_fill",
        }),
        browser_profile=profile,
    )
    try:
        bridge = LocalBrowserMcpBridge(adapter=runtime, policy=policy)
        initialize = _handle(bridge, 1, "initialize", {"protocolVersion": "2025-06-18"})
        assert initialize["result"]["serverInfo"]["name"] == "mjobs-browser-mcp"

        summary = _handle(bridge, 2, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        })["result"]["structuredContent"]
        assert summary["observation"]["page_path"] == "/application/contact"
        assert summary["observation"]["form_count"] == 1
        assert summary["observation"]["field_count"] == 7
        assert summary["observation"]["title"] == "MJobs local application fixture"
        assert summary["execution_available"] is False

        form = _handle(bridge, 3, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "form_structure"},
        })["result"]["structuredContent"]["observation"]
        assert form["status"] == "PASS"
        by_name = {field["name"]: field for field in form["fields"]}
        assert set(by_name) == {
            "first_name", "middle_name", "last_name", "email", "phone", "ssn", "password",
        }
        assert by_name["first_name"]["semantic_field_id"] == "first_name"
        assert by_name["email"]["semantic_field_id"] == "email"
        assert by_name["phone"]["semantic_field_id"] == "phone"
        assert by_name["ssn"]["sensitivity"] == "SENSITIVE"
        assert by_name["ssn"]["review_reason"] == "SENSITIVE_FIELD"
        assert by_name["password"]["sensitivity"] == "CREDENTIAL"
        assert by_name["password"]["review_reason"] == "CREDENTIAL_FIELD"
        assert "value" not in json.dumps(form).lower()

        secret = "SYNTHETIC:IntegrationSecret-402"
        fill = _handle(bridge, 4, "tools/call", {
            "name": "mjobs.fill",
            "arguments": {"field": "email", "value": secret},
        })
        payload = fill["result"]["structuredContent"]
        assert payload["operation"] == "propose_fill"
        assert payload["execution_available"] is False
        assert len(payload["proposal_id"]) == 64
        assert secret not in json.dumps(fill)
        active_page = runtime._session._page
        assert active_page.locator('input[name="email"]').input_value() == ""

        approved = runtime.review_proposal(
            payload["proposal_id"], reviewer_id="integration-user", approved=True)
        assert approved["result_code"] == "EXECUTED"
        assert secret not in json.dumps(approved)
        assert active_page.locator('input[name="email"]').input_value() == secret
        try:
            runtime.review_proposal(
                payload["proposal_id"], reviewer_id="integration-user", approved=True)
        except ValueError as error:
            assert str(error) == "BROWSER_MCP_PROPOSAL_ALREADY_REVIEWED"
        else:
            raise AssertionError("replayed review unexpectedly executed")

        navigate = _handle(bridge, 5, "tools/call", {
            "name": "mjobs.navigate",
            "arguments": {"target": "fixture://mjobs/application/review"},
        })
        nav_payload = navigate["result"]["structuredContent"]
        assert nav_payload["operation"] == "navigate_fixture"
        assert nav_payload["execution_available"] is False
        before = _handle(bridge, 6, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        })["result"]["structuredContent"]["observation"]
        assert before["page_path"] == "/application/contact"
        nav_result = runtime.review_proposal(
            nav_payload["proposal_id"], reviewer_id="integration-user", approved=True)
        assert nav_result["result_code"] == "EXECUTED"
        after = _handle(bridge, 7, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        })["result"]["structuredContent"]["observation"]
        assert after["page_path"] == "/application/review"
        assert after["form_count"] == 0
        no_form = _handle(bridge, 8, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "form_structure"},
        })["result"]["structuredContent"]["observation"]
        assert no_form["status"] == "UNKNOWN"
        assert no_form["reason"] == "NO_FORM"

        bad_target = _handle(bridge, 9, "tools/call", {
            "name": "mjobs.navigate",
            "arguments": {"target": "fixture://mjobs/application/not-allowed"},
        })
        assert bad_target["result"]["content"][0]["text"] == "BROWSER_MCP_TARGET_NOT_ALLOWED"
        bad_value = _handle(bridge, 10, "tools/call", {
            "name": "mjobs.fill",
            "arguments": {"field": "email", "value": "person@example.test"},
        })
        assert bad_value["result"]["content"][0]["text"] == "BROWSER_MCP_SYNTHETIC_VALUE_REQUIRED"
    finally:
        runtime.close()


def test_standalone_stdio_entrypoint_uses_real_fixture_runtime_when_opted_in():
    env = {
        "MJOBS_BROWSER_MCP_ENABLED": "1",
        "MJOBS_BROWSER_MCP_RUNTIME": "fixture",
        "MJOBS_BROWSER_MCP_PROFILE_KIND": "ephemeral",
        "MJOBS_BROWSER_MCP_OPERATION_ID": "op-stdio",
        "MJOBS_BROWSER_MCP_APPLICATION_ID": "app-stdio",
        "MJOBS_BROWSER_MCP_CAPABILITIES": "read_page_summary,read_form_structure",
    }
    source = io.StringIO("".join([
        _line(_request(1, "initialize", {"protocolVersion": "2024-11-05"})),
        _line(_request(2, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        })),
        _line(_request(3, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "form_structure"},
        })),
        _line(_request(4, "tools/call", {
            "name": "mjobs.fill",
            "arguments": {"field": "first_name", "value": "SYNTHETIC:StdioSecret"},
        })),
    ]))
    output, error = io.StringIO(), io.StringIO()
    code = main([], environ=env, stdin=source, stdout=output, stderr=error)
    assert code == 0, error.getvalue()
    assert error.getvalue() == ""
    responses = [json.loads(line) for line in output.getvalue().splitlines()]
    assert len(responses) == 4
    assert responses[0]["result"]["serverInfo"]["name"] == "mjobs-browser-mcp"
    summary = responses[1]["result"]["structuredContent"]["observation"]
    assert summary["page_path"] == "/application/contact"
    assert summary["form_count"] == 1
    form = responses[2]["result"]["structuredContent"]["observation"]
    assert form["status"] == "PASS"
    assert any(field["name"] == "email" for field in form["fields"])
    assert responses[3]["result"]["content"][0]["text"] == "BROWSER_MCP_CAPABILITY_DENIED"
    assert "StdioSecret" not in output.getvalue()
