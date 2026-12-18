"""PostgreSQL witness: one verified-domain feed receipt under a held late profile lock.

Opt-in only: set MJOBS_TEST_POSTGRES_URL to an explicitly disposable loopback
mjobs_test* database. The inherited bootstrap fixture owns one migrated schema
per test; this module never discovers a URL from the environment beyond that
variable and never launches a database.

Scenario (synthetic profile, request and claimed attempt; controlled HTTP only):
1. The claimed operation runs at attempt 1 (claim() moves attempt_count 0 -> 1).
   The controller lock is bound to the exact audited call site in
   services/company_discovery/flywheel.py: the ``current_profile_version``
   ``SELECT career_profiles.version ... FOR SHARE SKIP LOCKED`` inside
   ``discover_company_source``. Earlier skip-locked profile reads, such as those
   in requests.py during authorization, are recorded and allowed to pass through
   unlocked. When the audited statement is reached, a third connection holds an
   exclusive row lock on the exact profile row, so the skip-locked read returns
   no version and publication is refused with DISCOVERY_PROFILE_CHANGED. The
   refusal leaves earlier, separately committed partial side effects visible
   and writes no COMPANY_SOURCE_DISCOVERED receipt.
2. The refusal is a non-transient code, so the operation is not requeued.
   retry_dead_letter() must refuse the still-RUNNING attempt. This module does
   not claim any product path that retries a BLOCKED operation. The publication
   is re-attempted within the same claimed attempt 1, never by inventing
   attempt 2.
3. After the lock is released, two isolated PostgreSQL actors race the same
   publication. Exactly one durable receipt, bound to attempt 1 and timestamped
   no earlier than that attempt's start, must survive a reopened Store readback.

Not established by execution in this change: nothing here has been run against
PostgreSQL, and the audited-site binding is verified only statically.
"""
from collections.abc import Mapping
from datetime import datetime
import os
from pathlib import Path
import sys
import unittest
from threading import Barrier, Event, Thread
from unittest.mock import patch

import httpx
from sqlalchemy import event, select
from sqlalchemy.exc import NoResultFound

from fixtures.postgres_ci_template import disposable_url
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration import test_aggregator_bootstrap_postgres as bootstrap_pg


POSTGRES_URL = os.environ.get('MJOBS_TEST_POSTGRES_URL')
FEED_URL = 'https://acme.example/careers/jobs.xml'
POSTING_URL = 'https://acme.example/careers/jobs/senior-python-engineer-1003'
FEED_BODY = (
    '<rss version="2.0"><channel><item><guid>1003</guid>'
    '<title>Senior Python Engineer</title>'
    '<description>Build Python and SQL services for the Acme platform.</description>'
    f'<link>{POSTING_URL}</link></item></channel></rss>'
)
# The profiles model maps to the ``career_profiles`` table; derive the exact
# prefix from the model so the SQL gate can never drift from the audited read.
LATE_PROFILE_READ = f'SELECT {m.profiles.name.upper()}.VERSION FROM {m.profiles.name.upper()}'
FLYWHEEL = (Path(__file__).resolve().parents[2] / 'services' / 'company_discovery' / 'flywheel.py')
FLYWHEEL_FUNCTION = 'discover_company_source'
AUDIT_MARKER = 'current_profile_version = connection.execute(select(m.profiles.c.version)'


def _audited_fence_lines():
    """Inclusive 1-based line span of the audited late profile read, fail-closed if absent."""
    lines = FLYWHEEL.read_text(encoding='utf-8').splitlines()
    starts = [index for index, line in enumerate(lines) if AUDIT_MARKER in line]
    if len(starts) != 1:
        raise AssertionError(f'audited late profile read marker must occur exactly once, found {len(starts)}')
    end = next((index for index in range(starts[0], len(lines))
                if 'scalar_one_or_none()' in lines[index]), None)
    if end is None:
        raise AssertionError('audited late profile read has no terminating scalar_one_or_none()')
    return starts[0] + 1, end + 1


