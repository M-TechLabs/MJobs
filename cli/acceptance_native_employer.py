"""Exact public Stripe domain proof inside the guarded MJ-REQ-292 fixture.

The host calls this module in the labelled API container while it owns the
scheduler and source policy lease. The persisted source operation and its
native company-discovery operation use the normal product workers.
"""
import argparse
import hashlib
from datetime import datetime, timedelta, timezone
import json
import os
import re

from sqlalchemy import select, update

from cli.runtime_database import RuntimeDatabaseError, runtime_environment
from packages.domain.operation_mode import operation_mode_from_env
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.aggregator_bootstrap import canonical_digest
from services.company_discovery.domain_acquisition import VERIFIED
from services.company_discovery.requests import FIXTURE_NATIVE_ACQUISITION, _origin
from services.discovery.search_history import normalize_posting_activity
from services.discovery.sources.collect import configure_source
from workers.dispatch import enqueue_operation


TENANT = 'stripe'
JOB_ID = 6042172
EMPLOYER = 'Stripe'
TITLE = 'Backend Engineer, Core Technology'
DOMAIN = 'stripe.com'
BOARD_ENDPOINT = 'https://boards-api.greenhouse.io/v1/boards/stripe/jobs'
EMPLOYER_URL = 'https://stripe.com/jobs/search?gh_jid=6042172'
SOURCE_ID = identity('greenhouse', TENANT)
COMPANY_ID = identity('greenhouse', TENANT)
POLICY = dict(provider='greenhouse', tenant=TENANT, poll_interval=604800,
              concurrency=1, request_timeout=10, rate_limit=20, jitter_seconds=0)
SAFE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z')
SHA256 = re.compile(r'[a-f0-9]{64}\Z')
ACTIVE = {'QUEUED', 'RUNNING', 'RETRY_WAIT'}
TERMINAL = {'COMPLETED', 'FAILED', 'BLOCKED', 'CANCELLED', 'DEAD_LETTERED', 'DISCARDED'}


def _require(check, reason):
    if not check:
        raise ValueError(reason)


def _row(connection, table, identifier, *, required=True):
    value = connection.execute(select(table).where(table.c.id == identifier)).mappings().one_or_none()
    _require(value is not None or not required, 'NATIVE_EMPLOYER_ROW_MISSING')
    return dict(value) if value is not None else None


def _exact_event(connection, action, entity_id, field, value):
    events = connection.execute(select(m.audit).where(
        m.audit.c.action == action, m.audit.c.entity_id == entity_id,
        m.audit.c.payload[field].as_string() == value,
    ).limit(2)).mappings().all()
    _require(len(events) == 1, 'NATIVE_EMPLOYER_AUDIT_NOT_UNIQUE')
    return dict(events[0])


def _params(profile_version, run_id):
    return dict(source_id=SOURCE_ID, profile_version=profile_version,
                request_id=run_id + '-stripe-native-domain', native_posting_id=JOB_ID)


def _operation_id(profile_id, profile_version, run_id):
    return identity('DISCOVER', profile_id, _params(profile_version, run_id))


def _active_are_owned(connection, allowed):
    active = connection.execute(select(m.operations.c.id).where(
        m.operations.c.kind.in_(['DISCOVER', 'COMPANY_DISCOVER']),
        m.operations.c.state.in_(ACTIVE),
    )).scalars()
    _require(set(active) <= allowed, 'NATIVE_EMPLOYER_COMPETING_DISCOVERY')


def _owned_source(connection, *, enabled):
    source = _row(connection, m.job_sources, SOURCE_ID)
    _require(source['enabled'] is enabled and all(source[key] == value for key, value in POLICY.items()),
             'NATIVE_EMPLOYER_SOURCE_POLICY_CHANGED')


