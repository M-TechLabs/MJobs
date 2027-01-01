from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.testclient import TestClient
from packages.persistence.store import Store
from apps.api.daily_review_inbox_routes import create_daily_review_inbox_router
import pytest

@pytest.fixture
def client(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'boundary.sqlite').as_posix()}")
    store.migrate()
    store.bind_workspace_mode('FIXTURE')
    store.save_profile({'id': 'profile', 'name': 'Fixture', 'email': 'fixture@example.invalid', 'facts': [], 'answers': []})
    app = FastAPI()
    app.include_router(create_daily_review_inbox_router(store, clock=lambda: datetime(2026, 12, 14, 20, tzinfo=timezone.utc)))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    store.engine.dispose()

@pytest.mark.parametrize('day,zone', [('0001-01-01', 'Asia/Tokyo'), ('9999-12-31', 'UTC')])
def test_unrepresentable_window_returns_validation_error(client, day, zone):
    response = client.get('/profiles/profile/daily-review-inbox', params={'day': day, 'timezone': zone})
    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'DAILY_REVIEW_REQUEST_INVALID'

def test_ordinary_empty_window_preserves_response(client):
    response = client.get('/profiles/profile/daily-review-inbox', params={'day': '2026-12-14', 'timezone': 'UTC'})
    assert response.status_code == 200
    assert response.json()['items'] == []
    assert response.json()['candidate_scan_truncated'] is False
