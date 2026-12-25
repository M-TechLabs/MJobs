"""Registry-wide read-only source contracts for MJ-REQ-222.

All responses are in-memory fixtures. No public request or provider call is made.
HTTP-transport adapters use in-memory transport fixtures. The browser adapter
has a separately scoped synthetic normalization fixture and no network or
browser construction. The Remote Rocketship adapter is registered separately
as an opt-in fictional sandbox preview, not a production source.
"""
from copy import deepcopy
from datetime import datetime
import json
import os
from urllib.parse import urlsplit
from unittest.mock import patch
from xml.sax.saxutils import escape

import httpx
import pytest

from services.discovery.sources.errors import SourceError
from services.discovery.sources.contract import CollectionStrategy, SourceCapability
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    source_adapter,
)

DESCRIPTION = '<p>Build Python systems.</p><script>privateAttack()</script>'
POSTED = '2026-10-20T12:00:00+00:00'
LEVER_ID = '00000000-0000-0000-0000-000000000101'
USAJOBS_IDENTITY = {
    'usajobsControlNumber': 101, 'hiringAgencyCode': 'ZZ01',
    'hiringDepartmentCode': 'ZZ', 'positionOpenDate': '2026-10-20',
    'announcementNumber': 'SYNTHETIC-101',
}
FIXTURES = {
    'usajobs': {'metadata': {**USAJOBS_IDENTITY, 'positionTitle': 'Platform Engineer',
                            'jobcategories': [{'series': '2210'}]},
                'announcement_text': {**USAJOBS_IDENTITY, 'summary': DESCRIPTION}},
    'arbeitnow': {'slug': 'platform-engineer-101', 'company_name': 'Acme',
                  'title': 'Platform Engineer', 'description': DESCRIPTION,
                  'created_at': int(datetime.fromisoformat(POSTED).timestamp()),
                  'url': 'https://www.arbeitnow.com/jobs/companies/acme/platform-engineer-101'},
    'greenhouse': {'id': 101, 'title': 'Platform Engineer', 'content': DESCRIPTION,
                  'first_published_at': POSTED,
                  'absolute_url': 'https://job-boards.greenhouse.io/acme/jobs/101'},
    'lever': {'id': LEVER_ID, 'text': 'Platform Engineer', 'description': DESCRIPTION,
              'hostedUrl': f'https://jobs.lever.co/acme/{LEVER_ID}'},
    'workable': {'title': 'Platform Engineer', 'shortcode': 'ABC123',
                 'description': DESCRIPTION, 'location': 'Remote, United States',
                 'url': 'https://apply.workable.com/j/ABC123',
                 'published_on': POSTED},
    'recruitee': {'id': 101, 'slug': 'platform-engineer', 'status': 'published',
                  'title': 'Platform Engineer', 'company_name': 'Acme',
                  'description': DESCRIPTION, 'location': 'Remote, United States',
                  'careers_url': 'https://acme.recruitee.com/o/platform-engineer',
                  'published_at': POSTED},
    'smartrecruiters': {'id': '12345678', 'name': 'Platform Engineer',
                        'company': {'identifier': 'acme', 'name': 'Acme'},
                        'releasedDate': POSTED,
                        'applyUrl': 'https://jobs.smartrecruiters.com/acme/12345678-platform-engineer',
                        'location': {'city': 'Chicago', 'country': 'US'},
                        'jobAd': {'sections': {'jobDescription': {'text': DESCRIPTION}}}},
    'remotive': {'id': 101, 'title': 'Platform Engineer', 'description': DESCRIPTION,
                 'company_name': 'Acme', 'publication_date': POSTED,
                 'url': 'https://remotive.com/remote-jobs/platform-engineer-101'},
    'remoteok': {'id': 101, 'position': 'Platform Engineer', 'description': DESCRIPTION,
                 'company': 'Acme', 'date': POSTED,
                 'url': 'https://remoteok.com/remote-jobs/platform-engineer-101'},
    'testedrecruits': {'id': '101', 'title': 'Platform Engineer', 'company_name': 'Acme',
                       'description': 'Build Python systems.',
                       'posting_url': 'https://app.testedrecruits.com/posting/101'},
    'wwr': {'title': 'Acme: Platform Engineer', 'description': DESCRIPTION,
            'pubDate': 'Tue, 20 Oct 2026 12:00:00 +0000',
            'guid': 'https://weworkremotely.com/remote-jobs/acme-platform-engineer',
            'link': 'https://weworkremotely.com/remote-jobs/acme-platform-engineer'},
    'yubhub': {'id': 'job_101', 'company': 'Acme', 'title': 'Platform Engineer',
               'description': DESCRIPTION, 'source_url': 'https://acme.example/jobs/101'},
}
MINIMAL_FIELDS = {
    'usajobs': ('metadata', 'announcement_text'),
    'arbeitnow': ('slug', 'company_name', 'title', 'url'),
    'greenhouse': ('id', 'title'),
    'lever': ('id', 'text', 'hostedUrl'),
    'workable': ('title', 'shortcode'),
    'recruitee': ('id', 'slug', 'title'),
    'smartrecruiters': ('id', 'name'),
    'remotive': ('id', 'title'),
    'remoteok': ('id', 'position'),
    'testedrecruits': ('id', 'title', 'company_name'),
    'wwr': ('title', 'guid'),
    'yubhub': ('id', 'company', 'title', 'source_url'),
}
HTTP_TRANSPORT_FIXTURE_PROVIDERS = frozenset({
    "arbeitnow", "greenhouse", "lever", "recruitee", "remotive", "remoteok",
    "smartrecruiters", "testedrecruits", "usajobs", "workable", "wwr", "yubhub",
})
BROWSER_SOURCE_PROVIDERS = frozenset({"browser", "accessibility"})
SANDBOX_PREVIEW_SOURCE_PROVIDERS = frozenset({"remoterocketship"})


