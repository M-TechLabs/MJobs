"""Opt-in Chromium proof for the bounded live BrowserCollection diagnostic rerun."""
from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.collect import configure_source
from tests.browser.test_agent_browser_run_budget_403 import (
    build_jsonld_posting_html,
    start_loopback_collection_fixture,
)
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class BrowserDiagnosticLiveRerun403Tests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get("MJOBS_BROWSER_BUDGET_403_LIVE") == "1",
        "set MJOBS_BROWSER_BUDGET_403_LIVE=1 only in a coordinated Chromium slot",
    )
    def test_live_diagnostic_rerun_is_bounded_profile_owned_and_non_authoritative(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-browser-diagnostic-403-") as temp:
            root = Path(temp)
            database_url = f"sqlite:///{(root / 'browser-diagnostic.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(deepcopy(PROFILE))
            store.save_profile({**deepcopy(PROFILE), "id": "other", "name": "Other Profile"})
            cleanup = ExitStack()
            cleanup.callback(lambda: store.engine.dispose())
            try:
                fixture, origin = start_loopback_collection_fixture(cleanup)
                fixture["root"] = build_jsonld_posting_html(
                    "live-diagnostic-parent-1", origin,
                    title="Synthetic Systems Engineer", next_href="/next",
                )
                fixture["next"] = build_jsonld_posting_html(
                    "live-diagnostic-parent-2", origin,
                    title="Synthetic Platform Engineer",
                )
                environment = {
                    "MJOBS_DATABASE_URL": database_url,
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                    "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                    "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                    "MJOBS_OPERATION_TIMEOUT": "30",
                    "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({"fixture-browser": origin}),
                }
                with patch.dict(os.environ, environment):
                    source_id = configure_source(store, "fixture-browser", provider="browser", request_timeout=4)
                    request = {
                        "profile_id": "fixture",
                        "source_id": source_id,
                        "max_pages": 2,
                        "collection_contract": {
                            "expected_count": 2,
                            "tail_key": "id",
                            "expected_tail": "live-diagnostic-parent-2",
                            "required_item_fields": ["id", "position", "company"],
                        },
                    }
                    with TestClient(create_app(
                            store, "http://127.0.0.1:1", root,
                            operation_mode="FIXTURE")) as client:
                        admitted = client.post("/discovery", json=request)
                    self.assertEqual(admitted.status_code, 202, admitted.text)
                    parent_id = admitted.json()["operation_id"]
                    parent_result = execute_operation(parent_id)
                    self.assertEqual(parent_result["status"], "COMPLETED", parent_result)
                    self.assertEqual(fixture["requests"], {"/": 1, "/next": 1})

                    def snapshot_parent_and_products():
                        with store.engine.connect() as connection:
                            parent = dict(connection.execute(select(m.operations).where(
                                m.operations.c.id == parent_id)).mappings().one())
                            receipt = [dict(row) for row in connection.execute(select(m.audit).where(
                                m.audit.c.entity_id == parent_id,
                                m.audit.c.action.in_(("OPERATION_ATTEMPT_FINISHED", "OPERATION_DEAD_LETTERED")),
                            )).mappings()]
                            jobs = [dict(row) for row in connection.execute(select(m.jobs).order_by(m.jobs.c.id)).mappings()]
                            postings = [dict(row) for row in connection.execute(select(m.postings).order_by(m.postings.c.id)).mappings()]
                            sources = [dict(row) for row in connection.execute(select(m.job_sources).order_by(m.job_sources.c.id)).mappings()]
                        return parent, receipt, jobs, postings, sources

                    before = snapshot_parent_and_products()
                    params = deepcopy(before[0]["params"])
                    valid_binding = deepcopy(params["browser_admission_binding"])
                    with TestClient(create_app(
                            store, "http://127.0.0.1:1", root,
                            operation_mode="FIXTURE")) as client:
                        foreign = client.post(
                            f"/profiles/other/collections/{parent_id}/diagnostic-reruns",
                            json={"request_id": "foreign-profile"},
                        )
                        self.assertEqual(foreign.status_code, 404)
                        params["browser_admission_binding"]["digest"] = "0" * 64
                        with store.engine.begin() as connection:
                            connection.execute(update(m.operations).where(
                                m.operations.c.id == parent_id).values(params=params))
                        altered = client.post(
                            f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                            json={"request_id": "altered-binding"},
                        )
                        self.assertEqual(altered.status_code, 409)
                        self.assertEqual(fixture["requests"], {"/": 1, "/next": 1})
                        params["browser_admission_binding"] = valid_binding
                        with store.engine.begin() as connection:
                            connection.execute(update(m.operations).where(
                                m.operations.c.id == parent_id).values(params=params))
                        queued = client.post(
                            f"/profiles/fixture/collections/{parent_id}/diagnostic-reruns",
                            json={"request_id": "live-diagnostic"},
                        )
                        self.assertEqual(queued.status_code, 202, queued.text)
                        child_id = queued.json()["operation_id"]
                        self.assertEqual(execute_operation(child_id)["status"], "COMPLETED")

                    store.engine.dispose()
                    store = Store(database_url)
                    with TestClient(create_app(
                            store, "http://127.0.0.1:1", root,
                            operation_mode="FIXTURE")) as client:
                        detail_response = client.get(
                            f"/profiles/fixture/diagnostic-reruns/{child_id}")
                        self.assertEqual(detail_response.status_code, 200, detail_response.text)
                        detail = detail_response.json()

                    self.assertEqual(fixture["requests"], {"/": 2, "/next": 2})
                    self.assertEqual(detail["operation_type"], "BROWSER_COLLECTION_DIAGNOSTIC")
                    self.assertEqual(detail["state"], "COMPLETED")
                    self.assertEqual(detail["correctness"], "NOT_ESTABLISHED")
                    self.assertEqual(detail["interpretation"], "AGREEMENT_IS_NOT_CORRECTNESS")
                    diagnostic = detail["diagnostic_result"]
                    self.assertEqual(diagnostic["budget"]["max_pages"], 2)
                    self.assertEqual(diagnostic["budget"]["pages_consumed"], 2)
                    self.assertEqual(diagnostic["collection_result"], {
                        "code": "OUTPUT_VALID", "observed_count": 2, "tail_matches": True,
                    })
                    self.assertEqual(diagnostic["correctness"], "NOT_ESTABLISHED")
                    self.assertEqual(diagnostic["interpretation"], "AGREEMENT_IS_NOT_CORRECTNESS")
                    after = snapshot_parent_and_products()
                    self.assertEqual(after[0], before[0])
                    self.assertEqual(after[1], before[1])
                    self.assertEqual(after[2:], before[2:])
            finally:
                cleanup.close()


if __name__ == "__main__":
    unittest.main()