def _is_audited_fence(filename, function_name, lineno, locals_):
    """Pure oracle: only this discover_company_source frame, lines and stage context match."""
    try:
        resolved = Path(filename).resolve()
    except OSError:
        return False
    if resolved != FLYWHEEL or function_name != FLYWHEEL_FUNCTION:
        return False
    first, last = _audited_fence_lines()
    if not first <= lineno <= last:
        return False
    authorization = locals_.get('current_authorization')
    operation = locals_.get('current_operation')
    return (isinstance(authorization, Mapping)
            and authorization.get('authorization') == 'VERIFIED_DOMAIN'
            and type(locals_.get('operation_attempt')) is int
            and locals_.get('operation_attempt') == 1
            and isinstance(operation, Mapping)
            and operation.get('state') == 'RUNNING')


def _matches_late_profile_read(statement):
    normalized = ' '.join(statement.split()).upper()
    return normalized.startswith(LATE_PROFILE_READ) and 'FOR SHARE SKIP LOCKED' in normalized


# Fixed controller dispositions. Exception text, SQL parameters and driver messages are
# never copied into diagnostics; only these tokens and bounded integer counts are.
LOCK_NOT_AVAILABLE_SQLSTATE = '55P03'
CONTROLLER_FENCE_NOT_REACHED = 'FENCE_NOT_REACHED'
CONTROLLER_PROFILE_LOCK_NOT_AVAILABLE = 'PROFILE_LOCK_NOT_AVAILABLE'
CONTROLLER_PROFILE_ROW_MISSING = 'PROFILE_ROW_MISSING'
CONTROLLER_OTHER = 'CONTROLLER_OTHER'
CONTROLLER_DISPOSITIONS = frozenset({
    CONTROLLER_FENCE_NOT_REACHED, CONTROLLER_PROFILE_LOCK_NOT_AVAILABLE,
    CONTROLLER_PROFILE_ROW_MISSING, CONTROLLER_OTHER,
})
GATE_COUNT_KEYS = ('eligible', 'target_fence', 'flywheel_other', 'requests', 'other_issuer', 'unresolved')
ACTOR_RESULT_CLASSES = frozenset({'NONE', 'PROFILE_CHANGED', 'PUBLIC_FETCH_OTHER', 'OTHER'})
DIAGNOSTIC_COUNT_CAP = 99


class FenceNotReached(RuntimeError):
    """Typed holder-side timeout: the audited late profile fence was not reached in time."""


class ProfileHoldTimeout(RuntimeError):
    """Typed actor-side timeout: the controller did not hold the exact profile row in time."""


def _sqlstate(error):
    value = getattr(getattr(error, 'orig', None), 'sqlstate', None)
    return value if isinstance(value, str) else None


def _controller_disposition(error):
    if isinstance(error, FenceNotReached):
        return CONTROLLER_FENCE_NOT_REACHED
    if isinstance(error, NoResultFound):
        return CONTROLLER_PROFILE_ROW_MISSING
    if _sqlstate(error) == LOCK_NOT_AVAILABLE_SQLSTATE:
        return CONTROLLER_PROFILE_LOCK_NOT_AVAILABLE
    return CONTROLLER_OTHER


def _gate_bucket(filename):
    if filename == 'flywheel.py':
        return 'flywheel_other'
    if filename == 'requests.py':
        return 'requests'
    return 'other_issuer'


def _controller_summary(controller_errors, gate_counts, actor_class):
    assert all(token in CONTROLLER_DISPOSITIONS for token in controller_errors), controller_errors
    assert actor_class in ACTOR_RESULT_CLASSES, actor_class
    counts = ','.join(f'{key}={min(int(gate_counts[key]), DIAGNOSTIC_COUNT_CAP)}' for key in GATE_COUNT_KEYS)
    return f"CONTROLLER={','.join(controller_errors) or 'NONE'};GATE={counts};ACTOR={actor_class}"


def _instant(value):
    if not isinstance(value, str):
        raise AssertionError('audit timestamp must be a string')
    instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if instant.tzinfo is None:
        raise AssertionError('audit timestamp must be timezone-aware')
    return instant


def _controlled_public_request(network):
    def request_once(_client, url, _deadline):
        network.append(url)
        response_request = httpx.Request('GET', url)
        path = response_request.url.path
        if path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nAllow: /', request=response_request)
        if path == '/':
            return httpx.Response(200,
                text='<h1>Acme</h1><a href="/careers">Careers</a>', request=response_request)
        if path == '/careers':
            return httpx.Response(200, text=(
                '<h1>Acme Careers</h1><link rel="alternate" '
                'type="application/rss+xml" href="/careers/jobs.xml">'), request=response_request)
        if path == '/careers/jobs.xml':
            return httpx.Response(200, text=FEED_BODY, request=response_request,
                headers={'content-type': 'application/rss+xml'})
        if path == '/careers/jobs/senior-python-engineer-1003':
            return httpx.Response(200, text='<html><body>Acme job details</body></html>',
                                  request=response_request)
        return httpx.Response(404, request=response_request)
    return request_once