def adapter(provider, requests):
    raw = deepcopy(FIXTURES[provider])

    def respond(request):
        requests.append(request)
        assert request.method == 'GET'
        if provider == 'usajobs':
            section = 'announcement_text' if request.url.path.endswith('/announcementtext') else 'metadata'
            payload = {'data': [raw[section]]}
        elif provider == 'arbeitnow':
            payload = {'data': [raw]}
        elif provider == 'greenhouse':
            payload = {'jobs': [raw]} if request.url.path.endswith('/jobs') else {'name': 'Acme'}
        elif provider == 'workable':
            payload = {'name': 'Acme', 'jobs': [raw]}
        elif provider == 'recruitee':
            payload = {'offers': [raw]}
        elif provider == 'smartrecruiters':
            if request.url.path.endswith('/postings'):
                payload = {'limit': 50, 'offset': 0, 'totalFound': 1,
                           'content': [{'id': raw['id'], 'name': raw['name'],
                                        'company': raw['company']}]}
            else:
                payload = raw
        elif provider == 'remotive':
            payload = {'jobs': [raw]}
        elif provider == 'yubhub':
            payload = {'data': {'jobs': [raw]}} if request.url.path == '/search' else {'data': {'job': raw}}
        elif provider == 'testedrecruits':
            body = '''<html><head><title>Acme Jobs &amp; Careers</title></head><body>
              <p>Current Job Postings: 1</p><table><tr>
              <td class="job-title"><a href="https://app.testedrecruits.com/posting/101">Platform Engineer</a></td>
              <td class="job-description">Build Python systems.</td>
              <td class="job-apply-btn"><a href="https://app.testedrecruits.com/posting/101">Apply</a></td>
              </tr></table></body></html>'''
            return httpx.Response(200, content=body, headers={'content-type': 'text/html'})
        elif provider in {'lever', 'remoteok'}:
            payload = [raw]
        else:
            fields = ''.join(f'<{key}>{escape(value)}</{key}>' for key, value in raw.items())
            return httpx.Response(200, content=f'<rss><channel><item>{fields}</item></channel></rss>',
                                  headers={'content-type': 'application/rss+xml'})
        return httpx.Response(200, json=payload)

    tenant = ('default' if provider in {'arbeitnow', 'usajobs', 'yubhub'} else
              '7/acme-company' if provider == 'testedrecruits' else
              'global:acme' if provider == 'lever' else 'acme')
    result = source_adapter({'provider': provider, 'tenant': tenant},
                            transport=httpx.MockTransport(respond))
    if provider == 'usajobs':
        result.clock = lambda: datetime.fromisoformat(POSTED)
    return result


