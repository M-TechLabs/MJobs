"""Bind supported public ATS inventories to verified official employer evidence."""
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

from sqlalchemy import or_, select, update

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.ats_detection.board_links import greenhouse_board_tenants, lever_board_tenants
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.ats_provider_contracts import public_ats_provider_contract
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.domains import normalize_domain
from services.company_discovery.sources import register_ats_tenant, upsert_company_job_source
from services.company_discovery.source_host_locks import lock_company_source_hosts
from services.company_discovery.requests import (
    confirmed_source_domain, authorize_confirmed_source, source_binding_digest,
)
from services.discovery.sources.greenhouse import SourceError, tenant_identifier


def greenhouse_tenant(career_url, html):
    """Use exact public board URLs in fetched markup, never names or script text."""
    contract = public_ats_provider_contract('greenhouse')
    if contract is None:
        raise PublicFetchError('COMPANY_ATS_ENUMERATION_UNSUPPORTED')
    try:
        tenants = set(contract.tenant_candidates(career_url, html))
    except ValueError:
        raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED') from None
    if len(tenants) != 1:
        raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED')
    return tenants.pop()


def _greenhouse_endpoint(tenant):
    return 'https://boards-api.greenhouse.io/v1/boards/' + tenant_identifier(tenant) + '/jobs'


def _lever_endpoint(tenant):
    from services.discovery.sources.lever import endpoint
    return endpoint(tenant)


def _recruitee_endpoint(tenant):
    from services.discovery.sources.recruitee import endpoint
    return endpoint(tenant)


def _workable_endpoint(tenant):
    from services.discovery.sources.workable import endpoint
    return endpoint(tenant)


def _smartrecruiters_endpoint(tenant):
    from services.discovery.sources.smartrecruiters import endpoint
    return endpoint(tenant)


def _supported_ats_provider(provider):
    return isinstance(provider, str) and public_ats_provider_contract(provider) is not None


def _endpoint(tenant, provider='greenhouse'):
    contract = public_ats_provider_contract(provider)
    from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
    if contract is None:
        raise PublicFetchError('COMPANY_ATS_ENUMERATION_UNSUPPORTED')
    try:
        return contract.build_endpoint(tenant, DEFAULT_SOURCE_ADAPTER_REGISTRY)
    except ValueError:
        raise PublicFetchError('COMPANY_ATS_ENUMERATION_UNSUPPORTED') from None


def route_intent_collector_endpoint(provider, tenant):
    """Build the canonical endpoint shared by route approval and enrollment."""
    try:
        return _endpoint(tenant, provider)
    except PublicFetchError:
        raise ValueError('VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED') from None


def _audit_instant(value):
    if not isinstance(value, str):
        raise PublicFetchError('DISCOVERY_ATTEMPT_CHANGED')
    try:
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise PublicFetchError('DISCOVERY_ATTEMPT_CHANGED') from None
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise PublicFetchError('DISCOVERY_ATTEMPT_CHANGED')
    return instant.astimezone(timezone.utc)


def _attempt_start_receipt(connection, operation_id, attempt):
    rows = connection.execute(select(m.audit).where(
        m.audit.c.entity_id == operation_id,
        m.audit.c.action == 'OPERATION_ATTEMPT_STARTED',
        m.audit.c.payload['attempt_count'].as_integer() == attempt,
    ).limit(2)).mappings().all()
    if len(rows) != 1:
        raise PublicFetchError('DISCOVERY_ATTEMPT_CHANGED')
    payload = rows[0]['payload'] if isinstance(rows[0]['payload'], dict) else {}
    if type(payload.get('attempt_count')) is not int or payload['attempt_count'] != attempt:
        raise PublicFetchError('DISCOVERY_ATTEMPT_CHANGED')
    return _audit_instant(rows[0]['timestamp'])


