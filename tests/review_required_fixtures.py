"""Shared assertions for the review-always policy in legacy mock-owned tests.

Legacy mock and owned ATS tests used to assume saved answers were bound
automatically. Every mapped saved answer now requires review, so those flows
stop at REVIEW_REQUIRED with a review-required preflight gate before any
browser, network submission, native observation, or receipt write.
"""
from services.applications.preflight import latest_preflight


def assert_review_gate(report, *, question_id=None):
    assert isinstance(report, dict), report
    gates = report.get("answer_review")
    assert isinstance(gates, list) and gates, report
    assert all(isinstance(gate, dict) and gate.get("review_required") is True
               for gate in gates), gates
    if question_id is not None:
        assert question_id in {gate.get("question_id") for gate in gates}, gates
    return gates


def assert_review_required_application(application, store, application_id,
                                       *, question_id=None, reason=None):
    """Assert a mock/owned run stopped for review before browser or submission."""
    assert application["state"] == "REVIEW_REQUIRED", application.get("trace")
    assert application.get("confirmation") is None
    assert application.get("submitted_at") is None
    report = latest_preflight(store, application_id)
    assert report is not None
    assert report.get("result") == "UNKNOWN", report
    if reason is not None:
        assert report.get("reason") == reason, report
    else:
        assert str(report.get("reason", "")).startswith("ANSWER_REVIEW_"), report
    assert_review_gate(report, question_id=question_id)
    assert "application_attempts" not in report
    return report


def assert_no_mock_side_effects(origin=None, store=None, application_id=None,
                                *, operation_id=None):
    """Assert no submission receipt, browser attempt, or review request occurred."""
    if origin is not None:
        import httpx
        assert httpx.get(origin + "/_test/request-counts").json() == {
            "review": 0, "submit": 0}
        if application_id is not None:
            assert httpx.get(origin + "/ats/receipts/" + application_id).json() == {
                "status": "not_found"}
    if store is not None:
        with store.engine.connect() as connection:
            from sqlalchemy import func, select
            from packages.persistence import models as m
            attempts = connection.execute(
                select(func.count()).select_from(m.attempts)).scalar_one()
            assert attempts == 0
            if operation_id is not None:
                operation = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one_or_none()
                if operation is not None:
                    assert operation["state"] in {"COMPLETED", "CANCELLED", "FAILED"}, operation
