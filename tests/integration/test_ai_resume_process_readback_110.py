"""Resume configuration and draft attribution survive separate CLI processes."""

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.integration import test_ai_resume_fact_trace as resume_fixture


def test_resume_cli_reads_current_and_historical_synthetic_models_in_new_processes():
    case = resume_fixture.AIResumeTests(methodName="runTest")
    case.setUp()
    try:
        draft = case.request()
        assert len(case.provider.calls) == 1
        assert case.provider.calls[0]["model"] == "fixture-model"
        case.store.save_ai_task_settings("fixture", {
            "resume_tailoring": {"provider": "openai-compatible", "model": "synthetic-current"},
            "cover_letters": {"provider": "openai-compatible", "model": "synthetic-other-task"},
        })
        case.store.engine.dispose()

        # Pass only the local fixture URL and process essentials, not provider credentials.
        env = {name: os.environ[name] for name in (
            "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "PYTHONPATH",
        ) if name in os.environ}
        env["MJOBS_DATABASE_URL"] = case.url
        env["PYTHONNOUSERSITE"] = "1"
        root = Path(__file__).resolve().parents[2]

        def invoke(*args):
            result = subprocess.run(
                [sys.executable, "-m", "cli.ai_resume", *args], cwd=root,
                env=env, capture_output=True, text=True, timeout=30, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        context = invoke("context", "--profile-id", "fixture", "--job-id", "ai-resume-job",
                         "--output-dir", str(case.output))
        assert (context["provider"], context["model"]) == ("openai-compatible", "synthetic-current")
        review = invoke("review", "--profile-id", "fixture", "--draft-id", draft["draft_id"],
                        "--output-dir", str(case.output))
        assert review["sha256"] == draft["sha256"]
        assert (review["task"], review["provider"], review["model"]) == (
            "resume_tailoring", "openai-compatible", "fixture-model",
        )
        assert review["state"] == "REVIEW_REQUIRED"
        assert len(case.provider.calls) == 1
        case.assert_no_documents()
    finally:
        case.tearDown()
