"""Worker startup must preload modules the outbox thread imports before forking."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


class WorkerForkImportPreloadTests(unittest.TestCase):
    def test_dispatcher_lazy_imports_are_loaded_before_thread_and_rq_start(self):
        program = textwrap.dedent(
            """
            import json, os, sys
            from unittest.mock import Mock, patch
            import workers.main as entry
            from workers.operations import CATEGORIES

            lazy = list(entry._DISPATCHER_LAZY_IMPORTS)
            expected = (
                "workers.browser_quiet_hours",
                "services.matching.preparation_priority",
                "services.company_discovery.monitoring",
                "services.company_discovery.fixture_monitoring",
                "services.applications.run_requests",
                "services.applications.supporting_documents",
                "services.applications.state_machine",
                "services.documents.archive_store",
                "services.ai.durable_evaluation",
                "workers.retries",
                "workers.application_form_review",
            )
            observed = []

            class RecordingThread:
                def __init__(self, *, target, daemon):
                    self.target = target
                    self.daemon = daemon

                def start(self):
                    observed.append({
                        "declared": {name: name in sys.modules for name in lazy},
                        "required": {name: name in sys.modules for name in expected},
                    })

                def join(self, timeout=None):
                    pass

            store, redis, worker, stopped = Mock(), Mock(), Mock(), Mock()
            store.engine = Mock()
            environment = {
                "MJOBS_DATABASE_URL": "sqlite:///unused-worker-preload.db",
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_WORKER_QUEUE": "mjobs-discovery",
                "MJOBS_OPERATION_MODE": "FIXTURE",
                **{"MJOBS_" + category.upper() + "_CONCURRENCY": "1"
                   for category in CATEGORIES},
            }
            with patch.dict(os.environ, environment, clear=True), \\
                    patch("workers.main.Store", return_value=store), \\
                    patch("workers.main.Redis.from_url", return_value=redis), \\
                    patch("workers.main.Worker", return_value=worker), \\
                    patch("workers.main.threading.Event", return_value=stopped), \\
                    patch("workers.main.threading.Thread", RecordingThread), \\
                    patch("workers.main.timeout"), \\
                    patch("workers.main.category_limit"), \\
                    patch("workers.main.configured_extension_registry_module",
                          return_value=None), \\
                    patch("workers.main.configured_source_registry"), \\
                    patch("workers.main.configured_application_registry"), \\
                    patch("workers.main.configure_operation_logger"):
                entry.main()
            print(json.dumps({
                "observed": observed,
                "work_called": worker.work.call_count,
            }))
            """
        )
        environment = dict(os.environ)
        environment["PYTHONPATH"] = os.pathsep.join(filter(None, (
            str(REPOSITORY_ROOT), environment.get("PYTHONPATH"))))
        completed = subprocess.run(
            [sys.executable, "-c", program],
            cwd=REPOSITORY_ROOT, env=environment, capture_output=True,
            text=True, timeout=60, check=False,
        )
        self.assertEqual(completed.returncode, 0,
                         completed.stdout + completed.stderr)
        result = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(len(result["observed"]), 1)
        expected = {
            "workers.browser_quiet_hours": True,
            "services.matching.preparation_priority": True,
            "services.company_discovery.monitoring": True,
            "services.company_discovery.fixture_monitoring": True,
            "services.applications.run_requests": True,
            "services.applications.supporting_documents": True,
            "services.applications.state_machine": True,
            "services.documents.archive_store": True,
            "services.ai.durable_evaluation": True,
            "workers.retries": True,
            "workers.application_form_review": True,
        }
        self.assertEqual(result["observed"][0]["declared"], expected)
        self.assertEqual(result["observed"][0]["required"], expected)
        self.assertEqual(result["work_called"], 1)


if __name__ == "__main__":
    unittest.main()
