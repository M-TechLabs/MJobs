"""Ordinary verified-domain feed receipts retain their real worker attempt."""
from datetime import datetime, timedelta, timezone
from types import MethodType
import inspect
import unittest
from threading import Barrier, Thread
from unittest.mock import patch

import httpx
from sqlalchemy import event, select

from packages.persistence import models as m
from packages.persistence.store import Store


def _in_verified_domain_receipt_fence():
    """True only while the calling thread is inside discover_company_source's
    verified-domain receipt transaction: the authorization is bound, the source
    audit is assembled, and no discovery_authorization receipt has been stamped
    yet. The earlier feed-import BEGIN IMMEDIATE in the same function sees
    verified_domain_authorization unset and does not match."""
    frame = inspect.currentframe()
    try:
        while frame is not None:
            code = frame.f_code
            if code.co_name == 'discover_company_source':
                if not code.co_filename.replace('\\', '/').endswith('services/company_discovery/flywheel.py'):
                    return False
                local = frame.f_locals
                audit = local.get('source_audit')
                return (bool(local.get('verified_domain_authorization'))
                        and isinstance(audit, dict)
                        and 'discovery_authorization' not in audit)
            frame = frame.f_back
        return False
    finally:
        del frame


class VerifiedDomainFeedLineageTests(unittest.TestCase):
    def test_verified_domain_feed_receipt_binds_attempt_and_survives_retry_reopen(self):
        from apps.api.main import create_app
        from packages.persistence import store as persistence_store
        from services.company_discovery import ats_enrollment
        from services.discovery.sources import collect as source_collect
        from tests.integration.test_aggregator_bootstrap_worker import AggregatorBootstrapWorkerTests
        from workers import operations as worker_operations
        from workers.operations import retry_dead_letter
        from fastapi.testclient import TestClient

        worker = AggregatorBootstrapWorkerTests('runTest')
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        lineage = worker._prepare_verified_domain_ordinary_second_operation()
        request = lineage['second_request']
        operation = lineage['second_operation']
        original_event = lineage['original_event']
        original_payload = lineage['original_payload']
        original_source_id = lineage['original_source_id']
        greenhouse_source = lineage['greenhouse_source']

        feed_url = 'https://acme.example/careers/jobs.xml'
        posting_url = 'https://acme.example/careers/jobs/senior-python-engineer-1003'
        feed_body = (
            '<rss version="2.0"><channel><item><guid>1003</guid>'
            '<title>Senior Python Engineer</title>'
            '<description>Build Python and SQL services for the Acme platform.</description>'
            f'<link>{posting_url}</link></item></channel></rss>'
        )

        def feed_request(self, url, _deadline):
            self.network.append(url)
            request = httpx.Request('GET', url)
            path = request.url.path
            if path == '/robots.txt':
                return httpx.Response(200, text='User-agent: *\nAllow: /', request=request)
            if path in {'', '/'}:
                return httpx.Response(200, text='<h1>Acme</h1><a href="/careers">Careers</a>',
                                      request=request)
            if path == '/careers':
                return httpx.Response(200, text=(
                    '<h1>Acme Careers</h1><link rel="alternate" '
                    'type="application/rss+xml" href="/careers/jobs.xml">'), request=request)
            if path == '/careers/jobs.xml':
                return httpx.Response(200, text=feed_body, request=request,
                                      headers={'content-type': 'application/rss+xml'})
            if path == '/careers/jobs/senior-python-engineer-1003':
                return httpx.Response(200, text='<html><body>Acme job details</body></html>',
                                      request=request)
            return httpx.Response(404, request=request)

        worker._public_request = MethodType(feed_request, worker)
        real_audit = Store._audit
        injected = {'raised': False}

        def append_then_fail(store, connection, entity, action, payload):
            result = real_audit(store, connection, entity, action, payload)
            if (not injected['raised'] and action == 'COMPANY_SOURCE_DISCOVERED'
                    and payload.get('discovery_request_id') == request['id']
                    and payload.get('discovery_operation_id') == operation['id']
                    and payload.get('discovery_authorization') == 'VERIFIED_DOMAIN'):
                injected['raised'] = True
                raise RuntimeError('controlled rollback after verified feed receipt append')
            return result

        with patch.object(Store, '_audit', new=append_then_fail):
            failed = worker._execute(operation_id=operation['id'], operation_mode='PERSONAL')
        self.assertTrue(injected['raised'],
            f"fixture_stage=feed_source_audit_append status={failed.get('status')} "
            f"error_code={failed.get('error_category')}")
        self.assertEqual(failed.get('status'), 'DEAD_LETTERED',
            f"fixture_stage=feed_source_audit_rollback status={failed.get('status')} "
            f"error_code={failed.get('error_category')}")
        with worker.case.store.engine.connect() as connection:
            rolled_back = list(connection.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
                m.audit.c.payload['discovery_request_id'].as_string() == request['id'],
                m.audit.c.payload['discovery_operation_id'].as_string() == operation['id'],
            )).mappings())
            committed_sources = [dict(row) for row in connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == request['company_id'],
                m.company_sources.c.feed_url == feed_url,
            )).mappings()]
            imported_observations = ([dict(row) for row in connection.execute(
                select(m.source_quality_observations).where(
                    m.source_quality_observations.c.company_source_id == committed_sources[0]['id'],
                    m.source_quality_observations.c.succeeded.is_(True),
                )).mappings()] if committed_sources else [])
        self.assertEqual(rolled_back, [])
        self.assertEqual(len(committed_sources), 1)
        self.assertEqual(len(imported_observations), 1)

        with worker.case.store.engine.connect() as connection:
            collector = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == greenhouse_source['collector_source_id'])).mappings().one()
        retry_at = datetime.fromisoformat(collector['last_attempt']) + timedelta(
            seconds=collector['poll_interval'], microseconds=1)

        class FixedRetryClock(datetime):
            instant = retry_at

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz) if tz is not None else cls.instant.replace(tzinfo=None)

        with patch.object(persistence_store, 'datetime', FixedRetryClock), \
             patch.object(worker_operations, 'datetime', FixedRetryClock), \
             patch.object(source_collect, 'datetime', FixedRetryClock), \
             patch.object(ats_enrollment, 'datetime', FixedRetryClock):
            self.assertEqual(retry_dead_letter(worker.case.store, operation['id'])['state'], 'QUEUED')
            completed = worker._execute(operation_id=operation['id'], operation_mode='PERSONAL')
        self.assertEqual(completed['status'], 'COMPLETED', completed)
        self.assertIn('https://acme.example/', worker.network)

        with worker.case.store.engine.connect() as connection:
            current_request = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request['id'])).mappings().one()
            current_operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation['id'])).mappings().one()
            current_profile = connection.execute(select(m.profiles).where(
                m.profiles.c.id == current_request['profile_id'])).mappings().one()
            events = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
                m.audit.c.payload['discovery_request_id'].as_string() == request['id'],
                m.audit.c.payload['discovery_operation_id'].as_string() == operation['id'],
            )).mappings()]
            starts = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == operation['id'],
                m.audit.c.action == 'OPERATION_ATTEMPT_STARTED',
            )).mappings()]
            sources = [dict(row) for row in connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == request['company_id'])).mappings()]
            original_after = connection.execute(select(m.audit).where(
                m.audit.c.id == original_event['id'])).mappings().one()
        self.assertEqual(current_request['authorization'], 'VERIFIED_DOMAIN')
        self.assertEqual(current_request['operation_id'], operation['id'])
        self.assertEqual(current_request['profile_id'], request['profile_id'])
        self.assertEqual(current_request['profile_version'], request['profile_version'])
        self.assertEqual(current_profile['version'], current_request['profile_version'])
        self.assertEqual(current_operation['params']['profile_id'], current_request['profile_id'])
        self.assertEqual(current_operation['params']['profile_version'], current_request['profile_version'])
        self.assertEqual(current_operation['state'], 'COMPLETED')
        self.assertEqual(len(events), 1)
        source_event = events[0]
        self.assertEqual(source_event['payload']['discovery_authorization'], 'VERIFIED_DOMAIN')
        self.assertEqual(source_event['payload']['discovery_request_id'], request['id'])
        self.assertEqual(source_event['payload']['discovery_operation_id'], operation['id'])
        self.assertEqual(source_event['payload']['operation_attempt'], current_operation['attempt_count'])
        matching_starts = [row for row in starts
                           if type(row['payload'].get('attempt_count')) is int
                           and row['payload']['attempt_count'] == source_event['payload']['operation_attempt']]
        self.assertEqual(len(matching_starts), 1)
        feed_source = next(row for row in sources if row['id'] == source_event['payload']['company_source_id'])
        self.assertEqual(feed_source['provider'], 'rss')
        self.assertEqual(feed_source['feed_url'], feed_url)
        self.assertNotIn('profile_id', feed_source)
        self.assertEqual(feed_source['confidence'], 0.88)
        self.assertTrue(feed_source['enabled'])
        self.assertEqual(original_after['payload'], original_payload)
        self.assertEqual(next(row for row in sources if row['id'] == original_source_id)['provider'], 'greenhouse')

        requests_before_readback = list(worker.network)
        worker.case.store.engine.dispose()
        reopened = Store(worker.case.url)
        try:
            with TestClient(create_app(
                    reopened, 'http://127.0.0.1:1', worker.output_dir,
                    'redis://127.0.0.1:1/0', operation_mode='PERSONAL')) as client:
                response = client.get('/company-sources/view', params={
                    'profile_id': current_request['profile_id'],
                })
                self.assertEqual(response.status_code, 200, response.text)
                source_view = next(row for row in response.json()['company_sources']
                                   if row['id'] == feed_source['id'])
                visible_event = next(event for event in source_view['provenance']['events']
                                     if event['id'] == source_event['id'])
                self.assertEqual(source_view['confidence'], 0.88)
                self.assertEqual(visible_event['action'], 'COMPANY_SOURCE_DISCOVERED')
                self.assertEqual(visible_event['details']['company_source_id'], feed_source['id'])
        finally:
            reopened.engine.dispose()
        self.assertEqual(worker.network, requests_before_readback)

    def test_verified_domain_committed_feed_receipt_survives_later_worker_attempt(self):
        from apps.api.main import create_app
        from packages.persistence import store as persistence_store
        from services.company_discovery import ats_enrollment
        from services.discovery.sources import collect as source_collect
        from tests.integration.test_aggregator_bootstrap_worker import AggregatorBootstrapWorkerTests
        from workers import operations as worker_operations
        from workers import tasks as worker_tasks
        from workers.operations import retry_dead_letter
        from fastapi.testclient import TestClient
        from services.company_discovery.public_client import PublicFetchError

        worker = AggregatorBootstrapWorkerTests('runTest')
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        lineage = worker._prepare_verified_domain_ordinary_second_operation()
        request = lineage['second_request']
        operation = lineage['second_operation']
        feed_url = 'https://acme.example/careers/jobs.xml'
        posting_url = 'https://acme.example/careers/jobs/senior-python-engineer-1003'
        feed_body = (
            '<rss version="2.0"><channel><item><guid>1003</guid>'
            '<title>Senior Python Engineer</title>'
            '<description>Build Python and SQL services for the Acme platform.</description>'
            f'<link>{posting_url}</link></item></channel></rss>'
        )

        def feed_request(self, url, _deadline):
            self.network.append(url)
            request = httpx.Request('GET', url)
            path = request.url.path
            if path == '/robots.txt':
                return httpx.Response(200, text='User-agent: *\nAllow: /', request=request)
            if path in {'', '/'}:
                return httpx.Response(200, text='<h1>Acme</h1><a href="/careers">Careers</a>',
                                      request=request)
            if path == '/careers':
                return httpx.Response(200, text=(
                    '<h1>Acme Careers</h1><link rel="alternate" '
                    'type="application/rss+xml" href="/careers/jobs.xml">'), request=request)
            if path == '/careers/jobs.xml':
                return httpx.Response(200, text=feed_body, request=request,
                                      headers={'content-type': 'application/rss+xml'})
            if path == '/careers/jobs/senior-python-engineer-1003':
                return httpx.Response(200, text='<html><body>Acme job details</body></html>',
                                      request=request)
            return httpx.Response(404, request=request)

        worker._public_request = MethodType(feed_request, worker)
        ordinary_discovery = worker_tasks.discover_company_source
        failed_after_receipt = {'value': False}

        def commit_then_fail(*args, **kwargs):
            result = ordinary_discovery(*args, **kwargs)
            if not failed_after_receipt['value']:
                failed_after_receipt['value'] = True
                raise RuntimeError('controlled failure after committed feed receipt')
            return result

        with patch.object(worker_tasks, 'discover_company_source', new=commit_then_fail):
            failed = worker._execute(operation_id=operation['id'], operation_mode='PERSONAL')
        self.assertTrue(failed_after_receipt['value'],
            f"fixture_stage=feed_discovery_return status={failed.get('status')} "
            f"error_code={failed.get('error_category')}")
        self.assertEqual(failed.get('status'), 'DEAD_LETTERED',
            f"fixture_stage=feed_receipt_committed_before_retry status={failed.get('status')} "
            f"error_code={failed.get('error_category')}")

        with worker.case.store.engine.connect() as connection:
            committed_event = dict(connection.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
                m.audit.c.payload['discovery_request_id'].as_string() == request['id'],
                m.audit.c.payload['discovery_operation_id'].as_string() == operation['id'],
            )).mappings().one())
            first_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation['id'])).mappings().one())
            first_attempt_starts = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == operation['id'],
                m.audit.c.action == 'OPERATION_ATTEMPT_STARTED',
            )).mappings()]
        self.assertEqual(first_operation['state'], 'DEAD_LETTERED')
        self.assertEqual(first_operation['attempt_count'], 1)
        self.assertEqual(committed_event['payload']['operation_attempt'], 1)
        self.assertEqual(sum(1 for row in first_attempt_starts
            if type(row['payload'].get('attempt_count')) is int
            and row['payload']['attempt_count'] == 1), 1)

        with worker.case.store.engine.connect() as connection:
            collector = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == lineage['greenhouse_source']['collector_source_id']
            )).mappings().one()
        retry_at = datetime.fromisoformat(collector['last_attempt']) + timedelta(
            seconds=collector['poll_interval'], microseconds=1)

        class FixedRetryClock(datetime):
            instant = retry_at

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz) if tz is not None else cls.instant.replace(tzinfo=None)

        with patch.object(persistence_store, 'datetime', FixedRetryClock), \
             patch.object(worker_operations, 'datetime', FixedRetryClock), \
             patch.object(source_collect, 'datetime', FixedRetryClock), \
             patch.object(ats_enrollment, 'datetime', FixedRetryClock):
            self.assertEqual(retry_dead_letter(worker.case.store, operation['id'])['state'], 'QUEUED')
            completed = worker._execute(operation_id=operation['id'], operation_mode='PERSONAL')
        self.assertEqual(completed['status'], 'COMPLETED', completed)

        with worker.case.store.engine.connect() as connection:
            retained_events = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
                m.audit.c.payload['discovery_request_id'].as_string() == request['id'],
                m.audit.c.payload['discovery_operation_id'].as_string() == operation['id'],
            )).mappings()]
            current_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation['id'])).mappings().one())
            starts = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == operation['id'],
                m.audit.c.action == 'OPERATION_ATTEMPT_STARTED',
            )).mappings()]
            self.assertEqual(len(retained_events), 1)
            self.assertEqual(retained_events[0]['id'], committed_event['id'])
            self.assertEqual(retained_events[0]['payload'], committed_event['payload'])
            self.assertEqual(current_operation['attempt_count'], 2)
            self.assertEqual(sum(1 for row in starts
                if type(row['payload'].get('attempt_count')) is int
                and row['payload']['attempt_count'] == 1), 1)
            self.assertEqual(sum(1 for row in starts
                if type(row['payload'].get('attempt_count')) is int
                and row['payload']['attempt_count'] == 2), 1)

            # These are explicit malformed-evidence controls around a genuine
            # source receipt; they never alter the ordinary admission path.
            from services.company_discovery.ats_enrollment import (
                _attempt_start_receipt, _validate_persisted_attempt_receipt,
            )
            wrong_typed_event = dict(retained_events[0])
            wrong_typed_event['payload'] = dict(retained_events[0]['payload'], operation_attempt='1')
            with self.assertRaises(PublicFetchError):
                _validate_persisted_attempt_receipt(connection, wrong_typed_event, operation['id'])

            attempt_two_start = next(row for row in starts
                if row['payload'].get('attempt_count') == 2)
            stale_event = dict(retained_events[0], timestamp=attempt_two_start['timestamp'])
            with self.assertRaises(PublicFetchError):
                _validate_persisted_attempt_receipt(connection, stale_event, operation['id'])

            # Explicit legacy-receipt fixture: absence is preserved, never inferred.
            historical_event = dict(retained_events[0])
            historical_event['payload'] = dict(retained_events[0]['payload'])
            historical_event['payload'].pop('operation_attempt')
            historical_payload = dict(historical_event['payload'])
            self.assertIsNone(_validate_persisted_attempt_receipt(
                connection, historical_event, operation['id']))
            self.assertEqual(historical_event['payload'], historical_payload)
            with self.assertRaises(PublicFetchError):
                _attempt_start_receipt(connection, operation['id'], 3)

        requests_before_readback = list(worker.network)
        worker.case.store.engine.dispose()
        reopened = Store(worker.case.url)
        try:
            with TestClient(create_app(
                    reopened, 'http://127.0.0.1:1', worker.output_dir,
                    'redis://127.0.0.1:1/0', operation_mode='PERSONAL')) as client:
                response = client.get('/company-sources/view', params={'profile_id': 'fixture'})
                self.assertEqual(response.status_code, 200, response.text)
                source_view = next(row for row in response.json()['company_sources']
                                   if row['id'] == committed_event['payload']['company_source_id'])
                self.assertEqual(source_view['confidence'], 0.88)
                visible_event = next(event for event in source_view['provenance']['events']
                                     if event['id'] == committed_event['id'])
                self.assertEqual(visible_event['action'], 'COMPANY_SOURCE_DISCOVERED')
                self.assertEqual(visible_event['details']['company_source_id'], source_view['id'])
        finally:
            reopened.engine.dispose()
        self.assertEqual(worker.network, requests_before_readback)

        # A duplicate exact start receipt is an explicit negative fixture and
        # must be refused independently of the completed normal readback.
        with worker.case.store.engine.begin() as connection:
            worker.case.store._audit(connection, operation['id'], 'OPERATION_ATTEMPT_STARTED', {
                'attempt_count': 1, 'controlled_negative_fixture': True,
            })
        with worker.case.store.engine.connect() as connection:
            with self.assertRaises(PublicFetchError):
                _attempt_start_receipt(connection, operation['id'], 1)

    def test_verified_domain_feed_receipt_is_single_under_two_sqlite_actors(self):
        from services.company_discovery.flywheel import discover_company_source
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.requests import authorize_discovery_request
        from tests.integration.test_aggregator_bootstrap_worker import AggregatorBootstrapWorkerTests
        from workers.operations import claim

        worker = AggregatorBootstrapWorkerTests('runTest')
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        lineage = worker._prepare_verified_domain_ordinary_second_operation()
        request = lineage['second_request']
        queued_operation = lineage['second_operation']
        operation = claim(worker.case.store, queued_operation['id'])
        self.assertIsNotNone(operation, 'synthetic verified-domain operation must be claimable once')
        self.assertEqual(operation['state'], 'RUNNING')
        self.assertEqual(operation['attempt_count'], 1)
        self.assertEqual(operation['params']['discovery_request_id'], request['id'])

        actors = [Store(worker.case.url), Store(worker.case.url)]
        for actor in actors:
            self.addCleanup(actor.engine.dispose)
        begin_barrier = Barrier(2, timeout=8)
        start_barrier = Barrier(2, timeout=5)
        fence_hits = [0, 0]
        results = [{}, {}]
        threads = []

        def gate_verified_receipt_fence(actor_index):
            def before_cursor_execute(_connection, _cursor, statement, _parameters,
                                      _context, _executemany):
                normalized = ' '.join(statement.split()).upper()
                # Gate by transaction context, not statement ordinal: only the
                # BEGIN IMMEDIATE that opens the verified-domain receipt transaction
                # (before any receipt is stamped) counts as the fence.
                if normalized == 'BEGIN IMMEDIATE' and _in_verified_domain_receipt_fence():
                    fence_hits[actor_index] += 1
                    if fence_hits[actor_index] == 1:
                        begin_barrier.wait(timeout=8)
            return before_cursor_execute

        listeners = [gate_verified_receipt_fence(index) for index in range(2)]
        for actor, listener in zip(actors, listeners):
            event.listen(actor.engine, 'before_cursor_execute', listener)

        feed_url = 'https://acme.example/careers/jobs.xml'
        posting_url = 'https://acme.example/careers/jobs/senior-python-engineer-1003'
        feed_body = (
            '<rss version="2.0"><channel><item><guid>1003</guid>'
            '<title>Senior Python Engineer</title>'
            '<description>Build Python and SQL services for the Acme platform.</description>'
            f'<link>{posting_url}</link></item></channel></rss>'
        )
        network = []

        def pretend_request(_client, url, _deadline):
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
                return httpx.Response(200, text=feed_body, request=response_request,
                    headers={'content-type': 'application/rss+xml'})
            if path == '/careers/jobs/senior-python-engineer-1003':
                return httpx.Response(200, text='<html><body>Acme job details</body></html>',
                                      request=response_request)
            return httpx.Response(404, request=response_request)

        def run_actor(actor_index):
            actor = actors[actor_index]
            client = None
            try:
                def check():
                    return authorize_discovery_request(actor, operation)

                client = PublicCompanyClient(
                    operation['params']['candidate']['company_website'], check=check, total_timeout=30,
                )
                start_barrier.wait(timeout=5)
                results[actor_index]['value'] = discover_company_source(
                    actor, operation['params']['candidate'], client,
                    check=check,
                    profile_id=operation['params']['profile_id'],
                    profile_version=operation['params']['profile_version'],
                    enrollment_guard=lambda connection: authorize_discovery_request(
                        actor, operation, connection=connection),
                )
            except BaseException as error:
                results[actor_index]['error'] = error
            finally:
                if client is not None:
                    client.close()

        with patch.object(PublicCompanyClient, '_request_once', new=pretend_request):
            try:
                for index in range(2):
                    thread = Thread(target=run_actor, args=(index,), daemon=True,
                                    name=f'verified-domain-sqlite-actor-{index}')
                    threads.append(thread)
                    thread.start()
                for thread in threads:
                    thread.join(timeout=25)
                if any(thread.is_alive() for thread in threads):
                    start_barrier.abort()
                    begin_barrier.abort()
                    for thread in threads:
                        thread.join(timeout=5)
                self.assertTrue(all(not thread.is_alive() for thread in threads),
                    'both synthetic SQLite actors must finish before fixture cleanup')
            finally:
                start_barrier.abort()
                begin_barrier.abort()
                for thread in threads:
                    thread.join(timeout=5)
                for actor, listener in zip(actors, listeners):
                    event.remove(actor.engine, 'before_cursor_execute', listener)

        self.assertEqual(fence_hits, [1, 1],
            'both actors must reach the verified-domain receipt fence exactly once and rendezvous there')
        self.assertEqual([('error' in result) for result in results], [False, False], results)
        self.assertTrue(all(url.startswith('https://acme.example/') for url in network))
        self.assertEqual(network.count(feed_url), 2)
        source_ids = [result['value']['company_source_id'] for result in results]
        self.assertEqual(source_ids[0], source_ids[1],
            'the losing actor must idempotently read/return the winning source')

        reopened = Store(worker.case.url)
        try:
            with reopened.engine.connect() as connection:
                receipts = [dict(row) for row in connection.execute(select(m.audit).where(
                    m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
                    m.audit.c.payload['discovery_request_id'].as_string() == request['id'],
                    m.audit.c.payload['discovery_operation_id'].as_string() == operation['id'],
                )).mappings()]
                sources = [dict(row) for row in connection.execute(select(m.company_sources).where(
                    m.company_sources.c.id == source_ids[0],
                    m.company_sources.c.company_id == request['company_id'],
                )).mappings()]
        finally:
            reopened.engine.dispose()
        self.assertEqual(len(receipts), 1,
            'exactly one durable COMPANY_SOURCE_DISCOVERED receipt must survive reopen')
        self.assertEqual(receipts[0]['payload']['discovery_authorization'], 'VERIFIED_DOMAIN')
        self.assertEqual(receipts[0]['payload']['discovery_request_id'], request['id'])
        self.assertEqual(receipts[0]['payload']['discovery_operation_id'], operation['id'])
        self.assertEqual(receipts[0]['payload']['operation_attempt'], 1)
        self.assertEqual(receipts[0]['payload']['company_source_id'], source_ids[0])
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]['feed_url'], feed_url)
