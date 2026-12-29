"""Mounted synthetic Workday mixed-name review and durable refusal."""
from fastapi.testclient import TestClient
from sqlalchemy import update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration import test_application_form_review_flow as shared


def _mixed_name_review_scenario(fixture):
    fixture.setUp()
    try:
        route = 'https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/Engineer_R129'
        with fixture.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == fixture.store.application(fixture.application_id)['route_id'],
            ).values(provider='workday', tenant='fixture', requisition='R129', url=route))
        html = (
            b"<form><label for='q1'>Email</label>"
            b"<input id='q1' name='desiredSalary' type='text' value='SYNTHETIC_PRIVATE_129' "
            b"data-workday-conditional='false' data-workday-repeatable='false'>"
            b"<label for='q2'>Website</label>"
            b"<input id='q2' name='homepage' type='text' "
            b"data-workday-conditional='false' data-workday-repeatable='false'></form>"
        )
        path = fixture._complete_review('workday-mixed-name-reopen-129', html=html, expected_url=route)
        exact = fixture.client.get(f'{path}/workday-mixed-name-reopen-129')
        assert exact.status_code == 200
        analysis = exact.json()['analysis']
        assert analysis['status'] == 'REVIEW_REQUIRED'
        assert [field['review_reason'] for field in analysis['fields']] == ['SENSITIVE_FIELD', None]
        assert 'SYNTHETIC_PRIVATE_129' not in exact.text
        reopened = Store(fixture.database_url)
        try:
            with TestClient(create_app(reopened, 'http://127.0.0.1:1', fixture.root,
                                       'redis://127.0.0.1:1/0', operation_mode='FIXTURE')) as client:
                latest = client.get(path + '/latest')
                assert latest.status_code == 200
                assert latest.json() == exact.json()
                assert 'SYNTHETIC_PRIVATE_129' not in latest.text
                rehearsal = client.get(f'/profiles/fixture/applications/{fixture.application_id}/rehearsal')
                assert rehearsal.status_code == 200
                assert rehearsal.json()['ready'] is False
                assert rehearsal.json()['submission_enabled'] is False
                assert 'FORM_FIELD_REVIEW_REQUIRED' in rehearsal.json()['blockers']
                assert 'SYNTHETIC_PRIVATE_129' not in rehearsal.text
                assert reopened.count('application_attempts') == 0
        finally:
            reopened.engine.dispose()
    finally:
        fixture.tearDown()


def _malformed_control_type_scenario(fixture):
    fixture.setUp()
    try:
        route = 'https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/Engineer_R130'
        with fixture.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == fixture.store.application(fixture.application_id)['route_id'],
            ).values(provider='workday', tenant='fixture', requisition='R130', url=route))
        html = (b"<form><label for='q1'>Email</label><input id='q1' type "
                b"name='desiredSalary' value='SYNTHETIC_PRIVATE_130' "
                b"data-workday-conditional='false' data-workday-repeatable='false'></form>")
        path = fixture._complete_review('workday-malformed-refusal-129', html=html, expected_url=route)
        result = fixture.client.get(f'{path}/workday-malformed-refusal-129')
        assert result.status_code == 200
        assert result.json()['analysis']['status'] == 'REVIEW_REQUIRED'
        assert result.json()['analysis']['reason'] == 'MARKUP_PARSE_FAILED'
        assert 'SYNTHETIC_PRIVATE_130' not in result.text
        reopened = Store(fixture.database_url)
        try:
            with TestClient(create_app(reopened, 'http://127.0.0.1:1', fixture.root,
                                       'redis://127.0.0.1:1/0', operation_mode='FIXTURE')) as client:
                latest = client.get(path + '/latest')
                assert latest.status_code == 200
                assert latest.json() == result.json()
                rehearsal = client.get(f'/profiles/fixture/applications/{fixture.application_id}/rehearsal')
                assert rehearsal.status_code == 200
                assert rehearsal.json()['ready'] is False
                assert rehearsal.json()['submission_enabled'] is False
                assert 'SYNTHETIC_PRIVATE_130' not in latest.text + rehearsal.text
                assert reopened.count('application_attempts') == 0
        finally:
            reopened.engine.dispose()
    finally:
        fixture.tearDown()


def test_workday_mixed_name_review_survives_reopen_without_submission():
    _mixed_name_review_scenario(
        shared.ApplicationFormReviewFlowTests(methodName='runTest'),
    )


def test_workday_malformed_control_type_refuses_after_reopen():
    _malformed_control_type_scenario(
        shared.ApplicationFormReviewFlowTests(methodName='runTest'),
    )
