import socket

import httpx
import pytest

from services.discovery.sources import testedrecruits as testedrecruits_module
from services.discovery.sources.errors import SourceError
from services.discovery.sources.contract import SourceCapability
from services.discovery.sources.registry import source_adapter
from services.discovery.sources.testedrecruits import TestedRecruits


@pytest.fixture(autouse=True)
def deny_real_sockets(monkeypatch):
    """Every focused fixture response is synthetic; no DNS or socket escape is allowed."""
    attempts = []

    def denied(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("real network access is forbidden in focused TestedRecruits tests")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    yield
    assert attempts == []


class TrackingStream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = tuple(chunks)
        self.started = False
        self.closed = False

    def __iter__(self):
        self.started = True
        yield from self.chunks

    def close(self):
        self.closed = True


class ClosingMockTransport(httpx.MockTransport):
    def __init__(self, handler):
        super().__init__(handler)
        self.requests = 0
        self.closed = 0

    def handle_request(self, request):
        self.requests += 1
        return super().handle_request(request)

    def close(self):
        self.closed += 1
        super().close()


def listing(*, count=2, rows=None, extra=""):
    rows = rows if rows is not None else [
        ('101', 'Remote Office Assistant', 'Manage the office calendar.'),
        ('102', 'Frontend Developer', 'Build accessible interfaces.'),
    ]
    body = ''.join(
        '<tr><td class="job-title"><a href="https://app.testedrecruits.com/posting/{id}">{title}</a></td>'
        '<td class="job-description"></td><td class="job-description">{description}</td>'
        '<td class="job-apply-btn"><a href="https://app.testedrecruits.com/posting/{id}">Apply</a></td></tr>'.format(
            id=job_id, title=title, description=description,
        ) for job_id, title, description in rows
    )
    return f'''<!doctype html><html><head><title>Acme Company Jobs &amp; Careers</title></head><body>
      <p>Current Job Postings: {count}</p><table>{body}</table>{extra}</body></html>'''.encode()


def adapter_for(body, *, url='https://app.testedrecruits.com/embedJobs/7/acme-company', check=None):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, headers={'content-type': 'text/html; charset=utf-8'}, content=body)

    adapter = TestedRecruits('7/acme-company', transport=httpx.MockTransport(respond), check=check)
    return adapter, requests


def actual_public_client_seam(monkeypatch, *, body=None, robots_status=200, listing_status=200,
                              listing_content_type='text/html'):
    """Exercise the real public client while replacing only its socket boundary."""
    from services.company_discovery.public_client import PublicCompanyClient

    calls = []
    closed = []
    real_close = PublicCompanyClient.close

    def request_once(client, url, deadline):
        calls.append(url)
        if url.endswith('/robots.txt'):
            return httpx.Response(robots_status, content=(
                b'User-agent: *\nAllow: /\n' if robots_status == 200 else b''
            ), request=httpx.Request('GET', url))
        return httpx.Response(
            listing_status,
            headers={'content-type': listing_content_type},
            content=body if body is not None else listing(),
            request=httpx.Request('GET', url),
        )

    def close(client):
        closed.append(client)
        real_close(client)

    monkeypatch.setattr(PublicCompanyClient, '_request_once', request_once)
    monkeypatch.setattr(PublicCompanyClient, 'close', close)
    return calls, closed


def test_published_company_listing_has_closed_inventory_and_truthful_unknowns():
    adapter, requests = adapter_for(listing())

    batch = adapter.search()

    assert len(requests) == 1
    assert str(requests[0].url) == 'https://app.testedrecruits.com/embedJobs/7/acme-company'
    assert batch.complete_inventory is True
    assert batch.endpoint == str(requests[0].url)
    assert len(batch.items) == 2
    first = batch.items[0]
    assert first.company.identity_parts == ('testedrecruits', '7')
    assert first.company.name == 'Acme Company'
    assert first.company.domain == ''
    normalized = adapter.normalize(first.raw)
    assert normalized['requisition'] == '101'
    assert normalized['title'] == 'Remote Office Assistant'
    assert normalized['description'] == 'Manage the office calendar.'
    assert normalized['location'] == 'Unknown'
    assert normalized['remote_type'] == 'UNKNOWN'
    assert normalized['application_url'] == 'https://app.testedrecruits.com/posting/101'
    assert normalized['attributes']['salary_min'] is None
    assert normalized['attributes']['salary_max'] is None
    assert normalized['attributes']['listing_description_only'] is True
    assert normalized['attributes']['application_url_status'] == 'PUBLIC_LISTING_LINK'
    assert adapter.capabilities().strategy.value == 'PUBLIC_HTML'
    assert adapter.capabilities().supports(SourceCapability.APPLICATION_REDIRECT) is False


