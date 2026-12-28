"""Synthetic fresh-profile policy and durable readback for #459's prerequisite."""

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store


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
