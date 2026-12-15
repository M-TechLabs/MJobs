"""MJ-REQ-144 defensive refusal: a plausible success page cannot confirm alone.

Only the HTTP transport is synthetic. The production MockClient and _receipt run
their normal checks. Every case below uses the same success page text and the
same reference, so the only varying input is the receipt binding or observed
reference. The positive control with a bound receipt must verify.
"""
import httpx
import pytest

from services.applications.mock_adapter import _receipt
from services.discovery import pipeline

ORIGIN = "http://127.0.0.1:8765"
APPLICATION = {"id": "refusal-144"}
REQUISITION = "fixture-role-144"
REFERENCE = "MOCK-refusal-144"
TIMESTAMP = "2026-11-09T15:00:00+00:00"
CONFIRMATION_URL = ORIGIN + "/ats/submit/" + REQUISITION
RECEIPT_URL = ORIGIN + "/ats/receipts/" + APPLICATION["id"]
PAGE_TEXT = f"Thank you for applying. {REFERENCE}"


def success_page_payload():
    """Shared plausible success page; cases only add or remove the receipt key."""
    return {
        "application_id": APPLICATION["id"],
        "requisition": REQUISITION,
        "timestamp": TIMESTAMP,
        "confirmation_url": CONFIRMATION_URL,
        "confirmation_text": PAGE_TEXT,
        "reference_number": REFERENCE,
        "submission_count": 1,
    }


def bound_payload():
    payload = success_page_payload()
    payload["receipt"] = REFERENCE
    return payload


def observed_kwargs(observed_reference=REFERENCE):
    return {
        "observed_url": CONFIRMATION_URL,
        "observed_text": PAGE_TEXT,
        "observed_reference": observed_reference,
    }


@pytest.fixture
def receipt_client(monkeypatch):
    reply = {"payload": success_page_payload()}
    requests = []

    def handle(request):
        requests.append((request.method, str(request.url), request.content))
        return httpx.Response(200, json=reply["payload"], request=request)

    # Replace only the network transport; keep the real client and consumer.
    monkeypatch.setattr(
        pipeline, "SourceTransport", lambda check: httpx.MockTransport(handle),
    )
    client = pipeline.MockClient(ORIGIN)
    try:
        yield client, reply
    finally:
        client.close()
        # Only the single receipt read is permissible; no submission or other fetch.
        assert requests == [("GET", RECEIPT_URL, b"")]


def test_plausible_success_page_without_receipt_does_not_confirm(receipt_client):
    client, reply = receipt_client
    # Same page text and reference as the positive control; only "receipt" is absent.
    assert "receipt" not in reply["payload"]

    assert _receipt(client, APPLICATION, REQUISITION, **observed_kwargs()) is None


def test_bound_receipt_with_mismatched_observed_reference_does_not_confirm(receipt_client):
    client, reply = receipt_client
    # Otherwise valid bound-receipt inputs; only the observed reference differs.
    reply["payload"] = bound_payload()

    assert _receipt(
        client, APPLICATION, REQUISITION,
        **observed_kwargs(observed_reference="MOCK-another-144"),
    ) is None


def test_matched_positive_control_with_bound_receipt_verifies(receipt_client):
    client, reply = receipt_client
    reply["payload"] = bound_payload()

    result = _receipt(client, APPLICATION, REQUISITION, **observed_kwargs())

    assert result is not None
    assert result["receipt"] == REFERENCE
    assert result["reference_number"] == REFERENCE
    assert result["confirmation_text"] == PAGE_TEXT