def start(store, profile_id, profile_version, run_id):
    expected_id = _operation_id(profile_id, profile_version, run_id)
    with store.engine.begin() as connection:
        _require(_row(connection, m.profiles, profile_id)['version'] == profile_version,
                 'NATIVE_EMPLOYER_PROFILE_CHANGED')
        _active_are_owned(connection, set())
        for table, key in ((m.job_sources, SOURCE_ID), (m.companies, COMPANY_ID),
                           (m.operations, expected_id)):
            _require(_row(connection, table, key, required=False) is None,
                     'NATIVE_EMPLOYER_SOURCE_OR_OPERATION_ALREADY_EXISTS')
        _require(configure_source(store, connection=connection, **POLICY) == SOURCE_ID,
                 'NATIVE_EMPLOYER_SOURCE_IDENTITY_CHANGED')
        actual_id = enqueue_operation(store, 'DISCOVER', profile_id,
                                      _params(profile_version, run_id), connection=connection)
        _require(actual_id == expected_id, 'NATIVE_EMPLOYER_OPERATION_IDENTITY_CHANGED')
    return {'state': 'QUEUED', 'source_id': SOURCE_ID, 'operation_id': expected_id,
            'request_id': _params(profile_version, run_id)['request_id']}


def _native_request(connection, profile_id, profile_version):
    requests = connection.execute(select(m.company_discovery_requests).where(
        m.company_discovery_requests.c.company_id == COMPANY_ID,
    ).limit(2)).mappings().all()
    _require(len(requests) <= 1, 'NATIVE_EMPLOYER_REQUEST_NOT_UNIQUE')
    if not requests:
        return None
    request = dict(requests[0])
    _require(request['profile_id'] == profile_id and request['profile_version'] == profile_version
             and request['selected_website'] == EMPLOYER_URL and request['operation_id'],
             'NATIVE_EMPLOYER_REQUEST_SCOPE_CHANGED')
    return request


def _collection_parent(connection, profile_id, profile_version, run_id):
    _require(_row(connection, m.profiles, profile_id)['version'] == profile_version,
             'NATIVE_EMPLOYER_PROFILE_CHANGED')
    parent = _row(connection, m.operations, _operation_id(profile_id, profile_version, run_id))
    _require(parent['kind'] == 'DISCOVER' and parent['params'] == _params(profile_version, run_id)
             and parent['entity_id'] == profile_id and parent['attempt_count'] <= 1,
             'NATIVE_EMPLOYER_COLLECTION_SCOPE_CHANGED')
    return parent


def _bound_child(connection, parent, request):
    child = _row(connection, m.operations, request['operation_id'])
    params = child['params']
    link = params.get('native_job_link') or {}
    source_event = _exact_event(connection, 'SOURCE_COLLECTION_COMPLETE', SOURCE_ID,
                                'parent_operation_id', parent['id'])['payload']
    _require(child['kind'] == 'COMPANY_DISCOVER' and child['entity_id'] == COMPANY_ID
             and child['attempt_count'] <= 1 and child['retry_count'] == 0 and not child['cancel_requested']
             and params.get('discovery_request_id') == request['id']
             and params.get('discovery_request_revision') == request['revision']
             and params.get('profile_id') == request['profile_id']
             and params.get('profile_version') == request['profile_version']
             and params.get('fixture_native_acquisition') == FIXTURE_NATIVE_ACQUISITION
             and params.get('fetch_mode') == 'PUBLIC_HTTPS'
             and request['trigger_job_id'] == identity(COMPANY_ID, 'greenhouse', TENANT, str(JOB_ID))
             and link.get('candidate_id') == request['candidate_id']
             and link.get('source_id') == request['company_source_id']
             and link.get('collector_source_id') == SOURCE_ID
             and link.get('provider') == 'greenhouse' and link.get('tenant') == TENANT
             and link.get('endpoint') == BOARD_ENDPOINT and link.get('website') == EMPLOYER_URL
             and link.get('native_job_id') == str(JOB_ID)
             and re.fullmatch(r'[a-f0-9]{32}', str(link.get('quality_observation_id')))
             and source_event.get('observation_id') == link.get('quality_observation_id')
             and source_event.get('native_posting_id') == JOB_ID
             and source_event.get('parent_operation_attempt') == parent['attempt_count'] == 1,
             'NATIVE_EMPLOYER_CHILD_SCOPE_CHANGED')
    return child


