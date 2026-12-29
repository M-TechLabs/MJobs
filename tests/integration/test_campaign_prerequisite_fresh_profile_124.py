"""Synthetic fresh-profile policy and durable readback for #459's prerequisite."""

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE


def test_fresh_profile_policy_survives_store_and_app_restart(tmp_path):
    url = f"sqlite:///{(tmp_path / 'fresh-policy.db').as_posix()}"

    def open_client():
        store = Store(url)
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        client = TestClient(create_app(
            store, "http://127.0.0.1:1", tmp_path,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        return store, client

    def read_policy(client):
        response = client.get('/profiles/synthetic-fresh/automation-switches')
        assert response.status_code == 200, response.text
        body = response.json()
        current = body['automation_policy']['current']
        for feature in ('discovery', 'scoring', 'resume_tailoring',
                        'cover_letter_generation', 'form_preparation'):
            assert current[feature] == 'ON'
        submission = current['final_unattended_submission']
        assert submission['user_explicitly_enabled'] is False
        assert submission['effective'] == 'OFF'
        assert body['automation_policy']['external_submission_enabled'] is False
        return body

    store, client = open_client()
    try:
        created = client.put('/profiles', json={
            'id': 'synthetic-fresh', 'name': 'Synthetic Person',
            'email': 'synthetic@example.test', 'answers': [], 'facts': [],
        })
        assert created.status_code == 200, created.text
        before = read_policy(client)
    finally:
        client.close()
        store.engine.dispose()

    store, client = open_client()
    try:
        assert read_policy(client) == before
    finally:
        client.close()
        store.engine.dispose()


def test_fresh_profile_campaign_preparation_defaults_to_tailoring(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'fresh-campaign.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode('FIXTURE')
    try:
        with fixture_server() as origin, TestClient(create_app(
            store, origin, tmp_path, 'redis://127.0.0.1:1/0',
            operation_mode='FIXTURE',
        )) as client:
            created = client.put('/profiles', json=PROFILE)
            assert created.status_code == 200, created.text
            discover(store, origin, 'fixture')
            job = store.jobs('fixture')[0]
            save_search_profile(store, {
                'id': 'synthetic-campaign', 'profile_id': 'fixture',
                'name': 'Synthetic campaign', 'enabled': True,
                'include_titles': ['Systems Engineer'], 'source_ids': [],
                'campaign_configuration': {
                    'document_policy': {'mode': 'USER_REQUESTED_REVIEWED_DRAFTS'},
                },
            })
            response = client.post('/applications', json={
                'profile_id': 'fixture', 'job_id': job['id'],
                'campaign_id': 'synthetic-campaign',
            })
            assert response.status_code == 202, response.text
            with store.engine.connect() as connection:
                params = connection.execute(select(models.operations.c.params).where(
                    models.operations.c.id == response.json()['operation_id'],
                )).scalar_one()
            assert params['campaign_id'] == 'synthetic-campaign'
            assert params['campaign_configuration_version'].startswith('sha256:')
            assert params['tailor_resume'] is True
            assert client.get('/settings').json()['external_submission_enabled'] is False
    finally:
        store.engine.dispose()
