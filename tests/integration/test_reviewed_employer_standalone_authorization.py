"""Standalone egress authorization revalidates proof without transaction locks."""
import hashlib
import json
import unittest
from unittest.mock import patch

from sqlalchemy import select, update

from packages.persistence import models as m
from services.company_discovery.requests import approve_discovery_request, authorize_discovery_request
from tests.integration.test_reviewed_employer_identity_continuity import (
    ReviewedEmployerIdentityContinuityTests,
)


from tests.integration.verified_company_fixture import confirmed_company_name
class ReviewedEmployerStandaloneAuthorizationTests(unittest.TestCase):
    def test_standalone_confirmed_authorization_skips_transaction_lock_helpers(self):
        case = ReviewedEmployerIdentityContinuityTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        request = case.collect()
        queued = approve_discovery_request(
            case.store, request['id'], 'https://employer.example/', request['revision'],
            confirm_company_identity=True, confirmed_company_name=confirmed_company_name(case.store, request),
        )
        with case.store.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == queued['operation_id'])).mappings().one())
            authorized = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request['id'])).mappings().one()

        with patch('services.company_discovery.requests.lock_company_ingestion',
                   side_effect=AssertionError('standalone checks must not acquire ingestion locks')), \
             patch('services.company_discovery.requests.lock_domain_evidence',
                   side_effect=AssertionError('standalone checks must not acquire domain locks')), \
             patch('services.company_discovery.requests.lock_company_source_hosts',
                   side_effect=AssertionError('standalone checks must not acquire host locks')):
            result = authorize_discovery_request(case.store, operation)

        self.assertEqual(result, {
            'company_id': case.company_id,
            'authorization': 'USER_CONFIRMED_DOMAIN',
            'source_authorization': {
                'kind': 'USER_CONFIRMED_DOMAIN', 'request_id': request['id'],
                'revision': request['revision'] + 1, 'operation_id': operation['id'],
                'website': 'https://employer.example/',
                'proof_sha256': authorized['domain_evidence'][0]['sha256'],
            },
        })

    def test_legacy_queued_confirmation_without_name_evidence_remains_authorized(self):
        case = ReviewedEmployerIdentityContinuityTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        request = case.collect()
        queued = approve_discovery_request(
            case.store, request['id'], 'https://employer.example/', request['revision'],
            confirm_company_identity=True, confirmed_company_name=confirmed_company_name(case.store, request),
        )
        with case.store.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == queued['operation_id'])).mappings().one())
            stored = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request['id'])).mappings().one())
            audit = dict(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == request['id'],
                m.audit.c.action == 'COMPANY_DISCOVERY_REQUEST_AUTHORIZED')).mappings().one())
        legacy = {key: value for key, value in stored['domain_evidence'][0].items()
                  if key not in {'confirmed_company_name', 'sha256'}}
        legacy['sha256'] = hashlib.sha256(json.dumps(
            legacy, sort_keys=True, ensure_ascii=False, separators=(',', ':'),
        ).encode()).hexdigest()
        audit_payload = dict(audit['payload'])
        audit_payload['domain_evidence'] = [legacy]
        audit_payload.pop('confirmed_company_name', None)
        with case.store.engine.begin() as connection:
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request['id'],
            ).values(domain_evidence=[legacy]))
            connection.execute(update(m.audit).where(
                m.audit.c.id == audit['id']).values(payload=audit_payload))
        result = authorize_discovery_request(case.store, operation)
        self.assertEqual(result['company_id'], case.company_id)
        self.assertEqual(result['authorization'], 'USER_CONFIRMED_DOMAIN')
        self.assertEqual(result['source_authorization']['proof_sha256'], legacy['sha256'])


if __name__ == '__main__':
    unittest.main()