@unittest.skipUnless(POSTGRES_URL, 'Requires isolated disposable MJOBS_TEST_POSTGRES_URL')
class VerifiedDomainFeedLineagePostgresTests(unittest.TestCase):
    def setUp(self):
        # Explicit loopback mjobs_test* criterion, validated before any fixture engine.
        disposable_url(POSTGRES_URL)
        worker = bootstrap_pg.AggregatorBootstrapWorkerPostgresTests('runTest')
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        self.assertEqual(worker.case.store.engine.dialect.name, 'postgresql')
        lineage = worker._prepare_verified_domain_ordinary_second_operation()
        self.store = worker.case.store
        self.url = worker.case.url
        self.request = lineage['second_request']
        self.queued_operation = lineage['second_operation']

    def _read_state(self, store):
        with store.engine.connect() as connection:
            receipts = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
                m.audit.c.payload['discovery_request_id'].as_string() == self.request['id'],
                m.audit.c.payload['discovery_operation_id'].as_string() == self.operation['id'],
            )).mappings()]
            sources = [dict(row) for row in connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == self.request['company_id'],
                m.company_sources.c.feed_url == FEED_URL,
            )).mappings()]
            observations = [dict(row) for row in connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.company_source_id.in_([source['id'] for source in sources]),
                m.source_quality_observations.c.succeeded.is_(True),
            )).mappings()] if sources else []
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == self.operation['id'])).mappings().one())
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == self.request['id'])).mappings().one())
            starts = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.operation['id'],
                m.audit.c.action == 'OPERATION_ATTEMPT_STARTED',
            )).mappings()]
        return {'receipts': receipts, 'sources': sources, 'observations': observations,
                'operation': operation, 'request': request, 'starts': starts}

    def test_held_audited_profile_lock_refuses_then_single_attempt_bound_receipt_survives_reopen(self):
        from services.company_discovery.flywheel import discover_company_source
        from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
        from services.company_discovery.requests import authorize_discovery_request
        from workers.operations import OperationActionError, claim, retry_dead_letter

        # Negative oracle first: the binding must reject a same-shaped read from another file or stage.
        first_line, last_line = _audited_fence_lines()
        stage = {'current_authorization': {'authorization': 'VERIFIED_DOMAIN'},
                 'operation_attempt': 1, 'current_operation': {'state': 'RUNNING'}}
        self.assertTrue(_is_audited_fence(str(FLYWHEEL), FLYWHEEL_FUNCTION, first_line, stage))
        self.assertFalse(_is_audited_fence(str(FLYWHEEL.parent / 'requests.py'),
                                           'authorize_discovery_request', first_line, stage))
        self.assertFalse(_is_audited_fence(str(FLYWHEEL), FLYWHEEL_FUNCTION, first_line - 1, stage))
        self.assertFalse(_is_audited_fence(str(FLYWHEEL), FLYWHEEL_FUNCTION, last_line + 1, stage))
        self.assertFalse(_is_audited_fence(str(FLYWHEEL), FLYWHEEL_FUNCTION, first_line,
                                           dict(stage, operation_attempt=2)))

        # The queued operation is claimable exactly once; claim() moves 0 -> 1.
        self.operation = claim(self.store, self.queued_operation['id'])
        self.assertIsNotNone(self.operation, 'synthetic verified-domain operation must be claimable once')
        self.assertEqual(self.operation['state'], 'RUNNING')
        self.assertEqual(self.operation['attempt_count'], 1)
        self.assertEqual(self.operation['params']['discovery_request_id'], self.request['id'])
        profile_id = self.operation['params']['profile_id']
        profile_version = self.operation['params']['profile_version']
        queued_state = self._read_state(self.store)
        self.assertEqual(queued_state['request']['state'], 'QUEUED')
        self.assertEqual(queued_state['receipts'], [])

        # Two isolated PostgreSQL actors plus one controller connection, each with its own engine.
        actors = [Store(self.url), Store(self.url)]
        controller = Store(self.url)
        for store in (*actors, controller):
            self.addCleanup(store.engine.dispose)

        def run_actor(index, results, start_barrier=None):
            actor = actors[index]
            client = None
            try:
                def check():
                    return authorize_discovery_request(actor, self.operation)

                client = PublicCompanyClient(
                    self.operation['params']['candidate']['company_website'], check=check, total_timeout=30,
                )
                if start_barrier is not None:
                    start_barrier.wait(timeout=5)
                results[index]['value'] = discover_company_source(
                    actor, self.operation['params']['candidate'], client,
                    check=check,
                    profile_id=profile_id,
                    profile_version=profile_version,
                    enrollment_guard=lambda connection: authorize_discovery_request(
                        actor, self.operation, connection=connection),
                )
            except BaseException as error:
                results[index]['error'] = error
            finally:
                if client is not None:
                    client.close()

        # Phase 1: an exact held profile row lock at the audited fence refuses publication.
        fence_reached = Event()
        profile_held = Event()
        release = Event()
        controller_errors = []
        observed_matches = []
        fence_hits = []
        gate_counts = {key: 0 for key in GATE_COUNT_KEYS}

        def gate_audited_profile_read(_connection, _cursor, statement, _parameters, _context, _executemany):
            if not _matches_late_profile_read(statement):
                return
            gate_counts['eligible'] += 1
            # The statement's issuer is the nearest frame outside SQLAlchemy, so SQL
            # issued by requests.py is never attributed to flywheel.py.
            issuer = sys._getframe(1)
            while issuer is not None and 'sqlalchemy' in issuer.f_code.co_filename.lower():
                issuer = issuer.f_back
            if issuer is None:
                observed_matches.append(('unresolved-issuer', None, 0))
                gate_counts['unresolved'] += 1
                return
            site = (Path(issuer.f_code.co_filename).name, issuer.f_code.co_name, issuer.f_lineno)
            observed_matches.append(site)
            if not _is_audited_fence(issuer.f_code.co_filename, issuer.f_code.co_name,
                                     issuer.f_lineno, issuer.f_locals):
                gate_counts[_gate_bucket(site[0])] += 1
                return  # Earlier or unrelated skip-locked reads pass unlocked.
            gate_counts['target_fence'] += 1
            fence_hits.append(site)
            if len(fence_hits) == 1:
                fence_reached.set()
                if not profile_held.wait(timeout=8):
                    raise ProfileHoldTimeout('controller did not hold the exact profile row in time')

        def hold_exact_profile_row():
            try:
                if not fence_reached.wait(timeout=8):
                    raise FenceNotReached('audited late profile fence was not reached')
                with controller.engine.connect() as connection:
                    connection.execute(select(m.profiles.c.id).where(
                        m.profiles.c.id == profile_id).with_for_update(nowait=True)).scalar_one()
                    profile_held.set()
                    release.wait(timeout=15)
                    connection.rollback()
            except BaseException as error:
                controller_errors.append(_controller_disposition(error))
            finally:
                profile_held.set()

        refused = [{}]
        controller_thread = Thread(target=hold_exact_profile_row, daemon=True,
                                   name='pg-feed-lineage-profile-holder')
        actor_thread = Thread(target=run_actor, args=(0, refused), daemon=True,
                              name='pg-feed-lineage-actor-refused')
        event.listen(actors[0].engine, 'before_cursor_execute', gate_audited_profile_read)
        try:
            with patch.object(PublicCompanyClient, '_request_once',
                              new=_controlled_public_request([])):
                controller_thread.start()
                actor_thread.start()
                actor_thread.join(timeout=30)
        finally:
            release.set()
            controller_thread.join(timeout=10)
            actor_thread.join(timeout=5)
            event.remove(actors[0].engine, 'before_cursor_execute', gate_audited_profile_read)
        self.assertFalse(actor_thread.is_alive(), 'refused actor must finish within its bound')
        self.assertFalse(controller_thread.is_alive(), 'profile holder must release within its bound')
        actor_error = refused[0].get('error')
        if actor_error is None:
            actor_class = 'NONE'
        elif isinstance(actor_error, PublicFetchError):
            actor_class = 'PROFILE_CHANGED' if actor_error.code == 'DISCOVERY_PROFILE_CHANGED' else 'PUBLIC_FETCH_OTHER'
        else:
            actor_class = 'OTHER'
        self.assertEqual(controller_errors, [], 'the exact profile row lock must be acquired at the fence; '
            + _controller_summary(controller_errors, gate_counts, actor_class))
        # Strict route oracle: exactly one audited hit, reached by the real discover call site.
        self.assertEqual(len(fence_hits), 1, f'audited fence must be hit exactly once: {observed_matches}')
        self.assertEqual(fence_hits[0][:2], ('flywheel.py', FLYWHEEL_FUNCTION))
        self.assertTrue(first_line <= fence_hits[0][2] <= last_line,
            f'audited fence line {fence_hits[0][2]} must lie within {first_line}-{last_line}')
        self.assertIn(fence_hits[0], observed_matches)
        self.assertNotIn('unresolved-issuer', [site[0] for site in observed_matches])
        refusal = refused[0].get('error')
        self.assertIsInstance(refusal, PublicFetchError, refused)
        self.assertEqual(refusal.code, 'DISCOVERY_PROFILE_CHANGED')
        self.assertNotIn('value', refused[0])

        during_refusal = self._read_state(self.store)
        self.assertEqual(during_refusal['receipts'], [],
            'a refused publication must write no COMPANY_SOURCE_DISCOVERED receipt')
        # Partial side effects from earlier, separately committed transactions remain observable.
        self.assertEqual(len(during_refusal['sources']), 1)
        self.assertGreaterEqual(len(during_refusal['observations']), 1)
        self.assertEqual(during_refusal['operation']['state'], 'RUNNING')
        self.assertEqual(during_refusal['operation']['attempt_count'], 1)
        self.assertEqual(during_refusal['request']['state'], 'QUEUED')

        # A non-transient refusal is not requeued; an in-flight attempt is never dead-letter-retried.
        with self.assertRaises(OperationActionError) as refused_retry:
            retry_dead_letter(self.store, self.operation['id'])
        self.assertEqual(refused_retry.exception.code, 'OPERATION_NOT_DEAD_LETTERED')

        # Phase 2: the lock is released; two isolated actors race within the same claimed attempt 1.
        phase_two_network = []
        results = [{}, {}]
        start_barrier = Barrier(2, timeout=5)
        threads = [Thread(target=run_actor, args=(index, results, start_barrier),
                          daemon=True, name=f'pg-feed-lineage-actor-{index}') for index in range(2)]
        with patch.object(PublicCompanyClient, '_request_once',
                          new=_controlled_public_request(phase_two_network)):
            try:
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=30)
                if any(thread.is_alive() for thread in threads):
                    start_barrier.abort()
                    for thread in threads:
                        thread.join(timeout=5)
                self.assertTrue(all(not thread.is_alive() for thread in threads),
                    'both isolated PostgreSQL actors must finish before fixture cleanup')
            finally:
                start_barrier.abort()
        self.assertEqual([('error' in result) for result in results], [False, False], results)
        self.assertTrue(all(url.startswith('https://acme.example/') for url in phase_two_network))
        self.assertEqual(phase_two_network.count(FEED_URL), 2)
        source_ids = [result['value']['company_source_id'] for result in results]
        self.assertEqual(source_ids[0], source_ids[1],
            'the losing actor must idempotently read and return the winning source')

        reopened = Store(self.url)
        try:
            after = self._read_state(reopened)
        finally:
            reopened.engine.dispose()
        self.assertEqual(len(after['receipts']), 1,
            'exactly one durable COMPANY_SOURCE_DISCOVERED receipt must survive reopen')
        receipt = after['receipts'][0]
        self.assertEqual(receipt['payload']['discovery_authorization'], 'VERIFIED_DOMAIN')
        self.assertEqual(receipt['payload']['discovery_request_id'], self.request['id'])
        self.assertEqual(receipt['payload']['discovery_operation_id'], self.operation['id'])
        self.assertEqual(receipt['payload']['operation_attempt'], 1)
        self.assertEqual(receipt['payload']['company_source_id'], source_ids[0])
        self.assertEqual(len(after['sources']), 1)
        self.assertEqual(after['sources'][0]['feed_url'], FEED_URL)
        self.assertEqual(after['operation']['attempt_count'], 1)
        self.assertEqual(after['request']['state'], 'QUEUED')
        attempt_starts = [row for row in after['starts']
            if type(row['payload'].get('attempt_count')) is int
            and row['payload']['attempt_count'] == receipt['payload']['operation_attempt']]
        self.assertEqual(len(attempt_starts), 1)
        self.assertGreaterEqual(_instant(receipt['timestamp']), _instant(attempt_starts[0]['timestamp']))