def child_binding(store, profile_id, profile_version, run_id):
    """Attest the immutable operation identity for the composed source guard."""
    with store.read_snapshot() as connection:
        _owned_source(connection, enabled=True)
        parent = _collection_parent(connection, profile_id, profile_version, run_id)
        request = _native_request(connection, profile_id, profile_version)
        child = _bound_child(connection, parent, request) if request else None
        _active_are_owned(connection, {parent['id'], child['id']} if child else {parent['id']})
        if child is None:
            return {'state': 'ABSENT'}
        from services.operations.progress import operation_public_record
        public_params = operation_public_record(dict(child))['params']
        return {'state': 'BOUND', 'operation_id': child['id'], 'public_params': public_params}


def _read_proof(connection, parent, request, child):
    candidate = _row(connection, m.posting_value_candidates, request['candidate_id'])
    posting = _row(connection, m.postings, candidate['posting_id'])
    snapshot = _row(connection, m.posting_snapshots, candidate['posting_snapshot_id'])
    source = _row(connection, m.company_sources, request['company_source_id'])
    company = _row(connection, m.companies, COMPANY_ID)
    source_event = _exact_event(connection, 'SOURCE_COLLECTION_COMPLETE', SOURCE_ID,
                                'parent_operation_id', parent['id'])
    audit = _exact_event(connection, 'COMPANY_DOMAIN_ACQUIRED', COMPANY_ID, 'request_id', request['id'])
    link = child['params'].get('native_job_link') or {}
    domain_ref = request['domain_evidence']
    _require(len(domain_ref) == 2 and domain_ref[0] == link, 'NATIVE_EMPLOYER_WRONG_DOMAIN_EVIDENCE')
    domain = _row(connection, m.company_domains, domain_ref[1]['domain_id'])
    raw = snapshot['raw']
    _require(
        parent['attempt_count'] == child['attempt_count'] == 1
        and parent['retry_count'] == child['retry_count'] == 0 and source_event['payload'].get('jobs_seen') == 1
        and source_event['payload'].get('rejected') == 0
        and source_event['payload'].get('native_posting_id') == JOB_ID
        and source_event['payload'].get('parent_operation_attempt') == parent['attempt_count']
        and source_event['payload'].get('observation_id') == candidate['quality_observation_id']
        and company['domain'] == DOMAIN and company['name'] == EMPLOYER
        and source['company_id'] == COMPANY_ID and source['collector_source_id'] == SOURCE_ID
        and source['provider'] == 'greenhouse' and source['tenant'] == TENANT and source['endpoint'] == BOARD_ENDPOINT
        and candidate['company_source_id'] == source['id']
        and posting['job_id'] == request['trigger_job_id'] == identity(COMPANY_ID, 'greenhouse', TENANT, str(JOB_ID))
        and posting['source_job_id'] == str(JOB_ID)
        and snapshot['posting_id'] == posting['id'] and snapshot['sha256'] == canonical_digest(raw)
        and raw['id'] == JOB_ID and raw['absolute_url'] == EMPLOYER_URL and raw['title'] == TITLE
        and domain['company_id'] == COMPANY_ID and domain['domain'] == DOMAIN and domain['verified'] is True
        and domain['verification_method'] == audit['payload'].get('method') == 'FIRST_PARTY_JOB_LINK'
        and _origin(connection, COMPANY_ID) == ('https://' + DOMAIN + '/', domain_ref[1:])
        and audit['payload'].get('snapshot_sha256') == snapshot['sha256']
        and link == {
            'website': EMPLOYER_URL, 'source_id': source['id'], 'collector_source_id': SOURCE_ID,
            'provider': 'greenhouse', 'tenant': TENANT, 'endpoint': BOARD_ENDPOINT,
            'candidate_id': candidate['id'], 'snapshot_id': snapshot['id'], 'snapshot_sha256': snapshot['sha256'],
            'quality_observation_id': candidate['quality_observation_id'],
            'native_job_id': str(JOB_ID), 'title': TITLE,
            'profile_id': request['profile_id'], 'profile_version': request['profile_version'],
        }
        and all(SHA256.fullmatch(str(audit['payload'].get(key, '')))
                for key in ('response_sha256', 'apply_response_sha256')),
        'NATIVE_EMPLOYER_RECEIPT_MISMATCH',
    )
    return dict(collection_operation_id=parent['id'], collection_request_id=parent['params']['request_id'],
                collection_attempt=1, collection_audit_id=source_event['id'],
                collection_audit_sha256=canonical_digest(source_event), collection_audit=source_event,
                posting_id=posting['id'], job_id=posting['job_id'], company_id=COMPANY_ID,
                discovery_operation_id=child['id'], discovery_request_id=request['id'],
                discovery_request_revision=request['revision'], discovery_attempt=1,
                discovery_state=child['state'], authority=VERIFIED, native_job_link=link,
                domain=DOMAIN, domain_id=domain['id'], domain_sha256=domain_ref[1]['sha256'],
                acquisition_method='FIRST_PARTY_JOB_LINK', audit_id=audit['id'],
                audit_sha256=canonical_digest(audit), acquisition_audit=audit, acquired_at=audit['timestamp'],
                employer_response_sha256=audit['payload']['response_sha256'],
                apply_response_sha256=audit['payload']['apply_response_sha256'])


