"""PostgreSQL witness: one verified-domain feed receipt under a held late profile lock.

Opt-in only: set MJOBS_TEST_POSTGRES_URL to an explicitly disposable loopback
mjobs_test* database. The inherited bootstrap fixture owns one migrated schema
per test; this module never discovers a URL from the environment beyond that
variable and never launches a database.

Scenario (synthetic profile, request and claimed attempt; controlled HTTP only):
1. The claimed operation runs at attempt 1 (claim() moves attempt_count 0 -> 1).
   A test-controlled third connection holds an exclusive row lock on the exact
   profile row at the late ``SELECT profiles.version ... FOR SHARE SKIP LOCKED``
   statement in the verified-feed audit transaction. The skip-locked read then
   returns no version and publication is refused with DISCOVERY_PROFILE_CHANGED.
   The refused publication leaves its earlier, separately committed partial
   side effects observable (company source and observation) and writes no
   COMPANY_SOURCE_DISCOVERED receipt.
2. The refusal is not a retry-eligible transient code, so the operation is not
   requeued. retry_dead_letter() must refuse the still-RUNNING attempt. The
   publication is therefore re-attempted within the same claimed attempt 1,
   never by inventing attempt 2.
3. After the lock is released, two isolated PostgreSQL actors race the same
   publication. Exactly one durable receipt, bound to attempt 1, must survive a
   reopened Store readback.

Assumptions not established by execution in this change: the first statement
matching the late-profile gate is the verified-feed audit read, and the
refusal happens at that stage. Nothing here has been run against PostgreSQL.
"""
import os
import unittest
from threading import Barrier, Event, Thread
from unittest.mock import patch

import httpx
from sqlalchemy import event, select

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
LATE_PROFILE_READ = 'SELECT PROFILES.VERSION FROM PROFILES'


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
        self.worker = worker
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
            starts = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.operation['id'],
                m.audit.c.action == 'OPERATION_ATTEMPT_STARTED',
            )).mappings()]
        return {'receipts': receipts, 'sources': sources, 'observations': observations,
                'operation': operation, 'starts': starts}

    def test_held_late_profile_lock_refuses_then_single_attempt_bound_receipt_survives_reopen(self):
        from services.company_discovery.flywheel import discover_company_source
        from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
        from services.company_discovery.requests import authorize_discovery_request
        from workers.operations import OperationActionError, claim, retry_dead_letter

        # The queued operation is claimable exactly once; claim() moves 0 -> 1.
        self.operation = claim(self.store, self.queued_operation['id'])
        self.assertIsNotNone(self.operation, 'synthetic verified-domain operation must be claimable once')
        self.assertEqual(self.operation['state'], 'RUNNING')
        self.assertEqual(self.operation['attempt_count'], 1)
        self.assertEqual(self.operation['params']['discovery_request_id'], self.request['id'])
        profile_id = self.operation['params']['profile_id']
        profile_version = self.operation['params']['profile_version']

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

        # Phase 1: an exact held profile row lock refuses the late publication.
        late_read_reached = Event()
        profile_held = Event()
        release = Event()
        controller_errors = []

        def gate_late_profile_read(_connection, _cursor, statement, _parameters, _context, _executemany):
            normalized = ' '.join(statement.split()).upper()
            if (normalized.startswith(LATE_PROFILE_READ) and 'FOR SHARE SKIP LOCKED' in normalized
                    and not late_read_reached.is_set()):
                late_read_reached.set()
                if not profile_held.wait(timeout=8):
                    raise RuntimeError('controller did not hold the exact profile row in time')

        def hold_exact_profile_row():
            try:
                if not late_read_reached.wait(timeout=8):
                    raise RuntimeError('late profile read was not reached')
                with controller.engine.connect() as connection:
                    connection.execute(select(m.profiles.c.id).where(
                        m.profiles.c.id == profile_id).with_for_update(nowait=True)).scalar_one()
                    profile_held.set()
                    release.wait(timeout=15)
                    connection.rollback()
            except BaseException as error:
                controller_errors.append(error)
            finally:
                profile_held.set()

        refused = [{}]
        controller_thread = Thread(target=hold_exact_profile_row, daemon=True,
                                   name='pg-feed-lineage-profile-holder')
        actor_thread = Thread(target=run_actor, args=(0, refused), daemon=True,
                              name='pg-feed-lineage-actor-refused')
        event.listen(actors[0].engine, 'before_cursor_execute', gate_late_profile_read)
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
            event.remove(actors[0].engine, 'before_cursor_execute', gate_late_profile_read)
        self.assertFalse(actor_thread.is_alive(), 'refused actor must finish within its bound')
        self.assertFalse(controller_thread.is_alive(), 'profile holder must release within its bound')
        self.assertEqual(controller_errors, [], 'the exact profile row lock must be acquired')
        self.assertTrue(late_read_reached.is_set(), 'the late profile read must be reached once')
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
        matching_starts = [row for row in after['starts']
            if type(row['payload'].get('attempt_count')) is int
            and row['payload']['attempt_count'] == receipt['payload']['operation_attempt']]
        self.assertEqual(len(matching_starts), 1)
