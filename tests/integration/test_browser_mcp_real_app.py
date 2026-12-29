"""Headless MCP stdio proof against the mounted MJobs app and temporary SQLite."""
import io
import json
from pathlib import Path
import threading
import time
from urllib.request import urlopen
from unittest.mock import patch

import pytest
import uvicorn
from sqlalchemy import func, select

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from services.applications.browser_mcp_bridge import main
from services.applications.browser_mcp_contract import BrowserMcpPolicy
from services.applications.browser_mcp_runtime import (
    PlaywrightFixtureSession, _local_application_origin,
)


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("origin", [
    "https://127.0.0.1:18700",
    "http://example.invalid:18700",
    "http://127.0.0.1",
    "http://127.0.0.1:18700/other",
    "http://127.0.0.1:18700?x=1",
    "http://user@127.0.0.1:18700",
])
def test_real_application_origin_rejects_non_loopback_or_non_origin(origin):
    with pytest.raises(ValueError, match="^BROWSER_MCP_CONFIGURATION_INVALID$"):
        _local_application_origin(origin)


def _rpc(request_id, method, params=None):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message, separators=(",", ":"), sort_keys=True) + "\n"


def test_stdio_bridge_reads_mounted_real_app_with_synthetic_database(tmp_path):
    web_index = ROOT / "apps" / "web" / "dist" / "index.html"
    if not web_index.is_file():
        pytest.skip("Build apps/web before the real-app browser proof")

    store = Store(f"sqlite:///{(tmp_path / 'browser-mcp-real-app.sqlite').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("PERSONAL")
    synthetic_profile = {
        "id": "synthetic-browser-mcp-402",
        "name": "Synthetic Browser MCP Profile",
        "email": "synthetic-browser-mcp-402@example.invalid",
        "facts": [],
        "answers": [],
    }
    store.save_profile(synthetic_profile)

    app = create_app(
        store, "http://127.0.0.1:1", tmp_path / "output",
        redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
    )
    api_requests = []

    @app.middleware("http")
    async def record_local_api_request(request, call_next):
        api_requests.append((request.method, request.url.path))
        return await call_next(request)

    sock = bound_browser_socket()
    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True,
    )
    sessions = []
    create_session = PlaywrightFixtureSession

    def capture_session(**kwargs):
        session = create_session(**kwargs)
        sessions.append(session)
        return session

    requests = "".join([
        _rpc(1, "initialize", {"protocolVersion": "2025-06-18"}),
        _rpc(2, "tools/list"),
        _rpc(3, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "page_summary"},
        }),
        _rpc(4, "tools/call", {
            "name": "mjobs.read", "arguments": {"resource": "form_structure"},
        }),
        _rpc(5, "tools/call", {
            "name": "mjobs.navigate",
            "arguments": {"target": "fixture://mjobs/"},
        }),
        _rpc(6, "tools/call", {
            "name": "mjobs.fill",
            "arguments": {"field": "first_name", "value": "SYNTHETIC:NoForm"},
        }),
    ])
    output, errors = io.StringIO(), io.StringIO()
    environment = {
        "MJOBS_BROWSER_MCP_ENABLED": "1",
        "MJOBS_BROWSER_MCP_RUNTIME": "fixture",
        "MJOBS_BROWSER_MCP_PROFILE_KIND": "ephemeral",
        "MJOBS_BROWSER_MCP_OPERATION_ID": "op-real-app-402",
        "MJOBS_BROWSER_MCP_APPLICATION_ID": "synthetic-browser-mcp-402",
        "MJOBS_BROWSER_MCP_APPLICATION_ORIGIN": origin,
        "MJOBS_BROWSER_MCP_CAPABILITIES": (
            "read_page_summary,read_form_structure,navigate_fixture,propose_contact_fill"
        ),
    }
    try:
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                pytest.fail("Temporary SQLite MJobs app did not start")
            time.sleep(0.02)

        with urlopen(origin + "/profiles", timeout=5) as response:
            payload = json.load(response)
        assert [profile["id"] for profile in payload["profiles"]] == [
            "synthetic-browser-mcp-402",
        ]

        with patch(
            "services.applications.browser_mcp_runtime.PlaywrightFixtureSession",
            side_effect=capture_session,
        ):
            assert main([], environ=environment, stdin=io.StringIO(requests),
                        stdout=output, stderr=errors) == 0

        assert errors.getvalue() == ""
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        assert len(responses) == 6
        assert responses[0]["result"]["serverInfo"]["name"] == "mjobs-browser-mcp"
        tools = {item["name"] for item in responses[1]["result"]["tools"]}
        assert tools == {"mjobs.read", "mjobs.navigate", "mjobs.fill"}

        assert "structuredContent" in responses[2]["result"], responses[2]
        summary = responses[2]["result"]["structuredContent"]["observation"]
        assert summary["page_path"] == "/application/contact"
        assert summary["title"] == "MJobs · Local workspace"
        assert summary["form_count"] == 0
        assert responses[3]["result"]["structuredContent"]["observation"]["status"] == "UNKNOWN"
        assert responses[4]["result"]["structuredContent"]["execution_available"] is False
        assert responses[5]["result"]["content"][0]["text"] == "BROWSER_MCP_FIELD_NOT_ALLOWED"
        assert "Synthetic Browser MCP Profile" not in output.getvalue()
        assert "SYNTHETIC:NoForm" not in output.getvalue()
        assert any(path == "/profiles" for _, path in api_requests)
        assert sessions and sessions[0]._blocked is False
        assert store.profiles()[0]["id"] == "synthetic-browser-mcp-402"
        with store.engine.connect() as connection:
            from packages.persistence import models as m
            assert connection.execute(
                select(func.count()).select_from(m.applications),
            ).scalar_one() == 0
    finally:
        server.should_exit = True
        if thread.is_alive():
            thread.join(timeout=10)
        sock.close()
        store.engine.dispose()
        assert not thread.is_alive(), "Temporary MJobs app server did not stop"