def observe(store, profile_id, profile_version, run_id):
    with store.read_snapshot() as connection:
        _owned_source(connection, enabled=True)
        parent = _collection_parent(connection, profile_id, profile_version, run_id)
        request = _native_request(connection, profile_id, profile_version)
        child = _bound_child(connection, parent, request) if request else None
        _active_are_owned(connection, {parent['id'], child['id']} if child else {parent['id']})
        if parent['state'] in ACTIVE or child and child['state'] in ACTIVE:
            return {'state': 'PENDING', 'discovery_operation_id': child['id'] if child else None}
        _require(parent['state'] == 'COMPLETED' and child and child['state'] == 'COMPLETED'
                 and request['authorization'] == VERIFIED and not child['cancel_requested'],
                 'NATIVE_EMPLOYER_PUBLIC_CORROBORATION_UNAVAILABLE')
        return {'state': 'VERIFIED', 'proof': _read_proof(connection, parent, request, child)}


def disable(store, profile_id, profile_version, run_id):
    with store.engine.begin() as connection:
        parent = _row(connection, m.operations, _operation_id(profile_id, profile_version, run_id))
        _require(parent['state'] in TERMINAL and parent['params'] == _params(profile_version, run_id),
                 'NATIVE_EMPLOYER_COLLECTION_NOT_TERMINAL')
        _active_are_owned(connection, set())
        _owned_source(connection, enabled=True)
        company_sources = connection.execute(select(m.company_sources).where(
            m.company_sources.c.company_id == COMPANY_ID,
        )).mappings().all()
        _require(len(company_sources) <= 2 and all(
            row['collector_source_id'] == SOURCE_ID and row['provider'] == 'greenhouse'
            and row['tenant'] == TENANT and row['endpoint'] == BOARD_ENDPOINT for row in company_sources),
            'NATIVE_EMPLOYER_CLEANUP_SCOPE_CHANGED')
        request = _native_request(connection, profile_id, profile_version)
        if request:
            for row in company_sources:
                if row['id'] != request['company_source_id']:
                    discovered = _exact_event(connection, 'COMPANY_SOURCE_DISCOVERED', COMPANY_ID,
                                              'company_source_id', row['id'])
                    _require(discovered['payload'].get('independent_verification') is True,
                             'NATIVE_EMPLOYER_CLEANUP_SCOPE_CHANGED')
        else:
            _require(len(company_sources) <= 1, 'NATIVE_EMPLOYER_CLEANUP_SCOPE_CHANGED')
        source_ids = sorted(row['id'] for row in company_sources)
        connection.execute(update(m.job_sources).where(m.job_sources.c.id == SOURCE_ID).values(enabled=False))
        if source_ids:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id.in_(source_ids)).values(enabled=False))
        return {'state': 'DISABLED', 'source_id': SOURCE_ID, 'company_source_ids': source_ids}


