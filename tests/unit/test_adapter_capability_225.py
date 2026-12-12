"""Fixture-backed proofs for the registered Workday adapter's uncertain boundary."""
from pathlib import Path

from services.applications.form_review_providers import analyze_application_form
from services.applications.provider_registry import capabilities, get_provider


_FIXTURE = Path(__file__).parents[1] / "fixtures" / "adapter_225" / "workday_unknown_question.html"
_ROUTE = (
    "https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers/job/"
    "Engineer_R12345"
)


class _ForbiddenPage:
    def __getattribute__(self, name):
        raise AssertionError("Workday unknown inspection must not touch the page")


def test_registered_workday_fixture_reports_unknown_question_for_human_review():
    assert "workday" in get_provider("workday").provider
    assert capabilities("workday")["form_metadata_extraction"] is True
    report = analyze_application_form(
        "workday", _FIXTURE.read_text(encoding="utf-8"), route_url=_ROUTE,
    )
    assert report["status"] == "REVIEW_REQUIRED"
    assert report["reason"] == "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED"
    assert report["fields"] == [{
        "id": "motivation", "name": "motivation", "type": "textarea",
        "required": False, "review_reason": "UNKNOWN_QUESTION",
    }]
    assert "SYNTHETIC_PRIVATE_ANSWER" not in str(report)


def test_registered_workday_inspection_and_validation_return_unknown_without_page_access():
    adapter = get_provider("workday")
    assert adapter.analyze_page(_ForbiddenPage()) == {
        "provider": "workday", "status": "UNKNOWN",
        "reason": "WORKDAY_DOM_INSPECTION_UNAVAILABLE", "fields": [],
    }
    assert adapter.validate_page(_ForbiddenPage()) == {
        "status": "UNKNOWN", "reason": "WORKDAY_DOM_INSPECTION_UNAVAILABLE",
    }
