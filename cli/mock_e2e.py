"""Bounded Compose API/worker proof using explicit fictional profile data."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import time
from uuid import uuid4

from docx import Document
import httpx
from pypdf import PdfReader

from tests.integration.test_spine import PROFILE

DOCUMENT_KINDS = ("cover-letter", "resume")
DOCUMENT_FORMATS = ("docx", "pdf", "txt")


def verify_generated_documents(client, profile_id, application_id, documents, *,
                               expected_facts=("Python", "SQL"),
                               forbidden_facts=("AWS Lambda",)):
    """Prove the durable document worker rendered downloadable authored artifacts.

    The caller supplies the documents list returned by the profile-scoped
    application documents API. Every format is downloaded from the same API,
    hash-checked against the persisted manifest, parsed, and checked for the
    synthetic approved facts. No external service is contacted.
    """
    if not isinstance(documents, list) or len(documents) != len(DOCUMENT_KINDS):
        raise RuntimeError("Expected exactly one resume and one cover-letter document")
    by_kind = {}
    for row in documents:
        kind = row.get("kind")
        if kind not in DOCUMENT_KINDS or kind in by_kind:
            raise RuntimeError("Unexpected or duplicate generated document kind: " + str(kind))
        by_kind[kind] = row
    if tuple(sorted(by_kind)) != DOCUMENT_KINDS:
        raise RuntimeError("Generated document kinds are incomplete")

    summaries = []
    for kind in DOCUMENT_KINDS:
        row = by_kind[kind]
        if row.get("application_id") != application_id or row.get("profile_id") != profile_id:
            raise RuntimeError(kind + ": document ownership does not match the application")
        if row.get("preview_error") or row.get("avoid_list_error") or row.get("missing_fact_ids"):
            raise RuntimeError(kind + ": generated document has an unresolved preview or fact error")
        files = row.get("files") or {}
        digests = row.get("sha256") or {}
        if set(files) != set(DOCUMENT_FORMATS) or set(digests) != set(DOCUMENT_FORMATS):
            raise RuntimeError(kind + ": generated document lacks a rendered format")
        sizes = {}
        pdf_pages = None
        for fmt in DOCUMENT_FORMATS:
            response = client.get(
                "/profiles/" + profile_id + "/documents/" + row["id"] + "/" + fmt)
            response.raise_for_status()
            data = response.content
            if not data:
                raise RuntimeError(kind + ": " + fmt + " download was empty")
            if sha256(data).hexdigest() != digests.get(fmt):
                raise RuntimeError(kind + ": " + fmt + " download hash does not match the manifest")
            if fmt == "pdf":
                if not data.startswith(b"%PDF-"):
                    raise RuntimeError(kind + ": PDF download lacks a PDF header")
                reader = PdfReader(BytesIO(data))
                pdf_pages = len(reader.pages)
                if pdf_pages < 1:
                    raise RuntimeError(kind + ": PDF download has no pages")
                text = "\n".join(page.extract_text() or "" for page in reader.pages)
            elif fmt == "docx":
                if not data.startswith(b"PK"):
                    raise RuntimeError(kind + ": DOCX download lacks a ZIP header")
                text = "\n".join(paragraph.text for paragraph in Document(BytesIO(data)).paragraphs)
            else:
                text = data.decode("utf-8")
            for fact in expected_facts:
                if fact not in text:
                    raise RuntimeError(kind + ": " + fmt + " lacks approved fact " + fact)
            for fact in forbidden_facts:
                if fact in text:
                    raise RuntimeError(kind + ": " + fmt + " contains an unapproved fact")
            sizes[fmt] = len(data)
        summaries.append({
            "id": row["id"],
            "kind": kind,
            "version": row.get("version"),
            "files": dict(files),
            "sha256": dict(digests),
            "bytes": sizes,
            "pdf_pages": pdf_pages,
        })
    return summaries


def run(api_url, evidence_path=None):
    with httpx.Client(base_url=api_url, timeout=15, trust_env=False) as client:
        def call(method, path, **kwargs):
            response = client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()

        def wait_terminal(operation_id, *, expected_states=("COMPLETED",)):
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                operation = call("GET", "/operations/" + operation_id)
                if operation["state"] in ("COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "DEAD_LETTERED"):
                    if operation["state"] not in expected_states:
                        raise RuntimeError("Operation failed: " + str(operation["error"]))
                    return operation
                time.sleep(0.5)
            raise TimeoutError("Mock operation exceeded bounded completion window")

        def wait(operation_id):
            return wait_terminal(operation_id, expected_states=("COMPLETED",))

        health = call("GET", "/health")
        if health.get("external_submission_enabled") is not False or health.get("mode") not in ("MOCK", "LOCAL_FIRST"):
            raise RuntimeError("Expected local mode and external submission OFF")
        profile = dict(
            PROFILE, id="e2e-fictional-" + uuid4().hex[:12],
            answers=[row for row in PROFILE["answers"] if row["id"] != "country"],
        )
        call("PUT", "/profiles", json=profile)
        discovery = call("POST", "/discovery", json={"profile_id": profile["id"]})
        wait(discovery["operation_id"])
        jobs = call("GET", "/jobs", params={"profile_id": profile["id"]})["jobs"]
        job_b = next(job for job in jobs if job["requisition"] == "B")
        call("POST", f"/profiles/{profile['id']}/jobs/{job_b['id']}/fixture-company-identity",
             json={"confirmed_company_name": job_b["company"]})
        preparation_payload = {"job_id": job_b["id"], "profile_id": profile["id"]}
        preparation = call("POST", "/applications", json=preparation_payload)
        preparation_operation = wait(preparation["operation_id"])
        if preparation_operation.get("kind") != "PREPARE":
            raise RuntimeError("Expected a durable PREPARE operation")
        if (not preparation_operation.get("attempt_count")
                or not preparation_operation.get("started_at")
                or not preparation_operation.get("completed_at")):
            raise RuntimeError("PREPARE operation was not executed by the worker")
        application = call("GET", "/profiles/" + profile["id"] + "/applications/" + preparation["application_id"])
        if application.get("state") != "PREPARED":
            raise RuntimeError("Application was not prepared: " + str(application.get("state")))
        documents_path = ("/profiles/" + profile["id"] + "/applications/"
                          + application["id"] + "/documents")
        documents = call("GET", documents_path)["documents"]
        document_summaries = verify_generated_documents(
            client, profile["id"], application["id"], documents,
            expected_facts=tuple(fact["text"] for fact in profile["facts"]))
        repeated = call("POST", "/applications", json=preparation_payload)
        if (repeated["operation_id"] != preparation["operation_id"]
                or repeated["application_id"] != preparation["application_id"]):
            raise RuntimeError("Preparation operation identity changed on retry")
        wait(repeated["operation_id"])
        repeated_documents = call("GET", documents_path)["documents"]
        if [row["id"] for row in repeated_documents] != [row["id"] for row in documents]:
            raise RuntimeError("Preparation retry changed generated documents")
        # Confirm saved profile answers do not auto-fill without a per-application review.
        preflight_run = call(
            "POST",
            "/profiles/" + profile["id"] + "/applications/" + application["id"] + "/mock-run",
            json={"submit": False, "request_id": "review-preflight-" + uuid4().hex[:8]},
        )
        wait_terminal(preflight_run["operation_id"], expected_states=("BLOCKED",))
        blocked = call("GET", "/profiles/" + profile["id"] + "/applications/" + application["id"])
        preflight = blocked.get("question_preflight") or {}
        if (blocked.get("state") != "REVIEW_REQUIRED"
                or preflight.get("reason") != "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED"
                or not preflight.get("metadata_fingerprint")):
            raise RuntimeError("Expected unreviewed saved answers to require per-application review")
        form_fingerprint = preflight["metadata_fingerprint"]
        for question_id, label in (
            ("remote", "Remote role"),
            ("fixture_question", "Approved fixture answer"),
        ):
            call(
                "POST",
                "/profiles/" + profile["id"] + "/applications/" + application["id"] + "/answers/review",
                json={
                    "question_id": question_id,
                    "question": label,
                    "answer_id": question_id,
                    "form_fingerprint": form_fingerprint,
                },
            )
        request = call("POST", "/profiles/" + profile["id"] + "/applications/" + application["id"] + "/mock-run", json={"submit": True})
        wait(request["operation_id"])
        confirmed = call("GET", "/profiles/" + profile["id"] + "/applications/" + application["id"])
        if confirmed["state"] != "CONFIRMED" or not confirmed["confirmation"]:
            raise RuntimeError("No verified fictional mock submission confirmation")
        # Repeat the exact operation and assert no new operation/application.
        again = call("POST", "/profiles/" + profile["id"] + "/applications/" + application["id"] + "/mock-run", json={"submit": True})
        if again["operation_id"] != request["operation_id"]:
            raise RuntimeError("Operation identity changed on retry")
        wait(again["operation_id"])
        if call("GET", "/profiles/" + profile["id"] + "/applications/" + application["id"])["confirmation"]["submission_count"] != 1:
            raise RuntimeError("Duplicate fictional submission detected")
        evidence = {"result": "PASS", "target": "PostgreSQL/Redis/RQ controlled mock application spine",
            "timestamp": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
            "command": "python -m cli.mock_e2e --api " + api_url, "application_id": application["id"],
            "operation_id": request["operation_id"], "profile_id": profile["id"], "canonical_jobs": len(jobs),
            "preparation_operation": {
                key: preparation_operation.get(key)
                for key in ("id", "kind", "state", "attempt_count", "started_at", "completed_at")},
            "documents": document_summaries,
            "confirmation": confirmed["confirmation"], "trace": confirmed["trace"], "external_submission_enabled": False}
        if evidence_path:
            target = Path(evidence_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(evidence, indent=2))
        return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:18700")
    parser.add_argument("--evidence")
    args = parser.parse_args()
    run(args.api, args.evidence)