ARTIFACT = "stripe-native-domain.json"


def build_receipt(capture, baseline, public, public_sha, runtime, run_id):
    return dict(schema_version=1, acceptance_run_id=run_id, step=25,
                source=baseline['source'], profile_id=baseline['profile_id'],
                profile_version=public['profile_version'], public_sha256=public_sha,
                execution_scope='LIVE_PUBLIC_READ_ONLY', external_submission_enabled=False,
                runtime_identity={key: runtime[key] for key in ('source_manifest_sha256', 'images')},
                **capture)


def domain_view(rows, source_id):
    matching = [row for row in rows if row.get('id') == source_id]
    _require(len(matching) == 1, 'NATIVE_EMPLOYER_VIEW_MISSING')
    row = matching[0]
    return {key: row[key] for key in (
        'id', 'profile_id', 'profile_company_associated', 'company_id', 'company_name',
        'official_domain', 'provider', 'tenant', 'enabled',
    )} | {'domain_method': row['provenance']['domain_method']}


def _instant(value):
    date = datetime.fromisoformat(value)
    _require(date.tzinfo is not None, 'NATIVE_EMPLOYER_RECEIPT_TIME_INVALID')
    return date


def validate_receipt(receipt, baseline, public, public_sha, runtime, run_id):
    """Reconstruct the positive observation from the separately pinned proof."""
    projection = {key: runtime[key] for key in ('source_manifest_sha256', 'images')}
    containment = public['containment']
    _require(type(receipt['schema_version']) is int and receipt['schema_version'] == 1
             and type(receipt['step']) is int and receipt['step'] == 25
             and receipt['acceptance_run_id'] == public['acceptance_run_id'] == run_id
             and receipt['source'] == public['source'] == baseline['source']
             and receipt['profile_id'] == public['profile_id'] == baseline['profile_id']
             and receipt['profile_version'] == public['profile_version']
             and receipt['public_sha256'] == public_sha
             and receipt['runtime_identity'] == projection
             and receipt['api_container_id'] == runtime['containers']['api']
             and receipt['scheduler_container_id'] == runtime['containers']['scheduler']
             and receipt['owner'] == containment['owner']
             and receipt['token_sha256'] == containment['token_sha256']
             and receipt['execution_scope'] == public['execution_scope'] == 'LIVE_PUBLIC_READ_ONLY'
             and receipt['external_submission_enabled'] is public['external_submission_enabled']
                 is baseline['external_submission_enabled'] is False,
             'NATIVE_EMPLOYER_RUN_SCOPE_CHANGED')
    proof = receipt['proof']
    link = proof['native_job_link']
    profile_id, profile_version = receipt['profile_id'], receipt['profile_version']
    collection = proof['collection_audit']
    acquisition = proof['acquisition_audit']
    try:
        posting_activity = normalize_posting_activity(collection.get('payload', {}).get('posting_activity'), 1)
        posting_activity_valid = True
    except (AttributeError, ValueError):
        posting_activity = None
        posting_activity_valid = False
    source_payload = dict(jobs_seen=1, duplicates=0, rejected=0, provider='greenhouse',
                          posting_activity=posting_activity,
                          observation_id=link['quality_observation_id'], native_posting_id=JOB_ID,
                          parent_operation_id=proof['collection_operation_id'], parent_operation_attempt=1)
    acquisition_payload = dict(
        method='FIRST_PARTY_JOB_LINK', request_id=proof['discovery_request_id'], snapshot_sha256=link['snapshot_sha256'],
        response_sha256=proof['employer_response_sha256'], apply_response_sha256=proof['apply_response_sha256'],
    )
    domain_record = dict(
        id=proof['domain_id'], company_id=COMPANY_ID, domain=DOMAIN, verification_method='FIRST_PARTY_JOB_LINK',
        evidence=[
            'Native ATS job URL reciprocally corroborated by employer job page.',
            json.dumps(dict(request_id=proof['discovery_request_id'], **link), sort_keys=True),
            'Employer response SHA256: ' + proof['employer_response_sha256'],
            'Employer apply response SHA256: ' + proof['apply_response_sha256'],
        ],
    )
    domain_sha = hashlib.sha256(json.dumps(domain_record, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    identifiers = ('posting_id', 'job_id', 'discovery_operation_id', 'discovery_request_id',
                   'domain_id', 'audit_id', 'collection_audit_id')
    link_identifiers = ('source_id', 'candidate_id', 'snapshot_id', 'quality_observation_id')
    hashes = ('domain_sha256', 'audit_sha256', 'collection_audit_sha256',
              'employer_response_sha256', 'apply_response_sha256')
    _require(
        proof['collection_operation_id'] == _operation_id(profile_id, profile_version, run_id)
        and proof['collection_request_id'] == _params(profile_version, run_id)['request_id']
        and type(proof['collection_attempt']) is int and proof['collection_attempt'] == 1
        and type(proof['discovery_attempt']) is int and proof['discovery_attempt'] == 1
        and type(proof['discovery_request_revision']) is int and proof['discovery_request_revision'] >= 2
        and proof['discovery_state'] == 'COMPLETED'
        and proof['authority'] == VERIFIED and proof['acquisition_method'] == 'FIRST_PARTY_JOB_LINK'
        and proof['domain'] == DOMAIN and proof['company_id'] == COMPANY_ID
        and proof['posting_id'] == identity(SOURCE_ID, str(JOB_ID))
        and proof['domain_id'] == identity(COMPANY_ID, DOMAIN)
        and proof['domain_sha256'] == domain_sha
        and proof['job_id'] == identity(COMPANY_ID, 'greenhouse', TENANT, str(JOB_ID))
        and proof['job_id'] not in {baseline['selected_application_job_id'], *public['observed_real_job_ids']}
        and all(SAFE_ID.fullmatch(str(proof[key])) for key in identifiers)
        and all(SAFE_ID.fullmatch(str(link[key])) for key in link_identifiers)
        and all(SHA256.fullmatch(str(proof[key])) for key in hashes)
        and collection.get('id') == proof['collection_audit_id']
        and collection.get('entity_id') == SOURCE_ID and collection.get('action') == 'SOURCE_COLLECTION_COMPLETE'
        and posting_activity_valid
        and collection.get('payload') == source_payload and canonical_digest(collection) == proof['collection_audit_sha256']
        and acquisition.get('id') == proof['audit_id']
        and acquisition.get('entity_id') == COMPANY_ID and acquisition.get('action') == 'COMPANY_DOMAIN_ACQUIRED'
        and acquisition.get('payload') == acquisition_payload and canonical_digest(acquisition) == proof['audit_sha256']
        and acquisition.get('timestamp') == proof['acquired_at']
        and SHA256.fullmatch(link['snapshot_sha256'])
        and isinstance(receipt['cleanup']['company_source_ids'], list)
        and 1 <= len(receipt['cleanup']['company_source_ids']) <= 2
        and len(set(receipt['cleanup']['company_source_ids'])) == len(receipt['cleanup']['company_source_ids'])
        and all(SAFE_ID.fullmatch(value) for value in receipt['cleanup']['company_source_ids'])
        and link['source_id'] in receipt['cleanup']['company_source_ids']
        and link['collector_source_id'] == receipt['cleanup']['source_id'] == SOURCE_ID
        and receipt['cleanup']['state'] == 'DISABLED'
        and receipt['domain_view'] == {
            'id': link['source_id'], 'profile_id': profile_id, 'profile_company_associated': True,
            'company_id': COMPANY_ID, 'company_name': EMPLOYER, 'official_domain': DOMAIN,
            'provider': 'greenhouse', 'tenant': TENANT, 'enabled': False,
            'domain_method': 'FIRST_PARTY_JOB_LINK',
        }
        and (link['profile_id'], link['profile_version']) == (profile_id, profile_version)
        and (link['provider'], link['tenant'], link['endpoint'], link['native_job_id'], link['title'], link['website'])
             == ('greenhouse', TENANT, BOARD_ENDPOINT, str(JOB_ID), TITLE, EMPLOYER_URL)
        and _instant(public['timestamp']) <= _instant(receipt['started_at']) <= _instant(collection['timestamp'])
             <= _instant(proof['acquired_at'])
             <= _instant(receipt['finished_at']) <= datetime.now(timezone.utc) + timedelta(seconds=5),
        'NATIVE_EMPLOYER_PROOF_INVALID',
    )
    lineage = dict(profile_id=profile_id, operation_id=proof['discovery_operation_id'],
                   request_id=proof['discovery_request_id'], job_ids=[proof['job_id']])
    return {
        'step': 25, 'status': 'PASS', 'evidence_kind': 'PUBLIC_READ_ONLY',
        'source_commit': receipt['source']['commit'], 'run_id': run_id,
        'observable_result': 'Stripe official domain verified from its exact Greenhouse posting and reciprocal employer apply page',
        'checks': [{'name': 'official_employer_domain_verified', 'passed': True}],
        'continuity': {key: lineage[key] for key in ('profile_id', 'operation_id', 'request_id')} |
                      {'job_id': proof['job_id']},
    }, lineage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = {'start': start, 'observe': observe, 'disable': disable, 'child-binding': child_binding}
    parser.add_argument('action', choices=commands)
    parser.add_argument('profile_id')
    parser.add_argument('profile_version')
    parser.add_argument('run_id')
    args = parser.parse_args()
    _require(operation_mode_from_env() == 'FIXTURE' and os.environ.get('MJOBS_EXTERNAL_SUBMISSIONS_ENABLED') == '0'
             and all(SAFE_ID.fullmatch(value) for value in (args.profile_id, args.profile_version, args.run_id)),
             'NATIVE_EMPLOYER_REQUIRES_OWNED_FIXTURE')
    try:
        database_url = runtime_environment(dict(os.environ)).get('MJOBS_DATABASE_URL')
    except RuntimeDatabaseError:
        database_url = None
    if not database_url:
        print(json.dumps({'state': 'UNAVAILABLE', 'reason': 'NATIVE_EMPLOYER_RUNTIME_DATABASE_UNAVAILABLE'},
                         sort_keys=True))
        return
    store = Store(database_url)
    try:
        store.assert_workspace_mode('FIXTURE')
        result = commands[args.action](store, args.profile_id, args.profile_version, args.run_id)
        print(json.dumps(result, sort_keys=True))
    except ValueError as error:
        code = str(error)
        if not re.fullmatch(r'NATIVE_EMPLOYER_[A-Z_]+', code):
            raise
        print(json.dumps({'state': 'UNAVAILABLE', 'reason': code}, sort_keys=True))
    finally:
        store.engine.dispose()


if __name__ == '__main__':
    main()