def test_builtin_registry_exposes_the_configured_public_listing_adapter():
    selected = source_adapter({'provider': 'testedrecruits', 'tenant': '7/acme-company'})
    assert isinstance(selected, TestedRecruits)


def test_listing_description_drops_active_embed_fallback_and_hidden_text():
    description = (
        '<p>Visible role summary.</p>'
        '<iframe src="https://fixture.invalid/"><p>iframe fallback sentinel</p></iframe>'
        '<object data="https://fixture.invalid/"><p>object fallback sentinel</p></object>'
        '<p hidden>hidden attribute sentinel</p>'
        '<div style="display:none">hidden style sentinel</div>'
        '<p>Visible duties.</p>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert 'Visible role summary.' in value
        assert 'Visible duties.' in value
        for sentinel in (
            'iframe fallback sentinel',
            'object fallback sentinel',
            'hidden attribute sentinel',
            'hidden style sentinel',
        ):
            assert sentinel not in value
        for markup in ('<iframe', '<object', 'display:none', 'hidden'):
            assert markup not in value


def test_listing_description_uses_visible_cell_when_first_cell_is_hidden_or_active():
    body = (
        '<!doctype html><html><head><title>Acme Company Jobs &amp; Careers</title></head>'
        '<body><p>Current Job Postings: 1</p><table><tr>'
        '<td class="job-title"><a href="https://app.testedrecruits.com/posting/101">'
        'Remote Office Assistant</a></td>'
        '<td class="job-description">'
        '<span style="display:none">hidden first cell sentinel</span>'
        '<iframe src="https://fixture.invalid/">iframe first cell sentinel</iframe>'
        '<div style="visibility:hidden"><span>visibility hidden first cell sentinel</span></div>'
        '</td>'
        '<td class="job-description"><p>Visible second cell duties.</p></td>'
        '<td class="job-apply-btn"><a href="https://app.testedrecruits.com/posting/101">'
        'Apply</a></td></tr></table></body></html>'
    ).encode()
    adapter, _ = adapter_for(body)

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible second cell duties.'
        assert 'hidden first cell sentinel' not in value
        assert 'iframe first cell sentinel' not in value
        assert 'visibility hidden first cell sentinel' not in value


def test_listing_description_preserves_visible_content_under_hidden_ancestor():
    description = (
        '<div style="visibility:hidden">'
        '<span>inherited hidden sibling sentinel</span>'
        '<span style="visibility:visible">Visible sibling role duty.</span>'
        '</div>'
        '<div style="visibility:hidden"><p>fully hidden ancestor sentinel</p></div>'
        '<p style="visibility:hidden; visibility:visible">Visible declared duty.</p>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible sibling role duty. Visible declared duty.'
        for sentinel in (
            'inherited hidden sibling sentinel',
            'fully hidden ancestor sentinel',
        ):
            assert sentinel not in value


def test_listing_description_preserves_visible_sibling_spacing_under_hidden_ancestor():
    description = (
        '<div style="visibility:hidden">\n'
        '  <span style="visibility:visible"><strong>Visible</strong></span>\n'
        '  <span>hidden sibling sentinel</span>\n'
        '  <span style="visibility:visible"><em>sibling duty.</em></span>\n'
        '</div>\n'
        '<p>Visible tail duty.</p>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible sibling duty. Visible tail duty.'
        assert 'hidden sibling sentinel' not in value


def test_listing_description_omits_clipped_words_and_preserves_visible_text():
    description = (
        '<p>Visible role '
        '<span style="clip-path: inset(50%)">clipped listing sentinel</span> '
        '<span style="height:0; overflow:hidden">overflow listing sentinel</span>'
        'duty.</p>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible role duty.'
        assert 'clipped listing sentinel' not in value
        assert 'overflow listing sentinel' not in value


def test_listing_description_matches_first_duplicate_attribute_semantics():
    description = (
        '<p style="display:block" style="display:none">Visible duplicate role duty.</p>'
        '<span style="visibility:hidden" style="visibility:visible">'
        'hidden duplicate sentinel</span>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible duplicate role duty.'
        assert 'hidden duplicate sentinel' not in value


def test_listing_description_honors_css_cascade_precedence():
    description = (
        '<span style="display:none; all:initial">Visible reset duty.</span> '
        '<span style="white-space: pre; white-space-collapse: collapse">'
        '  collapsed  duty.  </span> '
        '<span style="width:0; overflow:hidden; overflow-x:visible">'
        ' visible overflow duty.</span>'
        '<span style="display:none"> hidden reset sentinel</span>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible reset duty. collapsed duty. visible overflow duty.'
        assert 'hidden reset sentinel' not in value


def test_listing_description_resolves_inherited_overflow_and_reset_styles():
    description = (
        '<div style="overflow:hidden"><span style="overflow:inherit; height:0">'
        'hidden inherited overflow</span></div>'
        '<p style="display:block; all:initial">Visible reset role duty.</p>'
        '<span style="visibility:hidden">hidden '
        '<span style="all:initial">Visible reset child.</span></span>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible reset role duty. Visible reset child.'
        assert 'hidden inherited overflow' not in value


def test_listing_description_omits_calculated_inherited_clipping_and_preserves_labels():
    description = (
        '<p>Visible <span style="width:calc(0px); overflow:hidden">'
        'hidden calc width</span> label.</p>'
        '<div style="height:calc(0px)"><span style="height:inherit; overflow:hidden">'
        'hidden inherited calc height</span></div>'
        '<pre>  Visible  <span style="width:min(0px, 10px); overflow:hidden">'
        'hidden min width</span>  label  </pre>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible label. Visible label'
        for sentinel in (
            'hidden calc width',
            'hidden inherited calc height',
            'hidden min width',
        ):
            assert sentinel not in value


def test_listing_description_handles_calculated_axis_sizes_and_exponent_syntax():
    description = (
        '<p>Visible <span style="width:0e0px; overflow-x:hidden">'
        'hidden exponent</span> label.</p>'
        '<p>Visible <span style="width:calc(0px+0px); overflow-x:hidden">'
        'kept invalid calc</span> label.</p>'
        '<div style="width:calc(0px + 0px)"><div style="width:inherit">'
        '<div style="width:100%; overflow-x:hidden; height:10px">'
        'hidden nested pct</div></div></div>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible label. Visible kept invalid calc label.'
        for sentinel in ('hidden exponent', 'hidden nested pct'):
            assert sentinel not in value


def test_listing_description_resolves_nested_auto_width_and_calc_unary_syntax():
    description = (
        '<div style="width:calc(0px)"><div>Visible '
        '<div style="width:100%; overflow-x:hidden; height:10px">'
        'hidden nested auto</div>label</div></div>'
        '<p>Visible <span style="width:calc(- 0px); overflow-x:hidden">'
        'kept invalid unary</span> label.</p>'
        '<p>Visible <span style="width:calc(-0px); overflow-x:hidden">'
        'hidden valid unary</span> label.</p>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == (
            'Visible label Visible kept invalid unary label. Visible label.'
        )
        assert 'hidden nested auto' not in value
        assert 'hidden valid unary' not in value


def test_listing_description_resolves_flex_and_grid_zero_child_visibility():
    description = (
        '<p>Visible <span style="display:inline-flex">'
        '<span style="flex:0 0 0px; overflow:hidden">hidden flex basis</span>'
        '<span>flex label</span></span> label.</p>'
        '<p>Grid <span style="display:inline-grid; '
        'grid-template-columns:0px 1fr; width:200px">'
        '<span style="overflow:hidden">hidden grid zero</span>'
        '<span>grid label</span></span> label.</p>'
        '<p>Invalid <span style="display:inline-flex">'
        '<span style="flex:0 0 calc(0px+0px); overflow:hidden">'
        'kept invalid flex</span> <span>calc</span></span> label.</p>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == (
            'Visible flex label label. Grid grid label label. '
            'Invalid kept invalid flex calc label.'
        )
        assert 'hidden flex basis' not in value
        assert 'hidden grid zero' not in value


def test_listing_description_preserves_grid_labels_after_zero_track_child():
    description = (
        '<p>Grid <span style="display:inline-grid; '
        'grid-template-columns:0px minmax(0px, 100%); width:200px">'
        '<span style="overflow:hidden">hidden zero grid</span>'
        '<span style="overflow:hidden">visible percentage label</span>'
        '</span> label.</p>'
    )
    adapter, _ = adapter_for(listing(
        count=1,
        rows=[('101', 'Remote Office Assistant', description)],
    ))

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Grid visible percentage label label.'
        assert 'hidden zero grid' not in value


def test_listing_description_skips_closed_container_cell_for_later_visible_cell():
    body = (
        '<!doctype html><html><head><title>Acme Company Jobs &amp; Careers</title></head>'
        '<body><p>Current Job Postings: 1</p><table><tr>'
        '<td class="job-title"><a href="https://app.testedrecruits.com/posting/101">'
        'Remote Office Assistant</a></td>'
        '<td class="job-description">'
        '<dialog><p>closed dialog first cell sentinel</p></dialog>'
        '<details><p>closed details first cell sentinel</p></details>'
        '<div style="content-visibility:hidden">content visibility first cell sentinel</div>'
        '</td>'
        '<td class="job-description"><p>Visible second cell duties.</p></td>'
        '<td class="job-apply-btn"><a href="https://app.testedrecruits.com/posting/101">'
        'Apply</a></td></tr></table></body></html>'
    ).encode()
    adapter, _ = adapter_for(body)

    batch = adapter.search()

    raw_description = batch.items[0].raw['description']
    normalized_description = adapter.normalize(batch.items[0].raw)['description']
    for value in (raw_description, normalized_description):
        assert value == 'Visible second cell duties.'
        for sentinel in (
            'closed dialog first cell sentinel',
            'closed details first cell sentinel',
            'content visibility first cell sentinel',
        ):
            assert sentinel not in value


def test_injected_transport_routes_through_shared_bounded_http_client(monkeypatch):
    """Reproduce the direct seam through a mock endpoint and shared client."""
    created = []
    real_client = testedrecruits_module.SourceHttpClient

    class RecordingClient(real_client):
        def __init__(self, **kwargs):
            created.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(testedrecruits_module, 'SourceHttpClient', RecordingClient)
    adapter, requests = adapter_for(listing())

    batch = adapter.search()

    assert batch.complete_inventory is True
    assert len(requests) == 1
    request = requests[0]
    assert request.method == 'GET'
    assert str(request.url) == 'https://app.testedrecruits.com/embedJobs/7/acme-company'
    assert request.headers['user-agent'] == 'MJobs-Discovery/1.0'
    assert request.headers['accept'] == 'text/html'
    assert len(created) == 1
    options = created[0]
    assert options['request_timeout'] == 10
    assert options['rate_limit'] == 60
    assert options['max_body_bytes'] == testedrecruits_module.MAX_BODY_BYTES
    assert options['watcher_name'] == 'mjobs-testedrecruits-cancellation'
    assert options['log_label'] == 'testedrecruits'
    assert options['admit_rate_limit'] is False
    assert isinstance(options['transport'], testedrecruits_module._ListingTransport)


def test_shared_transport_accepts_xhtml_and_preserves_media_and_length_gates():
    xhtml = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'content-type': 'application/xhtml+xml; charset=utf-8'}, content=listing(),
    ))
    assert TestedRecruits('7/acme-company', transport=xhtml).search().complete_inventory is True

    invalid_stream = TrackingStream([b'not html'])
    invalid = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'content-type': 'application/json'}, stream=invalid_stream,
    ))
    with pytest.raises(SourceError, match='SOURCE_INVALID_CONTENT_TYPE'):
        TestedRecruits('7/acme-company', transport=invalid).search()
    assert invalid_stream.started is False
    assert invalid_stream.closed is True

    oversize_stream = TrackingStream([listing()])
    oversize = httpx.MockTransport(lambda request: httpx.Response(
        200,
        headers={
            'content-type': 'text/html',
            'content-length': str(testedrecruits_module.MAX_BODY_BYTES + 1),
        },
        stream=oversize_stream,
    ))
    with pytest.raises(SourceError, match='SOURCE_PAYLOAD_LIMIT'):
        TestedRecruits('7/acme-company', transport=oversize).search()
    assert oversize_stream.started is False
    assert oversize_stream.closed is True


@pytest.mark.parametrize('cancelled_at_check', [1, 2, 3, 4])
def test_early_cancellation_closes_injected_transport_without_sending_request(cancelled_at_check):
    stop = RuntimeError('operation cancelled')
    checks = {'count': 0}

    def check():
        checks['count'] += 1
        if checks['count'] == cancelled_at_check:
            raise stop

    def unexpected_request(_request):
        raise AssertionError('early cancellation must not send a request')

    transport = ClosingMockTransport(unexpected_request)
    adapter = TestedRecruits('7/acme-company', transport=transport, check=check)

    with pytest.raises(RuntimeError) as failure:
        adapter.search()

    assert failure.value is stop
    assert transport.requests == 0
    assert transport.closed == 1
    assert adapter.health() != 'HEALTHY'


def test_shared_transport_keeps_redirect_and_transport_failure_cooldowns():
    redirect_requests = []

    def redirect(request):
        redirect_requests.append(request)
        return httpx.Response(302, headers={'location': 'https://evil.example/'})

    with pytest.raises(SourceError, match='SOURCE_REDIRECT_BLOCKED') as redirect_failure:
        TestedRecruits('7/acme-company', transport=httpx.MockTransport(redirect)).search()
    assert redirect_failure.value.retry_seconds == 60
    assert len(redirect_requests) == 1

    for error_type, code in (
        (httpx.ConnectTimeout, 'SOURCE_TIMEOUT'),
        (httpx.ConnectError, 'SOURCE_NETWORK_ERROR'),
    ):
        def failing(_request, selected=error_type):
            raise selected('synthetic private transport detail')

        with pytest.raises(SourceError, match=code) as failure:
            TestedRecruits('7/acme-company', transport=httpx.MockTransport(failing)).search()
        assert failure.value.retry_seconds == 60


@pytest.mark.parametrize(('status', 'expected_code'), [
    (401, 'SOURCE_HTTP_401'),
    (403, 'SOURCE_HTTP_403'),
    (404, 'SOURCE_HTTP_404'),
    (429, 'SOURCE_RATE_LIMITED'),
    (500, 'SOURCE_HTTP_500'),
    (503, 'SOURCE_HTTP_503'),
])
def test_injected_path_preserves_legacy_status_classifications_and_cooldowns(status, expected_code):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, headers={'retry-after': '45'})

    transport = ClosingMockTransport(respond)
    with pytest.raises(SourceError, match='^' + expected_code + '$') as failure:
        TestedRecruits('7/acme-company', transport=transport).search()

    assert failure.value.retry_seconds == 60
    assert len(requests) == 1
    assert transport.closed == 1


def test_falsey_injected_transport_remains_authoritative():
    class FalseyTransport(httpx.MockTransport):
        def __bool__(self):
            return False

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, headers={'content-type': 'text/html'}, content=listing())

    adapter = TestedRecruits('7/acme-company', transport=FalseyTransport(respond))
    assert adapter.search().complete_inventory is True
    assert len(requests) == 1


@pytest.mark.parametrize('tenant', [
    '0/acme', '01/acme', '7/../other', '7/acme?next=x', '7/acme/extra', 'https://other.test/x',
    '7/acme#frag', '7/acme@evil', '7\\acme', '127.0.0.1/acme', '9999999999/acme',
    '7/Acme', '7/a--b', '7/-a', '7/a-', '7/' + 'a' * 86,
])
def test_invalid_tenant_is_rejected(tenant):
    with pytest.raises(ValueError, match='SOURCE_INVALID_TENANT'):
        TestedRecruits(tenant)


def test_production_public_client_gate_rejects_invalid_media_type(monkeypatch):
    calls, closed = actual_public_client_seam(
        monkeypatch, listing_content_type='application/json',
    )
    adapter = TestedRecruits('7/acme-company')

    with pytest.raises(SourceError, match='SOURCE_INVALID_CONTENT_TYPE'):
        adapter.search()

    assert adapter.health() != 'HEALTHY'
    assert len(calls) == 2
    assert len(closed) == 1


def test_production_reading_keeps_public_company_client_instead_of_injected_shared_client(monkeypatch):
    calls, closed = actual_public_client_seam(monkeypatch)

    def unexpected_client(**_kwargs):
        raise AssertionError('production reading must keep the public company client')

    monkeypatch.setattr(testedrecruits_module, 'SourceHttpClient', unexpected_client)
    adapter = TestedRecruits('7/acme-company')

    assert adapter.search().complete_inventory is True
    assert len(calls) == 2
    assert len(closed) == 1


@pytest.mark.parametrize('body', [
    listing(count=3),
    listing(rows=[('101', 'One', 'A'), ('101', 'Duplicate', 'B')]),
    listing(extra='<a rel="next" href="?page=2">Next</a>'),
    b'<html><head><title>Acme Company Jobs &amp; Careers</title></head><body><p>No current openings.</p></body></html>',
    listing(extra='<p>Current Job Postings: 1</p>'),
])
def test_incomplete_or_ambiguous_inventory_is_not_complete(body):
    adapter, _ = adapter_for(body)
    batch = adapter.search()
    assert batch.complete_inventory is False


def test_zero_count_is_complete_but_missing_count_is_not():
    adapter, _ = adapter_for(
        b'<html><head><title>Acme Company Jobs &amp; Careers</title></head>'
        b'<body><p>Current Job Postings: 0</p></body></html>'
    )
    assert adapter.search().complete_inventory is True
    adapter, _ = adapter_for(
        b'<html><head><title>Acme Company Jobs &amp; Careers</title></head>'
        b'<body><p>No current openings.</p></body></html>'
    )
    assert adapter.search().complete_inventory is False


def test_real_public_company_client_api_is_used_without_context_manager(monkeypatch):
    calls, closed = actual_public_client_seam(monkeypatch)
    adapter = TestedRecruits('7/acme-company', request_timeout=45, rate_limit=7, concurrency=3)

    batch = adapter.search()

    assert batch.complete_inventory is True
    assert len(batch.items) == 2
    assert calls == [
        'https://app.testedrecruits.com/robots.txt',
        'https://app.testedrecruits.com/embedJobs/7/acme-company',
    ]
    assert len(closed) == 1
    assert closed[0]._policy.rate_limit == 7
    assert closed[0]._policy.request_timeout == 45
    assert closed[0]._policy.concurrency == 3


@pytest.mark.parametrize('body', [
    listing().replace(b'<title>Acme Company Jobs &amp; Careers</title>', b''),
    listing().replace(b'<title>Acme Company Jobs &amp; Careers</title>', b'<title>Access Denied</title>'),
])
def test_missing_or_unrelated_company_title_cannot_produce_complete_healthy_inventory(monkeypatch, body):
    calls, closed = actual_public_client_seam(monkeypatch, body=body)
    adapter = TestedRecruits('7/acme-company')

    with pytest.raises(SourceError, match='SOURCE_INVALID_FORMAT'):
        adapter.search()

    assert adapter.health() != 'HEALTHY'
    assert len(calls) == 2
    assert len(closed) == 1


def test_truncated_html_is_rejected():
    adapter, _ = adapter_for(
        b'<html><head><title>Acme Company Jobs &amp; Careers</title></head>'
        b'<body><p>Current Job Postings: 2</p>'
    )
    with pytest.raises(SourceError, match='SOURCE_TRUNCATED'):
        adapter.search()


def test_foreign_posting_host_fails_closed():
    body = listing().replace(
        b'https://app.testedrecruits.com/posting/101', b'https://evil.example/posting/101', 1,
    )
    adapter, _ = adapter_for(body)
    with pytest.raises(SourceError, match='SOURCE_INVALID_FORMAT'):
        adapter.search()


@pytest.mark.parametrize('href', [
    'http://app.testedrecruits.com/posting/101',
    'https://evil.example/posting/101',
    'https://app.testedrecruits.com:444/posting/101',
    'https://user:pass@app.testedrecruits.com/posting/101',
    'https://app.testedrecruits.com/posting/101?next=x',
    'https://app.testedrecruits.com/posting/101#frag',
    'https://app.testedrecruits.com/posting/0',
    'https://app.testedrecruits.com/posting/101/extra',
])
def test_unsafe_posting_links_are_denied_without_following_them(href):
    body = listing().replace(
        b'https://app.testedrecruits.com/posting/101', href.encode(), 1,
    )
    adapter, requests = adapter_for(body)
    with pytest.raises(SourceError, match='SOURCE_INVALID_FORMAT'):
        adapter.search()
    assert len(requests) == 1
    assert str(requests[0].url) == 'https://app.testedrecruits.com/embedJobs/7/acme-company'


def test_mismatched_apply_link_target_is_rejected():
    body = listing().replace(
        b'<td class="job-apply-btn"><a href="https://app.testedrecruits.com/posting/101">Apply</a></td>',
        b'<td class="job-apply-btn"><a href="https://app.testedrecruits.com/posting/102">Apply</a></td>',
        1,
    )
    adapter, _ = adapter_for(body)
    with pytest.raises(SourceError, match='SOURCE_INVALID_FORMAT'):
        adapter.search()


def test_normalize_rejects_untrusted_external_posting_url():
    adapter, _ = adapter_for(listing())
    raw = adapter.search().items[0].raw
    raw['posting_url'] = 'https://evil.example/posting/101'
    with pytest.raises(SourceError, match='SOURCE_INVALID_JOB'):
        adapter.normalize(raw)


@pytest.mark.parametrize('company_name', [None, '', 17])
def test_normalize_rejects_missing_empty_or_non_string_observed_company(company_name):
    adapter, _ = adapter_for(listing())
    raw = dict(adapter.search().items[0].raw)
    if company_name is None:
        raw.pop('company_name')
    else:
        raw['company_name'] = company_name

    with pytest.raises(SourceError, match='SOURCE_INVALID_JOB'):
        adapter.normalize(raw)


def test_listing_body_overflow_is_rejected():
    adapter, _ = adapter_for(listing(extra='x' * 2_100_000))
    with pytest.raises(SourceError, match='SOURCE_PAYLOAD_LIMIT'):
        adapter.search()


def test_path_redirect_and_cancellation_are_rejected():
    redirect = httpx.MockTransport(lambda request: httpx.Response(302, headers={'location': 'https://evil.example/'}))
    with pytest.raises(SourceError, match='SOURCE_REDIRECT_BLOCKED'):
        TestedRecruits('7/acme-company', transport=redirect).search()
    with pytest.raises(RuntimeError, match='cancelled'):
        TestedRecruits('7/acme-company', transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=listing())
        ), check=lambda: (_ for _ in ()).throw(RuntimeError('cancelled'))).search()