def _locked_verified_domain_attempt(connection, authorization, check):
    """Bind enrollment to the worker's live, audited operation attempt."""
    operation_id = authorization.get('operation_id') if isinstance(authorization, dict) else None
    request_id = authorization.get('request_id') if isinstance(authorization, dict) else None
    company_id = authorization.get('company_id') if isinstance(authorization, dict) else None
    if (not isinstance(authorization, dict) or authorization.get('authorization') != 'VERIFIED_DOMAIN'
            or not isinstance(operation_id, str) or not operation_id
            or not isinstance(request_id, str) or not request_id
            or not isinstance(company_id, str) or not company_id):
        raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == operation_id).with_for_update()).mappings().one_or_none()
    if operation is None:
        raise PublicFetchError('DISCOVERY_ATTEMPT_CHANGED')
    params = operation['params'] if isinstance(operation['params'], dict) else {}
    lease = operation['lease_expires_at']
    if (operation['kind'] != 'COMPANY_DISCOVER' or operation['entity_id'] != company_id
            or operation['state'] != 'RUNNING' or operation['cancel_requested']
            or not isinstance(lease, str) or lease <= now()
            or params.get('discovery_request_id') != request_id):
        raise PublicFetchError('DISCOVERY_ATTEMPT_CHANGED')
    attempt = operation['attempt_count']
    if type(attempt) is not int or attempt < 1:
        raise PublicFetchError('DISCOVERY_ATTEMPT_CHANGED')
    # The supplied worker check carries the claimed attempt and refuses a stale
    # caller while this transaction holds the operation row lock.
    check()
    _attempt_start_receipt(connection, operation_id, attempt)
    return attempt


def _validate_persisted_attempt_receipt(connection, event, operation_id):
    payload = event['payload'] if isinstance(event['payload'], dict) else {}
    if 'operation_attempt' not in payload:
        return  # Historical source receipts remain readable without inferred proof.
    attempt = payload.get('operation_attempt')
    if type(attempt) is not int or attempt < 1:
        raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')
    attempt_started = _attempt_start_receipt(connection, operation_id, attempt)
    event_at = _audit_instant(event['timestamp'])
    if event_at < attempt_started:
        raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')
    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == operation_id).with_for_update()).mappings().one_or_none()
    if operation is None or operation['attempt_count'] < attempt:
        raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')
    if operation['attempt_count'] > attempt:
        next_started = _attempt_start_receipt(connection, operation_id, attempt + 1)
        if event_at >= next_started:
            raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')
    else:
        upper = operation['completed_at'] or now()
        if event_at > _audit_instant(upper):
            raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')


def _validated_web_search_origin(value, career_url):
    if type(value) is not dict or set(value) != {'kind', 'site'} or value.get('kind') != 'WEB_SEARCH':
        return None
    site = value.get('site')
    if type(site) is not str:
        return None
    try:
        parsed = urlsplit(site)
        career = urlsplit(str(career_url))
        if (parsed.scheme != 'https' or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment or parsed.port not in (None, 443)
                or not parsed.hostname or career.scheme != 'https' or not career.hostname):
            return None
        host = parsed.hostname.encode('idna').decode('ascii').casefold().rstrip('.')
        career_host = career.hostname.encode('idna').decode('ascii').casefold().rstrip('.')
        if (host != career_host or site != 'https://' + host or not normalize_domain(host)):
            return None
        return {'kind': 'WEB_SEARCH', 'site': 'https://' + host}
    except (UnicodeError, ValueError):
        return None


def _owner_clause(provider, tenant):
    clause = m.company_sources.c.tenant == tenant
    if provider == 'lever':
        # Legacy/manual bare-site records have ambiguous region semantics. Do
        # not silently migrate or bypass their ownership and disabled policy.
        clause = or_(clause, m.company_sources.c.tenant == tenant.split(':',1)[1],
                     m.company_sources.c.endpoint == _endpoint(tenant,provider))
    return (m.company_sources.c.provider == provider) & clause


def _validate_native_apply_handoff(proof, authorization, career_url, profile_id, profile_version):
    """Bind auto-enrollment to the exact native snapshot and reviewed apply page."""
    if not isinstance(proof, dict) or not isinstance(authorization, dict):
        raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    native = authorization.get('native_job_link')
    if authorization.get('authorization') != 'ATS_JOB_LINK_VERIFIED' or not isinstance(native, dict):
        raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    expected = {
        'request_id': authorization.get('request_id'),
        'company_id': authorization.get('company_id'),
        'profile_id': native.get('profile_id'),
        'profile_version': native.get('profile_version'),
        'source_id': native.get('source_id'),
        'collector_source_id': native.get('collector_source_id'),
        'candidate_id': native.get('candidate_id'),
        'snapshot_id': native.get('snapshot_id'),
        'snapshot_sha256': native.get('snapshot_sha256'),
        'quality_observation_id': native.get('quality_observation_id'),
        'provider': native.get('provider'),
        'tenant': native.get('tenant'),
        'native_job_id': native.get('native_job_id'),
        'title': native.get('title'),
    }
    reciprocal_method = proof.get('reciprocal_method')
    apply_proof_valid = (reciprocal_method == 'SAME_ORIGIN_APPLY_PAGE'
        and bool(proof.get('apply_url'))
        and bool(re.fullmatch(r'[0-9a-f]{64}', str(proof.get('apply_response_sha256') or ''))))
    direct_proof_valid = (reciprocal_method == 'DIRECT_NATIVE_JOB_LINK'
        and proof.get('apply_url') is None and proof.get('apply_response_sha256') is None)
    if (any(proof.get(key) != value for key, value in expected.items())
            or proof.get('provider') != 'greenhouse'
            or profile_id != native.get('profile_id')
            or profile_version != native.get('profile_version')
            or proof.get('employer_url') != career_url
            or not (apply_proof_valid or direct_proof_valid)
            or not re.fullmatch(r'[0-9a-f]{64}', str(proof.get('employer_response_sha256') or ''))
            ):
        raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    if apply_proof_valid:
        try:
            employer = urlsplit(proof['employer_url'])
            apply = urlsplit(proof['apply_url'])
            same_origin = (employer.scheme == apply.scheme == 'https'
                and employer.hostname == apply.hostname
                and employer.port in (None, 443) and apply.port in (None, 443)
                and not employer.username and not employer.password
                and not apply.username and not apply.password)
        except (TypeError, ValueError):
            same_origin = False
        if not same_origin:
            raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    return native['tenant']


