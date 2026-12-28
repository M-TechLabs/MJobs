"""Isolated durable readback for OCR source precedence and review-only fallback.

PR #1965's precedence/read-API work is already carried on protected main. These
tests pin the reconciled contract across independent Store/API instances: an
OCR-fallback-eligible review persists its precedence and review-only OCR record,
a separately reopened store reads the same exact/latest payload, legacy receipts
default to manual review, and corrupt persisted precedence fails closed.
"""
from pathlib import Path
import json
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.form_scans import custom_rendered_form
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import form_ocr
from services.applications.form_source_precedence import (
    MANUAL_REVIEW_REQUIRED,
    OCR_FALLBACK_ELIGIBLE,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.application_form_review import handle_form_review as original_handle
from workers.tasks import execute_operation


ROUTE_URL = "https://boards.greenhouse.io/example/jobs/12345"
REQUEST_ID = "ocr-isolated-readback"


class _FakeResponse:
    headers = {"content-type": "text/html; charset=utf-8"}
    content = b"<form><canvas>PRIVATE_CUSTOM_TEXT</canvas></form>"


class _FakePublicClient:
    def __init__(self, website, check=None, total_timeout=None):
        self.website = website
        self.check = check

    def get(self, url):
        self.check()
        if url != self.website:
            raise AssertionError("Worker requested a different URL")
        response = _FakeResponse()
        response.url = url
        return response

    def allowed(self, url):
        return url == self.website

    def close(self):
        pass


def _seed_application(root: Path):
    database_url = f"sqlite:///{(root / 'ocr-readback.db').as_posix()}"
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(dict(PROFILE))
    with fixture_server(close_connections=True) as origin:
        discover(store, origin, "fixture")
    job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
    verify_job_company(store, job)
    application_id = prepare(store, job["id"], "fixture", root)
    application = store.application(application_id)
    with store.engine.begin() as connection:
        connection.execute(update(m.routes).where(
            m.routes.c.id == application["route_id"],
        ).values(
            provider="greenhouse", tenant="example", requisition="12345",
            url=ROUTE_URL,
        ))
        connection.execute(update(m.applications).where(
            m.applications.c.id == application_id,
        ).values(target="REAL"))
    return store, database_url, application_id, root


def _queue_and_run(root: Path, store, database_url: str, application_id: str):
    app = create_app(
        store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
        operation_mode="FIXTURE",
    )
    path = f"/profiles/fixture/applications/{application_id}/form-reviews"
    with TestClient(app) as client:
        queued = client.post(path, json={"request_id": REQUEST_ID})
        assert queued.status_code == 202, queued.text
        operation_id = queued.json()["operation_id"]

    header = "\t".join(form_ocr._TSV_HEADER)
    tsv = (
        header + "\n"
        "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t96\tEmail\n"
        "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t95\taddress\n"
    )
    image = custom_rendered_form()
    tool_calls = []

    def tool(executable, args, timeout, check=None):
        tool_calls.append(args)
        Path(args[1] + ".tsv").write_text(tsv, encoding="utf-8")

    def handle_with_image(store_arg, operation, **kwargs):
        return original_handle(
            store_arg, operation, ocr_image=image, **kwargs,
        )

    empty_analysis = {"status": "ANALYZED", "reason": None, "fields": []}
    with patch.dict("os.environ", {
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_DATABASE_URL": database_url,
        "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        "MJOBS_OUTPUT_DIR": str(root / "documents"),
    }), (
        patch("workers.tasks.PublicCompanyClient", _FakePublicClient)
    ), (
        patch("workers.tasks.handle_form_review", side_effect=handle_with_image)
    ), (
        patch("workers.application_form_review.analyze_application_form",
              return_value=empty_analysis)
    ), (
        patch("workers.application_form_review._DOM_SOURCE_AVAILABLE", "ABSENT")
    ), (
        patch("workers.application_form_review._ACCESSIBILITY_TREE_AVAILABLE", "ABSENT")
    ), (
        patch("workers.application_form_review._TRUSTED_SERVER_OCR_CAPABILITY", True)
    ), (
        patch("services.applications.form_ocr.RESOURCE_LIMITS_AVAILABLE", True)
    ), (
        patch("services.applications.form_ocr.shutil.which",
              side_effect=lambda name: "/fake/" + name)
    ), (
        patch("services.applications.form_ocr._run_tool", side_effect=tool)
    ):
        result = execute_operation(operation_id)
    assert result["status"] == "COMPLETED", result
    assert len(tool_calls) == 1
    return path


def _reopen_client(database_url: str, root: Path):
    reopened = Store(database_url)
    app = create_app(
        reopened, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
        operation_mode="FIXTURE",
    )
    return reopened, TestClient(app)


def test_ocr_fallback_reads_back_from_isolated_reopened_store(tmp_path):
    store, database_url, application_id, root = _seed_application(tmp_path)
    try:
        path = _queue_and_run(root, store, database_url, application_id)
    finally:
        store.engine.dispose()

    reopened, client = _reopen_client(database_url, root)
    try:
        exact = client.get(f"{path}/{REQUEST_ID}")
        latest = client.get(path + "/latest")
        assert exact.status_code == 200, exact.text
        assert latest.status_code == 200, latest.text
        payload = exact.json()
        assert payload["state"] == "COMPLETED"
        assert payload["source_precedence"] == OCR_FALLBACK_ELIGIBLE
        assert payload["analysis"] == {
            "status": "REVIEW_REQUIRED",
            "reason": "OCR_FALLBACK_REVIEW_REQUIRED",
            "fields": [],
        }
        assert payload["ocr"]["reason"] == "OCR_TEXT_REVIEW_REQUIRED"
        assert payload["ocr"]["invoked"] is True
        assert payload["ocr"]["lines"] == [
            {"text": "Email address", "confidence": 95},
        ]
        assert latest.json() == payload
        for text in (exact.text, latest.text):
            assert "PRIVATE_CUSTOM_TEXT" not in text
            assert "mjobs-form-ocr-" not in text
    finally:
        client.close()
        reopened.engine.dispose()


def test_legacy_and_corrupt_precedence_read_back_fail_closed_from_reopened_store(tmp_path):
    store, database_url, application_id, root = _seed_application(tmp_path)
    try:
        path = _queue_and_run(root, store, database_url, application_id)
        with store.engine.begin() as connection:
            event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings().one()
            payload = dict(event["payload"])
            legacy = json.loads(json.dumps(payload))
            legacy.pop("source_precedence", None)
            legacy.pop("ocr", None)
            connection.execute(update(m.audit).where(
                m.audit.c.id == event["id"],
            ).values(payload=legacy))
    finally:
        store.engine.dispose()

    reopened, client = _reopen_client(database_url, root)
    try:
        legacy_response = client.get(f"{path}/{REQUEST_ID}")
        assert legacy_response.status_code == 200, legacy_response.text
        legacy_payload = legacy_response.json()
        assert legacy_payload["source_precedence"] == MANUAL_REVIEW_REQUIRED
        assert legacy_payload["ocr"] is None
        assert legacy_payload["analysis"]["fields"] == []

        with reopened.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == event["id"],
            ).values(payload={**payload, "source_precedence": "BOGUS"}))
        corrupt = client.get(f"{path}/{REQUEST_ID}")
        assert corrupt.status_code == 409, corrupt.text
        assert corrupt.json()["detail"]["code"] == "FORM_REVIEW_ANALYSIS_INVALID"
    finally:
        client.close()
        reopened.engine.dispose()