def test_contract_inventory_distinguishes_http_browser_and_sandbox_adapters():
    assert set(FIXTURES) == HTTP_TRANSPORT_FIXTURE_PROVIDERS
    registered = set(DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
    assert set(FIXTURES) == registered - BROWSER_SOURCE_PROVIDERS - SANDBOX_PREVIEW_SOURCE_PROVIDERS
    assert (set(FIXTURES) | BROWSER_SOURCE_PROVIDERS | SANDBOX_PREVIEW_SOURCE_PROVIDERS
            == registered)


def test_browser_synthetic_normalization_contract_uses_configured_registry():
    origins = json.dumps({"acme": "http://127.0.0.1:8765"})
    raw = {
        "id": "browser-job-101",
        "position": "<b>Platform Engineer</b>",
        "company": "<span>Acme</span>",
        "description": "<p>Build Python systems.</p><script>privateAttack()</script>",
        "location": "<span>Remote, United States</span>",
        "url": "http://127.0.0.1:8765/jobs/browser-job-101",
    }

    with patch.dict(os.environ, {"MJOBS_BROWSER_COLLECTION_ORIGINS": origins}):
        first = source_adapter({"provider": "browser", "tenant": "acme"})
        second = source_adapter({"provider": "browser", "tenant": "acme"})
        first_job = first.normalize(deepcopy(raw))
        second_job = second.normalize(deepcopy(raw))

        declaration = first.capabilities()
        assert declaration.strategy == CollectionStrategy.BROWSER
        assert declaration.features == frozenset({SourceCapability.DISCOVERY})
        assert declaration.as_dict()["capabilities"] == ["DISCOVERY"]
        assert not declaration.supports(SourceCapability.JOB_DETAIL)
        assert not declaration.supports(SourceCapability.DIRECT_APPLICATION)
        assert not declaration.supports(SourceCapability.APPLICATION_STATUS)

    assert first_job == second_job
    assert first_job["requisition"] == "browser-job-101"
    assert first_job["title"] == "Platform Engineer"
    assert "Build Python systems." in first_job["description"]
    assert "<p>" not in first_job["description"]
    assert "<script>" not in first_job["description"]
    assert "privateAttack" not in first_job["description"]
    assert first_job["location"] == "Remote, United States"
    assert first_job["skills"] == []
    assert first_job["remote_type"] == "UNKNOWN"
    assert first_job["application_url"] == "http://127.0.0.1:8765/jobs/browser-job-101"
    assert first_job["attributes"]["provider"] == "browser"
    assert first_job["attributes"]["tenant"] == "acme"
    assert first_job["attributes"]["company_name"] == "Acme"
    assert first_job["attributes"]["native_posting_id"] == "browser-job-101"
    assert first_job["attributes"]["lifecycle_claim"] == "ACTIVE"

    for missing in (
        {**raw, "id": None},
        {**raw, "position": ""},
        {**raw, "company": ""},
        {**raw, "description": ""},
    ):
        with pytest.raises(SourceError, match="SOURCE_INVALID_JOB"):
            first.normalize(missing)

    cross_origin = first.normalize({**raw, "url": "https://attacker.invalid/jobs/101"})
    assert cross_origin["application_url"] == "http://127.0.0.1:8765/"


@pytest.mark.parametrize('provider', FIXTURES)
def test_source_search_returns_stable_jobs_and_valid_normalized_fields(provider):
    requests = []
    source = adapter(provider, requests)
    first = source.search()
    second = source.search()
    assert len(first.items) == len(second.items) == 1
    normalized = [source.normalize(batch.items[0].raw) for batch in (first, second)]
    assert normalized[0]['requisition'] == normalized[1]['requisition']
    assert normalized[0]['requisition']
    assert first.items[0].company.identity_parts == second.items[0].company.identity_parts
    assert first.items[0].company.name
    for job in normalized:
        assert job['title'] == 'Platform Engineer'
        assert 'Build Python systems.' in job['description']
        assert '<p>' not in job['description']
        assert '<script>' not in job['description']
        assert 'privateAttack' not in job['description']
        url = urlsplit(job['application_url'])
        assert url.scheme == 'https' and url.hostname
        assert url.username is None and url.password is None
        assert job['attributes']['provider'] == provider
        posted = job['attributes']['reported_posted_at']
        if provider in {'lever', 'usajobs', 'testedrecruits', 'yubhub'}:
            # These sources provide no exact posting instant; do not invent one.
            assert posted is None
        else:
            assert datetime.fromisoformat(posted).isoformat() == POSTED
    assert source.health() == 'HEALTHY'
    assert not source.capabilities().as_dict()['direct_application']
    assert requests and all(request.method == 'GET' for request in requests)
    if provider == 'arbeitnow':
        assert first.complete_inventory is False and second.complete_inventory is False
        assert all(str(request.url) == 'https://www.arbeitnow.com/api/job-board-api'
                   for request in requests)
    if provider == 'usajobs':
        assert first.complete_inventory is False and second.complete_inventory is False
        assert len(requests) == 4
        assert all(request.url.host == 'data.usajobs.gov' for request in requests)
        assert [request.url.path for request in requests] == [
            '/api/historicjoa', '/api/historicjoa/announcementtext',
        ] * 2


@pytest.mark.parametrize('provider', FIXTURES)
def test_missing_optional_source_fields_preserve_identity_without_inventing_values(provider):
    source = adapter(provider, [])
    minimal = {key: FIXTURES[provider][key] for key in MINIMAL_FIELDS[provider]}
    before = deepcopy(minimal)
    job = source.normalize(minimal)
    assert minimal == before
    assert job['requisition']
    assert job['title'] == 'Platform Engineer'
    if provider == 'usajobs':
        # Joined announcement text is required; the fixture otherwise retains
        # only native identity/title/series and that required text section.
        assert job['description'] == 'Summary\nBuild Python systems.'
        assert 'Python' in job['skills']
    elif provider == 'yubhub':
        assert job['description'] == 'Employer: Acme'
        assert job['skills'] == []
    else:
        assert job['description'] == ''
        assert job['skills'] == []
    assert job['attributes']['reported_posted_at'] is None
    for malformed in ({}, None, []):
        with pytest.raises(SourceError):
            source.normalize(malformed)


@pytest.mark.parametrize('url', [
    'https://weworkremotely.com.attacker.invalid/remote-jobs/role',
    'https://notweworkremotely.com/remote-jobs/role',
    'https://@weworkremotely.com/remote-jobs/role',
    'https://weworkremotely.com:invalid/remote-jobs/role',
    'https://weworkremotely.com:444/remote-jobs/role',
    'https://weworkremotely.com\\@attacker.invalid/remote-jobs/role',
    'https://weworkremotely.com/remote-jobs/role\n',
    'http://weworkremotely.com/remote-jobs/role',
])
def test_wwr_rejects_deceptive_or_ambiguous_provider_urls(url):
    source = adapter('wwr', [])
    job = source.normalize({**FIXTURES['wwr'], 'link': url})
    assert job['application_url'] == ''
    assert job['attributes']['application_url_status'] == 'UNAVAILABLE'


@pytest.mark.parametrize('url', [
    'https://weworkremotely.com/remote-jobs/acme-platform-engineer',
    'https://weworkremotely.com:443/remote-jobs/acme-platform-engineer',
])
def test_wwr_preserves_unambiguous_official_provider_urls(url):
    source = adapter('wwr', [])
    assert source.normalize({**FIXTURES['wwr'], 'link': url})['application_url'] == url