def _validate_aggregator_bootstrap_enrollment(authorization, career_url, profile_id, profile_version):
    """Accept only the already-persisted, DB-revalidated bootstrap receipt."""
    if not isinstance(authorization, dict) or authorization.get('authorization') != (
            'AGGREGATOR_BOOTSTRAP_VERIFIED'):
        raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
    receipt = authorization.get('aggregator_bootstrap_receipt')
    from services.company_discovery.aggregator_bootstrap import bootstrap_schemas
    try:
        schemas = bootstrap_schemas(receipt.get('version') if isinstance(receipt, dict) else None)
    except ValueError:
        raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED') from None
    domain = authorization.get('aggregator_bootstrap_domain')
    domain_url = domain.get('website') if isinstance(domain, dict) else ''
    try:
        same_domain = (urlsplit(str(domain_url or '')).hostname
            == urlsplit(str(career_url or '')).hostname)
    except ValueError:
        same_domain = False
    if (not isinstance(receipt, dict) or not isinstance(domain, dict)
            or not isinstance(domain.get('evidence'), list) or not domain['evidence']
            or not same_domain
            or receipt.get('schema') != schemas[1]
            or receipt.get('employer_url') != career_url
            or receipt.get('profile_id') != profile_id
            or receipt.get('profile_version') != profile_version
            or not isinstance(receipt.get('native'), dict)
            or receipt['native'].get('provider') != 'greenhouse'
            or not receipt['native'].get('tenant')
            or not receipt.get('sha256')):
        raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
    return receipt['native']['tenant']