class ControllerDispositionDeterministicTests(unittest.TestCase):
    """Pure, PostgreSQL-free controls for the fixed controller and gate dispositions."""

    class _Driver(Exception):
        def __init__(self, sqlstate):
            super().__init__('synthetic driver failure')
            self.sqlstate = sqlstate

    class _Wrapped(Exception):
        def __init__(self, orig):
            super().__init__('synthetic wrapped failure')
            self.orig = orig

    def test_fence_timeout_is_typed_and_checked_before_sqlstate(self):
        self.assertEqual(_controller_disposition(FenceNotReached('x')), CONTROLLER_FENCE_NOT_REACHED)
        self.assertEqual(_controller_disposition(RuntimeError('audited late profile fence was not reached')),
                         CONTROLLER_OTHER)

    def test_only_exact_lock_not_available_sqlstate_is_lock_disposition(self):
        lock = self._Wrapped(self._Driver('55P03'))
        self.assertEqual(_controller_disposition(lock), CONTROLLER_PROFILE_LOCK_NOT_AVAILABLE)
        for sqlstate in ('55P02', '23505', '40001', '', None):
            with self.subTest(sqlstate=sqlstate):
                self.assertEqual(_controller_disposition(self._Wrapped(self._Driver(sqlstate))),
                                 CONTROLLER_OTHER)
        self.assertEqual(_controller_disposition(self._Driver('55P03')), CONTROLLER_OTHER,
                         'the SQLSTATE must be read from orig, not from a bare driver error')

    def test_missing_profile_row_is_typed(self):
        self.assertEqual(_controller_disposition(NoResultFound('no row')), CONTROLLER_PROFILE_ROW_MISSING)

    def test_gate_buckets_are_fixed_per_issuer_file(self):
        self.assertEqual(_gate_bucket('flywheel.py'), 'flywheel_other')
        self.assertEqual(_gate_bucket('requests.py'), 'requests')
        self.assertEqual(_gate_bucket('other.py'), 'other_issuer')

    def test_summary_contains_only_fixed_tokens_and_bounded_counts(self):
        counts = {key: 0 for key in GATE_COUNT_KEYS}
        counts['eligible'] = 1000
        counts['requests'] = 2
        summary = _controller_summary([CONTROLLER_FENCE_NOT_REACHED], counts, 'OTHER')
        self.assertEqual(summary, 'CONTROLLER=FENCE_NOT_REACHED;GATE=eligible=99,target_fence=0,'
                                  'flywheel_other=0,requests=2,other_issuer=0,unresolved=0;ACTOR=OTHER')
        self.assertEqual(_controller_summary([], counts, 'NONE').split(';')[0], 'CONTROLLER=NONE')
        with self.assertRaises(AssertionError):
            _controller_summary(['synthetic raw text'], counts, 'NONE')
        with self.assertRaises(AssertionError):
            _controller_summary([], counts, 'raw message')

    def test_summary_never_contains_exception_text(self):
        error = self._Wrapped(self._Driver('55P03'))
        error.args = ('secret parameter value',)
        summary = _controller_summary([_controller_disposition(error)], {k: 0 for k in GATE_COUNT_KEYS}, 'NONE')
        self.assertNotIn('secret', summary)
        self.assertNotIn('55P03', summary)

    def test_late_profile_read_matcher_matches_the_audited_postgres_statement(self):
        from sqlalchemy.dialects import postgresql
        statement = select(m.profiles.c.version).where(
            m.profiles.c.id == 'profile-1').with_for_update(read=True, skip_locked=True)
        rendered = str(statement.compile(dialect=postgresql.dialect()))
        self.assertIn('career_profiles', rendered)
        self.assertTrue(_matches_late_profile_read(rendered), rendered)
        self.assertTrue(_matches_late_profile_read(rendered.replace(' FOR SHARE', '\n FOR SHARE')))
        self.assertFalse(_matches_late_profile_read(rendered.replace('SKIP LOCKED', '')))
        self.assertFalse(_matches_late_profile_read(rendered.replace('FOR SHARE', 'FOR UPDATE')))
        self.assertFalse(_matches_late_profile_read(
            'SELECT profiles.version FROM profiles WHERE profiles.id = %(id_1)s FOR SHARE SKIP LOCKED'))