@pytest.mark.parametrize(('failure', 'robots_status', 'listing_status'), [
    ('ROBOTS_DENIED', 403, 200),
    ('HTTP_STATUS_BLOCKED', 200, 403),
])
def test_production_public_client_gates_prevent_denied_pages_from_becoming_empty_inventory(
    monkeypatch, failure, robots_status, listing_status,
):
    calls, closed = actual_public_client_seam(
        monkeypatch, robots_status=robots_status, listing_status=listing_status,
    )
    adapter = TestedRecruits('7/acme-company', request_timeout=45, rate_limit=7, concurrency=3)
    with pytest.raises(SourceError, match=failure):
        adapter.search()
    assert adapter.health() != 'HEALTHY'
    assert len(closed) == 1
    assert len(calls) == (1 if failure == 'ROBOTS_DENIED' else 2)


def test_production_public_client_preserves_cancellation(monkeypatch):
    from services.company_discovery.public_client import PublicCompanyClient

    class Cancelled(RuntimeError):
        pass

    calls = []
    closed = []
    cancel = [False]
    real_close = PublicCompanyClient.close

    def check():
        if cancel[0]:
            raise Cancelled('operation cancelled')

    def request_once(client, url, deadline):
        calls.append(url)
        if url.endswith('/robots.txt'):
            cancel[0] = True
            return httpx.Response(200, content=b'User-agent: *\nAllow: /\n',
                                  request=httpx.Request('GET', url))
        client.check()
        raise AssertionError('cancellation should stop the listing request')

    def close(client):
        closed.append(client)
        real_close(client)

    monkeypatch.setattr(PublicCompanyClient, '_request_once', request_once)
    monkeypatch.setattr(PublicCompanyClient, 'close', close)
    with pytest.raises(Cancelled, match='operation cancelled'):
        TestedRecruits('7/acme-company', check=check).search()
    assert len(calls) == 2
    assert calls[0].endswith('/robots.txt')
    assert calls[1] == 'https://app.testedrecruits.com/embedJobs/7/acme-company'
    assert len(closed) == 1


def test_slow_body_hits_worker_deadline():
    class SlowBody(httpx.SyncByteStream):
        def __iter__(self):
            import time
            time.sleep(0.03)
            yield listing()

    check = lambda: None
    check.remaining_seconds = lambda: 0.01
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'content-type': 'text/html'}, stream=SlowBody()))
    with pytest.raises(SourceError, match='SOURCE_TIME_LIMIT'):
        TestedRecruits('7/acme-company', transport=transport, check=check).search()