def bound_company_source(store, connection, source, *, lock=False):
    """Use ingestion -> domain -> source-host -> source-row -> collector ordering."""
    supported_provider = _supported_ats_provider(source.get('provider'))
    query = select(m.company_sources).where(or_(m.company_sources.c.collector_source_id == source['id'],
        _owner_clause(source['provider'],source['tenant'])
        if supported_provider else False)).order_by(m.company_sources.c.id)
    rows = list(connection.execute(query).mappings())
    def bindings(records):
        return [row for row in records if row['collector_source_id'] == source['id']
                and row['discovered_automatically'] and row['career_url']]
    bound = bindings(rows)
    if len(bound) > 1:
        raise SourceError('COMPANY_ATS_BINDING_REVIEW_REQUIRED')
    initial = dict(bound[0]) if bound else None
    resolved = None
    if lock and supported_provider:
        from packages.persistence.store import identity
        from services.dedupe.ingestion_identity import lock_company_ingestion
        lock_company_ingestion(connection, [initial['company_id'] if initial else identity(source['provider'], source['tenant'])])
        if initial:
            if initial['identity_authorization'] is not None:
                try:
                    confirmed_source_domain(connection, initial, lock=True)
                except ValueError as error:
                    raise SourceError(str(error)) from None
            else:
                company = connection.execute(select(m.companies).where(m.companies.c.id == initial['company_id'])).mappings().one()
                resolved = resolve_public_company(store, {'company_name': company['name'],
                    'company_website': initial['career_url']}, connection=connection, lock_verified=True)
        lock_company_source_hosts(connection, (_endpoint(source['tenant'],source['provider']), initial['career_url'] if initial else None))
        if initial and initial['identity_authorization'] is not None:
            try:
                resolved = authorize_confirmed_source(connection, initial, lock=True)
            except ValueError as error:
                raise SourceError(str(error)) from None
        rows = list(connection.execute(query.with_for_update()).mappings())
        bound = bindings(rows)
        keys = ('id', 'company_id', 'provider', 'tenant', 'endpoint', 'career_url', 'collector_source_id', 'identity_authorization')
        if len(bound) != (1 if initial else 0) or (initial and any(bound[0][key] != initial[key] for key in keys)):
            raise SourceError('COMPANY_ATS_BINDING_REVIEW_REQUIRED')
    if not bound:
        return None  # Legacy explicitly configured sources retain their original identities.
    if len(bound) != 1 or any(row['company_id'] != bound[0]['company_id'] for row in rows):
        raise SourceError('COMPANY_ATS_BINDING_REVIEW_REQUIRED')
    row = bound[0]
    if not row['enabled']:
        raise SourceError('COMPANY_SOURCE_DISABLED')
    if (not supported_provider or row['provider'] != source['provider']
            or row['tenant'] != source['tenant'] or row['endpoint'] != _endpoint(source['tenant'],source['provider'])
            or row['collection_strategy'] != 'API'):
        raise SourceError('COMPANY_ATS_BINDING_REVIEW_REQUIRED')
    if source['provider']=='lever' and any(record['tenant']!=source['tenant'] for record in rows):
        raise SourceError('COMPANY_ATS_BINDING_REVIEW_REQUIRED')
    if resolved is None:
        if row['identity_authorization'] is not None:
            try:
                resolved = authorize_confirmed_source(connection, row)
            except ValueError as error:
                raise SourceError(str(error)) from None
        else:
            company = connection.execute(select(m.companies).where(m.companies.c.id == row['company_id'])).mappings().one()
            resolved = resolve_public_company(store, {'company_name': company['name'],
                'company_website': row['career_url']}, connection=connection)
    if (resolved['company_id'] != row['company_id'] or not
            {'VERIFIED_DOMAIN_MATCH', 'USER_CONFIRMED_DOMAIN'}.intersection(resolved['evidence'])):
        raise SourceError('COMPANY_DOMAIN_REVIEW_REQUIRED')
    return dict(row)


def collector_view(store, connection, source):
    """Expose real recurring policy without inventing a scheduled operation/time."""
    if not source['collector_source_id'] or not source['discovered_automatically'] or not source['career_url']:
        return None
    from services.discovery.scheduler import _has_saved_search_scheduler, _scheduler_criteria
    collector = connection.execute(select(m.job_sources).where(
        m.job_sources.c.id == source['collector_source_id'])).mappings().one()
    status = 'ACTIVE'
    try:
        bound_company_source(store, connection, collector)
    except (SourceError, PublicFetchError):
        status = 'REVIEW_REQUIRED'
    profiles = connection.execute(select(m.search_profiles).where(m.search_profiles.c.enabled.is_(True))).mappings()
    if status == 'ACTIVE' and not any(
            (not row['source_ids'] or collector['id'] in row['source_ids'])
            and (not _has_saved_search_scheduler(row) or _scheduler_criteria(row) is not None) for row in profiles):
        status = 'NO_SCHEDULED_SEARCH'
    if not source['enabled'] or not collector['enabled']:
        status = 'PAUSED'
    return {'id': collector['id'], 'status': status, 'poll_interval': collector['poll_interval'],
            'health_status': collector['health_status'],
            'identity_basis': 'USER_CONFIRMED_DOMAIN' if source['identity_authorization'] is not None else 'VERIFIED_DOMAIN'}


