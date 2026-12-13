"""Connected synthetic proof for durable AI admission and provider dispatch."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading

from alembic import command
from alembic.config import Config
from sqlalchemy import select

import services.ai.telemetry as telemetry
from services.ai.providers.openai_compatible import AIProviderError, OpenAICompatibleProvider
from services.ai.shared_admission_store import _leases


def test_independent_default_engines_share_migrated_admission_before_provider_egress(
    tmp_path: Path, monkeypatch,
):
    """A refused request makes no HTTP call; a released owner permits the next call."""
    database_url = "sqlite:///" + (tmp_path / "shared-admission.sqlite3").as_posix()
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    monkeypatch.setenv("MJOBS_DATABASE_URL", database_url)
    monkeypatch.setenv("MJOBS_AI_SHARED_ADMISSION_REQUIRED", "true")
    monkeypatch.setenv("MJOBS_AI_RATE_LIMIT_GLOBAL", "")
    monkeypatch.setenv("MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE", "")
    command.upgrade(config, "head")

    first_request_entered = threading.Event()
    finish_first_request = threading.Event()
    requests = []

    class SyntheticHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path)
            if len(requests) == 1:
                first_request_entered.set()
                if not finish_first_request.wait(3):
                    self.send_error(504)
                    return
            body = json.dumps({"choices": [{"message": {"content": '{"ok":true}'}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SyntheticHandler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    monkeypatch.setenv("MJOBS_OPENAI_COMPATIBLE_BASE_URL",
                       f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("MJOBS_OPENAI_COMPATIBLE_API_KEY", "synthetic-test-key")

    prior_default = telemetry._DEFAULT_ENGINE
    engines = []
    try:
        telemetry._DEFAULT_ENGINE = None
        first_engine = telemetry.get_default_telemetry_engine()
        first_engine.global_concurrency_limit = 1
        engines.append(first_engine)
        telemetry._DEFAULT_ENGINE = None
        second_engine = telemetry.get_default_telemetry_engine()
        second_engine.global_concurrency_limit = 1
        engines.append(second_engine)
        assert first_engine is not second_engine
        assert first_engine.shared_admission.engine is not second_engine.shared_admission.engine

        provider = OpenAICompatibleProvider.from_environment()
        first_result = []
        first_errors = []

        def dispatch_first():
            try:
                first_result.append(provider.generate(
                    task="job_scoring", model="synthetic-model", prompt="synthetic prompt",
                    timeout_seconds=4,
                ))
            except Exception as error:  # surfaced in the test thread below
                first_errors.append(error)

        first_thread = threading.Thread(target=dispatch_first)
        first_thread.start()
        assert first_request_entered.wait(2), "first synthetic provider request did not arrive"
        with first_engine.shared_admission.engine.connect() as connection:
            first_owner = connection.execute(select(_leases.c.owner_token).where(
                _leases.c.state == "dispatched")).scalar_one()

        try:
            try:
                provider.generate(task="job_scoring", model="synthetic-model",
                                  prompt="synthetic prompt", timeout_seconds=0.2)
                raise AssertionError("second engine dispatched while the shared slot was occupied")
            except AIProviderError as error:
                assert error.code == "AI_PROVIDER_CONCURRENCY_LIMIT"
            assert requests == ["/v1/chat/completions"]
        finally:
            finish_first_request.set()
        first_thread.join(timeout=3)
        assert not first_thread.is_alive()
        assert first_errors == []
        assert first_result == ['{"ok":true}']

        with first_engine.shared_admission.engine.connect() as connection:
            assert connection.execute(select(_leases.c.state).where(
                _leases.c.owner_token == first_owner)).scalar_one() == "released"

        # The same production provider path now obtains a fresh owner and reaches only
        # the in-process synthetic endpoint after the first owner's exact release.
        assert provider.generate(task="job_scoring", model="synthetic-model",
                                 prompt="synthetic prompt", timeout_seconds=2) == '{"ok":true}'
        assert requests == ["/v1/chat/completions", "/v1/chat/completions"]
        with first_engine.shared_admission.engine.connect() as connection:
            owners = connection.execute(select(_leases.c.owner_token, _leases.c.state)).all()
        assert len(owners) == 2
        assert len({owner for owner, _state in owners}) == 2
        assert all(state == "released" for _owner, state in owners)
    finally:
        finish_first_request.set()
        first_thread.join(timeout=3) if "first_thread" in locals() else None
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        for engine in engines:
            engine.shared_admission.engine.dispose()
        telemetry._DEFAULT_ENGINE = prior_default
    assert not server_thread.is_alive()
