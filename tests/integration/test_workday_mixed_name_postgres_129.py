"""Bounded disposable PostgreSQL proof for Workday name-spelled identifiers."""
import os
import unittest

from tests.integration import test_application_form_review_flow as shared
from tests.integration import test_lever_form_review_flow as postgres_flow
from tests.integration import test_workday_mixed_name_reopen_129 as regression


def _postgres_flow_fixture():
    class DisposablePostgresFormReviewFlow(shared.ApplicationFormReviewFlowTests):
        _new_store = postgres_flow.LeverFormReviewPostgresFlowTests._new_store
        _drop_schema = postgres_flow.LeverFormReviewPostgresFlowTests._drop_schema

    return DisposablePostgresFormReviewFlow(methodName="runTest")


def _run_flow_method(fixture, method_name):
    fixture.setUp()
    try:
        getattr(fixture, method_name)()
    finally:
        fixture.tearDown()


@unittest.skipUnless(
    os.environ.get("MJOBS_TEST_POSTGRES_URL"),
    "Requires disposable loopback MJOBS_TEST_POSTGRES_URL",
)
class WorkdayMixedNamePostgres129Tests(unittest.TestCase):
    """Exercise Workday identifier regressions in private PostgreSQL schemas."""

    def test_workday_mixed_name_review_survives_reopen_without_submission(self):
        regression._mixed_name_review_scenario(_postgres_flow_fixture())

    def test_workday_malformed_control_type_refuses_after_reopen(self):
        regression._malformed_control_type_scenario(_postgres_flow_fixture())

    def test_workday_public_route_queues_worker_and_reads_value_free_review(self):
        _run_flow_method(
            _postgres_flow_fixture(),
            "test_workday_public_route_queues_worker_and_reads_value_free_review",
        )

    def test_workday_identifier_spelling_in_name_reads_back_as_field_review(self):
        _run_flow_method(
            _postgres_flow_fixture(),
            "test_workday_identifier_spelling_in_name_reads_back_as_field_review",
        )

    def test_workday_unlabeled_required_field_reads_back_as_review_state(self):
        _run_flow_method(
            _postgres_flow_fixture(),
            "test_workday_unlabeled_required_field_reads_back_as_review_state",
        )

    def test_workday_dynamic_review_change_invalidates_rehearsal_acknowledgement(self):
        _run_flow_method(
            _postgres_flow_fixture(),
            "test_workday_dynamic_review_change_invalidates_rehearsal_acknowledgement",
        )