def _retained_native_inventory(store, collector_id, source_id, authorization, enrollment_guard):
    """Retain named observations while leaving fresh refresh to source policy.

    Retained counts never assert complete/current inventory. Refresh remains
    governed by collector cadence and the configured saved-search schedule.
    """
    if not authorization or authorization.get('authorization') != 'ATS_JOB_LINK_VERIFIED':
        return None
    from services.discovery.scheduler import source_due_at, _has_saved_search_scheduler, _scheduler_criteria
    proof = authorization['native_job_link']
    if proof['collector_source_id'] != collector_id:
        raise PublicFetchError('DISCOVERY_SOURCE_CHANGED')
    with store.engine.begin() as connection:
        if connection.dialect.name == 'sqlite':
            connection.exec_driver_sql('BEGIN IMMEDIATE')
        collector = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == collector_id)).mappings().one()
        bound = bound_company_source(store, connection, collector, lock=True)
        collector = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == collector_id)).mappings().one()
        if not collector['enabled'] or not bound or bound['id'] != source_id:
            raise PublicFetchError('COMPANY_SOURCE_DISABLED')
        if enrollment_guard(connection) != authorization:
            raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        at = datetime.now(timezone.utc)
        due = source_due_at(collector)
        if due <= at:
            return None
        profiles = connection.execute(select(m.search_profiles).where(
            m.search_profiles.c.enabled.is_(True))).mappings()
        scheduled = any((not profile['source_ids'] or collector_id in profile['source_ids'])
            and (not _has_saved_search_scheduler(profile) or _scheduler_criteria(profile) is not None)
            for profile in profiles)
        result = dict(inventory_status='DEFERRED', inventory_scope='NOT_ESTABLISHED',
            jobs_enumerated=None, jobs_imported=0, jobs_retained=None,
            inventory_observed_at=None, inventory_receipt=None,
            refresh_status='DEFERRED_SOURCE_POLICY', refresh_due_at=due.isoformat(),
            refresh_dispatch='EXISTING_SOURCE_SCHEDULER' if scheduled else 'SEARCH_PROFILE_REQUIRED')
        observation = connection.execute(select(m.source_quality_observations).where(
            m.source_quality_observations.c.id == proof['quality_observation_id'])).mappings().one_or_none()
        candidate = connection.execute(select(m.posting_value_candidates).where(
            m.posting_value_candidates.c.id == proof['candidate_id'])).mappings().one()
        posting = connection.execute(select(m.postings).where(
            m.postings.c.id == candidate['posting_id'])).mappings().one()
        operations = []
        if observation:
            operations = connection.execute(select(m.operations).where(
                m.operations.c.kind == 'DISCOVER', m.operations.c.state == 'COMPLETED',
                m.operations.c.entity_id == proof['profile_id'],
                m.operations.c.params['source_id'].as_string() == collector_id,
                m.operations.c.started_at <= observation['observed_at'],
                m.operations.c.completed_at >= observation['observed_at'])
                .order_by(m.operations.c.completed_at.desc()).limit(1)).mappings()
        receipt = next((operation for operation in operations
            if operation['params'].get('source_id') == collector_id
            and operation['entity_id'] == proof['profile_id']
            and operation['params'].get('profile_version') == proof['profile_version']
            and not any(key in operation['params'] for key in ('search_profile_id', 'query', 'filters'))
            and operation['started_at'] and operation['completed_at'] and observation
            and operation['started_at'] <= observation['observed_at'] <= operation['completed_at']), None)
        # A successful operation alone does not prove every returned posting was
        # accepted, nor does an accepted count establish provider completeness.
        fresh = False
        if observation:
            observed = datetime.fromisoformat(observation['observed_at'])
            fresh = 0 <= (at - observed).total_seconds() <= min(collector['poll_interval'], 900)
        if (receipt and observation and fresh and collector['health_status'] == 'HEALTHY'
                and collector['last_attempt'] == collector['last_success'] == posting['fetched_at']
                and observation['configured_source_id'] == collector_id
                and observation['source_endpoint'] == proof['endpoint']
                and observation['succeeded'] and observation['available']
                and observation['enumerated'] == observation['accepted'] == collector['jobs_seen']):
            result.update(inventory_status='RETAINED_OBSERVATIONS', inventory_scope='OBSERVED_NATIVE_POSTINGS',
                jobs_enumerated=observation['enumerated'], jobs_retained=observation['accepted'],
                inventory_observed_at=observation['observed_at'], inventory_receipt=dict(
                    operation_id=receipt['id'], quality_observation_id=observation['id'],
                    source_id=collector_id, endpoint=proof['endpoint']))
        store._audit(connection, bound['company_id'], 'COMPANY_ATS_INVENTORY_DEFERRED', dict(
            company_source_id=source_id, request_id=authorization['request_id'], **result))
        return result


