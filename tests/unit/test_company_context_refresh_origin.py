"""Exercise the refresh route in process without a database or outbound client."""
from unittest.mock import MagicMock, Mock, call

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api import company_context_refresh as api


CAREER_URL = "https://careers.acme.example/jobs"
SOURCE_URL = "https://careers.acme.example/about?lang=en"


@pytest.fixture
def refresh(monkeypatch):
    store = MagicMock()
    store.profile.return_value = {"version": "v1"}
    source = {
        "id": "source", "company_id": "acme", "enabled": True,
        "career_url": CAREER_URL, "provider": "structured_html",
        "collection_strategy": "PUBLIC_HTML",
    }
    identity = Mock(return_value={"verified_domain": "acme.example"})
    provider = Mock()
    factory = Mock()
    service = Mock(return_value={"revision": 1})
    monkeypatch.setattr(api, "_source_for_scope", Mock(return_value=source))
    monkeypatch.setattr(api, "_identity_for_source_url", identity)
    monkeypatch.setattr(api, "_provider_summarizer", provider)
    monkeypatch.setattr(api, "refresh_company_context", service)

    def post(url=SOURCE_URL, *, use_factory=True):
        app = FastAPI()
        app.include_router(api.create_company_context_refresh_router(
            store, client_factory=factory if use_factory else None,
        ))
        with TestClient(app) as client:
            return client.post("/profiles/profile/company-sources/source/generated-contexts/refresh",
                               json={"expected_profile_version": "v1", "expected_revision": 0,
                                     "request_id": "refresh-1", "source_url": url})

    return post, source, identity, provider, factory, service


@pytest.mark.parametrize("use_factory", [False, True])
def test_refresh_preserves_permitted_path_and_query(refresh, use_factory):
    post, _, identity, _, factory, service = refresh
    assert post(use_factory=use_factory).status_code == 201
    assert identity.call_args.args[2] == SOURCE_URL
    assert service.call_args.kwargs["source_url"] == SOURCE_URL
    if use_factory:
        factory.assert_called_once_with(SOURCE_URL)
        assert service.call_args.kwargs["client"] is factory.return_value
    else:
        assert service.call_args.kwargs["client"] is None


def test_refresh_uses_origin_guard_result_for_identity_and_both_consumers(refresh, monkeypatch):
    post, _, identity, _, factory, service = refresh
    # Model a guard returning a canonical spelling of an approved employer URL.
    guard = Mock(side_effect=[CAREER_URL, SOURCE_URL])
    monkeypatch.setattr(api, "_website", guard)
    assert post("https://CAREERS.acme.example/about?lang=en").status_code == 201
    assert identity.call_args.args[2] == SOURCE_URL
    factory.assert_called_once_with(SOURCE_URL)
    assert service.call_args.kwargs["source_url"] == SOURCE_URL


def test_refresh_uses_origin_guard_result_without_client_factory(refresh, monkeypatch):
    post, _, identity, provider, factory, service = refresh
    # Model a guard returning a canonical spelling of an approved employer URL.
    guard = Mock(side_effect=[CAREER_URL, SOURCE_URL])
    monkeypatch.setattr(api, "_website", guard)
    assert post("https://CAREERS.acme.example/about?lang=en",
                use_factory=False).status_code == 201
    assert guard.call_args_list == [
        call(CAREER_URL), call("https://CAREERS.acme.example/about?lang=en"),
    ]
    assert identity.call_args.args[2] == SOURCE_URL
    assert service.call_args.kwargs["source_url"] == SOURCE_URL
    assert service.call_args.kwargs["client"] is None
    factory.assert_not_called()
    provider.assert_called_once()


@pytest.mark.parametrize("field", ["career_url", "source_url"])
def test_refresh_refuses_non_first_party_origin_before_client_creation(refresh, field):
    post, source, identity, provider, factory, service = refresh
    shared_board = "https://boards.greenhouse.io/acme"
    if field == "career_url":
        source["career_url"] = shared_board
    response = post(shared_board if field == "source_url" else SOURCE_URL)
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "COMPANY_CONTEXT_SOURCE_ORIGIN_NOT_FIRST_PARTY"}}
    identity.assert_not_called()
    provider.assert_not_called()
    factory.assert_not_called()
    service.assert_not_called()


@pytest.mark.parametrize("hostile", [
    "http://careers.acme.example/about",
    "https://careers.acme.example:8443/about",
    "https://user:pass@careers.acme.example/about",
    "https://careers.acme.example/about#fragment",
    "https://careers.acme.example\\@evil.example/about",
    "https://www.linkedin.com/jobs/acme",
    "https://localhost/about",
    "https://careers.acme.example/about\n",
])
def test_refresh_refuses_hostile_source_urls_before_identity_or_side_effects(
        refresh, hostile):
    post, _, identity, provider, factory, service = refresh
    response = post(hostile)
    assert response.status_code == 409
    assert response.json() == {
        "detail": {"code": "COMPANY_CONTEXT_SOURCE_ORIGIN_NOT_FIRST_PARTY"},
    }
    identity.assert_not_called()
    provider.assert_not_called()
    factory.assert_not_called()
    service.assert_not_called()


@pytest.mark.parametrize("source_url", [
    "https://169.254.169.254/latest/meta-data/",
    "https://careers.acme.example.evil.example/about",
])
def test_refresh_refuses_unverified_source_host_before_client_creation(
        refresh, source_url):
    post, _, identity, provider, factory, service = refresh
    identity.return_value = None
    response = post(source_url)
    assert response.status_code == 409
    assert response.json() == {
        "detail": {"code": "COMPANY_CONTEXT_SOURCE_UNVERIFIED"},
    }
    identity.assert_called_once()
    provider.assert_not_called()
    factory.assert_not_called()
    service.assert_not_called()