def enroll_public_ats(store, candidate, resolved, career_url, html, *, profile_id,
                      profile_version=None, check, enrollment_guard=None, preserve_source_id=None,
                      identity_confirmation=None, provider='greenhouse', native_apply_proof=None,
                      native_apply_authorization=None, aggregator_bootstrap_authorization=None, collection_operation=None,
                      web_search_origin=None):
    """Enroll once, then use the normal bounded collector, normalization and dedupe."""
    from services.discovery.sources.collect import configure_source, collect_source

    native_apply_tenant = None
    aggregator_bootstrap_tenant = None
    contract = public_ats_provider_contract(provider)
    if contract is None:
        raise PublicFetchError('COMPANY_ATS_ENUMERATION_UNSUPPORTED')
    if aggregator_bootstrap_authorization is not None:
        if provider != 'greenhouse':
            raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED')
        aggregator_bootstrap_tenant = _validate_aggregator_bootstrap_enrollment(
            aggregator_bootstrap_authorization, career_url, profile_id, profile_version)
    if native_apply_proof is not None:
        if provider != 'greenhouse':
            raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED')
        native_apply_tenant = _validate_native_apply_handoff(
            native_apply_proof, native_apply_authorization, career_url, profile_id, profile_version)
    if provider=='greenhouse':
        if aggregator_bootstrap_tenant:
            tenant = aggregator_bootstrap_tenant
        elif native_apply_tenant:
            try:
                observed_tenants = greenhouse_board_tenants(career_url, html)
                conflicting_lever = lever_board_tenants(career_url, html)
            except ValueError:
                raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED') from None
            if conflicting_lever or (observed_tenants and observed_tenants != {native_apply_tenant}):
                raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED')
            tenant = native_apply_tenant
        else:
            tenant = greenhouse_tenant(career_url,html)
    elif provider=='lever':
        try:
            tenants=set(contract.tenant_candidates(career_url,html))
        except ValueError:
            raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED') from None
        if len(tenants)!=1:
            raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED')
        tenant=tenants.pop()
    else:
        # Additional registered providers use their explicit structural tenant
        # parser; ambiguous or malformed page evidence remains review-gated.
        try:
            tenants = set(contract.tenant_candidates(career_url, html))
        except ValueError:
            raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED') from None
        if len(tenants) != 1:
            raise PublicFetchError('COMPANY_ATS_TENANT_REVIEW_REQUIRED')
        tenant = tenants.pop()
    endpoint = _endpoint(tenant,provider)
    check()
    from services.company_discovery.source_failure import SourceBrokenEnrollmentGuard
    if isinstance(enrollment_guard, SourceBrokenEnrollmentGuard):
        # Rediscovery can validate and collect the existing source. New board
        # enrollment would exceed the authority granted by its failure trigger.
        with store.engine.begin() as connection:
            if connection.dialect.name == 'sqlite':
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            receipt = enrollment_guard.bind_ats(
                connection, company_id=resolved['company_id'], provider=provider,
                tenant=tenant, career_url=career_url, endpoint=endpoint)
        check()
        result = collect_source(
            store, receipt['source_broken_collector_id'], profile_id, profile_version,
            check=check, import_guard=enrollment_guard, collection_operation=collection_operation)
        return {'company': resolved, 'company_source_id': receipt['company_source_id'],
                'provider': provider, 'tenant': tenant, 'careers_url': career_url, 'endpoint': endpoint,
                'jobs_enumerated': result['jobs_seen'], 'jobs_imported': result['jobs_seen']}
    verified_domain_attempt = None
    with store.engine.begin() as connection:
        if connection.dialect.name == 'sqlite':
            connection.exec_driver_sql('BEGIN IMMEDIATE')
        from services.dedupe.ingestion_identity import lock_company_ingestion
        lock_company_ingestion(connection, [resolved['company_id']])
        typed_route_authorization = None
        if enrollment_guard and getattr(enrollment_guard, 'typed_route_intent', False):
            authorization = enrollment_guard(connection)
            if (not authorization
                    or authorization.get('authorization') != 'VERIFIED_ROUTE_TENANT'
                    or authorization.get('company_id') != resolved['company_id']):
                raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
            if (provider != authorization.get('provider')
                    or tenant != authorization.get('tenant')
                    or endpoint != authorization.get('collector_endpoint')):
                raise PublicFetchError('VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED')
            typed_route_authorization = authorization
        if identity_confirmation:
            # Acquire domain before source-host locks, then require the live
            # operation admission guard; caller-supplied flags grant no authority.
            reference = identity_confirmation.get('source_authorization')
            confirmed_source_domain(connection, {'identity_authorization': reference,
                'career_url': career_url}, lock=True)
            fresh = resolved
        else:
            if typed_route_authorization:
                # Its early guard already locked and revalidated the exact
                # current employer origin before any source or tenant writes.
                fresh = resolved
            else:
                fresh = resolve_public_company(store, candidate, connection=connection, lock_verified=True)
                if fresh['company_id'] != resolved['company_id'] or 'VERIFIED_DOMAIN_MATCH' not in fresh['evidence']:
                    raise PublicFetchError('COMPANY_DOMAIN_REVIEW_REQUIRED')
        lock_company_source_hosts(connection, (endpoint, career_url))
        if not typed_route_authorization:
            authorization = enrollment_guard(connection) if enrollment_guard else None
        if identity_confirmation and (not authorization or authorization != identity_confirmation):
            raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        if native_apply_proof is not None and authorization != native_apply_authorization:
            raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        if aggregator_bootstrap_authorization is not None and authorization != aggregator_bootstrap_authorization:
            raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        if authorization and authorization.get('authorization') == 'VERIFIED_DOMAIN':
            if authorization.get('company_id') != fresh['company_id']:
                raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
            verified_domain_attempt = _locked_verified_domain_attempt(connection, authorization, check)
        # Existing collector policy is immutable during automatic enrollment.
        collector_id = configure_source(store, tenant, provider=provider, connection=connection, preserve_existing=True)
        collector = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == collector_id).with_for_update()).mappings().one()
        if not collector['enabled']:
            raise PublicFetchError('COMPANY_SOURCE_DISABLED')
        if typed_route_authorization and (
                collector_id != identity(provider, tenant)
                or collector['provider'] != typed_route_authorization['provider']
                or collector['tenant'] != typed_route_authorization['tenant']
                or collector['strategy'] != 'API'):
            raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')
        # Never re-parent an already configured board's historical employer/jobs.
        owners = list(connection.execute(select(m.company_sources).where(
            _owner_clause(provider,tenant))
            .with_for_update()).mappings())
        if any(row['company_id'] != fresh['company_id'] for row in owners):
            raise PublicFetchError('COMPANY_ATS_BINDING_REVIEW_REQUIRED')
        if provider=='lever' and any(row['tenant']!=tenant for row in owners):
            raise PublicFetchError('COMPANY_SOURCE_DISABLED' if any(not row['enabled'] for row in owners)
                                   else 'COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED')
        tenant_record = register_ats_tenant(connection, fresh['company_id'], provider=provider,
            tenant_identifier=tenant, confidence=0.99,
            **({'organization_identifier': tenant.split(':')[0],
                'board_identifier': tenant.split(':')[1]} if provider == 'lever' else {}),
            evidence=[('User-confirmed employer career page: ' if identity_confirmation else
                'Verified official career page: ') + career_url,
                ('Persisted aggregator-native bootstrap proof: ' + authorization['aggregator_bootstrap_envelope']['sha256']
                 if aggregator_bootstrap_authorization else 'Public '+provider+' board: ' + tenant)])
        source = upsert_company_job_source(connection, company_id=fresh['company_id'],
            provider=provider, tenant_identifier=tenant, career_url=career_url,
            public_api_url=endpoint, collection_strategy='API', confidence=0.99,
            enabled=True, discovered_automatically=True, ats_tenant_id=tenant_record['id'],
            last_validation=now(), profile_id=profile_id)
        if preserve_source_id and source['id'] != preserve_source_id:
            raise PublicFetchError('COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED')
        if not source['enabled']:
            raise PublicFetchError('COMPANY_SOURCE_DISABLED')
        values = dict(collector_source_id=collector_id, identity_authorization=None)
        if identity_confirmation:
            values['identity_authorization'] = dict(reference,
                binding_sha256=source_binding_digest(dict(source, collector_source_id=collector_id)))
        connection.execute(update(m.company_sources).where(m.company_sources.c.id == source['id']).values(**values))
        bound = bound_company_source(store, connection, collector, lock=True)
        if typed_route_authorization and (
                not bound or bound['company_id'] != typed_route_authorization['company_id']
                or bound['provider'] != typed_route_authorization['provider']
                or bound['tenant'] != typed_route_authorization['tenant']
                or bound['collector_source_id'] != collector_id
                or bound['endpoint'] != endpoint or bound['career_url'] != career_url):
            raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')
        source_audit = {
            'company_source_id': source['id'], 'provider': provider, 'tenant': tenant,
            'careers_url': career_url, 'endpoint': endpoint,
            'discovery_method': 'USER_CONFIRMED_ATS_BOARD' if identity_confirmation else 'VERIFIED_OFFICIAL_ATS_BOARD',
            'independent_verification': not bool(identity_confirmation), 'collection_strategy': 'API'}
        if authorization and authorization.get('authorization') == 'VERIFIED_DOMAIN':
            request_id = authorization.get('request_id')
            operation_id = authorization.get('operation_id')
            if (not isinstance(request_id, str) or not request_id
                    or not isinstance(operation_id, str) or not operation_id):
                raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
            source_audit.update(
                discovery_request_id=request_id,
                discovery_operation_id=operation_id,
                discovery_authorization='VERIFIED_DOMAIN',
                operation_attempt=verified_domain_attempt)
        if typed_route_authorization:
            receipt = typed_route_authorization.get('enrollment_receipt') or {}
            source_audit.update(
                discovery_request_id=typed_route_authorization['route_intent_id'],
                discovery_operation_id=typed_route_authorization['operation_id'],
                discovery_authorization='VERIFIED_ROUTE_TENANT',
                verified_route_intent_id=typed_route_authorization['route_intent_id'],
                verified_route_intent_fingerprint=typed_route_authorization['fingerprint'],
                source_route_id=typed_route_authorization['source_route_id'],
                destination_route_id=typed_route_authorization['destination_route_id'],
                discovery_attempt=receipt.get('attempt', typed_route_authorization['attempt_count']),
            )
        if identity_confirmation:
            # A reviewed enrollment is still learned from the exact discovery
            # request/operation that triggered it. Keep that binding so the
            # source view can explain "Discovered from" without inferring any
            # missing history. The authorization guard already revalidated it.
            reference = identity_confirmation.get('source_authorization')
            if isinstance(reference, dict):
                request_id = reference.get('request_id')
                operation_id = reference.get('operation_id')
                if (isinstance(request_id, str) and request_id
                        and isinstance(operation_id, str) and operation_id):
                    source_audit.update(
                        discovery_request_id=request_id,
                        discovery_operation_id=operation_id,
                        discovery_authorization='USER_CONFIRMED_DOMAIN')
        if aggregator_bootstrap_authorization is None:
            verified_search_origin = _validated_web_search_origin(web_search_origin, career_url)
            if verified_search_origin is not None:
                source_audit['web_search_origin'] = verified_search_origin
        if aggregator_bootstrap_authorization is not None:
            envelope = aggregator_bootstrap_authorization['aggregator_bootstrap_envelope']
            source_audit.update(
                discovery_request_id=aggregator_bootstrap_authorization['request_id'],
                discovery_operation_id=aggregator_bootstrap_authorization['operation_id'],
                aggregator_pending_sha256=envelope['pending_sha256'],
                aggregator_receipt_sha256=envelope['receipt']['sha256'],
                aggregator_envelope_sha256=envelope['sha256'])
            if envelope['version'] == 2:
                source_audit['verification_policy_sha256'] = envelope['binding']['verification_policy_sha256']
        existing_enrollment = []
        if (isinstance(source_audit.get('discovery_request_id'), str)
                and source_audit.get('discovery_request_id')
                and isinstance(source_audit.get('discovery_operation_id'), str)
                and source_audit.get('discovery_operation_id')):
            # Enrollment owns the source across attempts. Reuse the exact
            # durable audit on recovery so containment readback stays stable.
            existing_enrollment = connection.execute(select(m.audit).where(
                m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
                m.audit.c.payload['discovery_request_id'].as_string() == source_audit['discovery_request_id'],
                m.audit.c.payload['discovery_operation_id'].as_string() == source_audit['discovery_operation_id']
            ).limit(2)).mappings().all()
            if existing_enrollment:
                existing_payload = (existing_enrollment[0]['payload']
                    if isinstance(existing_enrollment[0]['payload'], dict) else {})
                expected_stable = {key: value for key, value in source_audit.items()
                                   if key != 'operation_attempt'}
                existing_stable = {key: value for key, value in existing_payload.items()
                                   if key != 'operation_attempt'}
                if (len(existing_enrollment) > 1
                        or existing_enrollment[0]['entity_id'] != fresh['company_id']
                        or existing_stable != expected_stable):
                    raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')
                _validate_persisted_attempt_receipt(
                    connection, existing_enrollment[0], source_audit['discovery_operation_id'])
        if not existing_enrollment:
            if verified_domain_attempt is not None:
                check()
            store._audit(connection, fresh['company_id'], 'COMPANY_SOURCE_DISCOVERED', source_audit)
    check()
    # Recurrence uses this same persisted binding; no parallel importer or job schema.
    retained = _retained_native_inventory(store, collector_id, source['id'], authorization, enrollment_guard)
    if retained is not None:
        return {'company': fresh, 'company_source_id': source['id'], 'provider': provider,
            'tenant': tenant, 'careers_url': career_url, 'endpoint': endpoint, **retained}
    result = collect_source(store, collector_id, profile_id, profile_version, check=check,
                            import_guard=enrollment_guard, collection_operation=collection_operation)
    return {'company': fresh, 'company_source_id': source['id'], 'provider': provider,
            'tenant': tenant, 'careers_url': career_url, 'endpoint': endpoint,
            'jobs_enumerated': result['jobs_seen'], 'jobs_imported': result['jobs_seen']}


# Existing internal callers retain the default Greenhouse provider contract.
enroll_greenhouse = enroll_public_ats
