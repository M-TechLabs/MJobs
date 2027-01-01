"""Transactional useful-job discovery intent and explicit candidate-origin review."""
import hashlib
import json
import re
from datetime import datetime, timedelta
from uuid import uuid4
from urllib.parse import urlsplit

from sqlalchemy import String, case, cast, func, select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.company_discovery.domains import (
    SHARED_ATS_HOSTS, SHARED_ATS_SUFFIXES, VERIFIED_METHODS, is_aggregator_domain,
    is_shared_ats_domain, lock_domain_evidence, normalize_domain,
)
from services.company_discovery.public_client import PublicFetchError, _parse_url
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.repeated_aggregator import (
    is_aggregator_provider, repeated_aggregator_evidence,
)
from services.company_discovery.source_host_locks import lock_company_source_hosts
from services.company_discovery.sources import _url
from services.dedupe.ingestion_identity import lock_company_ingestion
from workers.dispatch import enqueue_operation


SOURCE_FIELDS = ('company_id', 'provider', 'tenant', 'endpoint', 'collector_source_id')
REVIEWABLE = {'NEEDS_ORIGIN_REVIEW', 'FAILED', 'BLOCKED', 'CANCELLED'}
FIXTURE_NATIVE_ACQUISITION = 'native-ats-job-link-v1'
AGGREGATOR_BOOTSTRAP_PENDING = 'AGGREGATOR_BOOTSTRAP_PENDING'
AGGREGATOR_BOOTSTRAP_VERIFIED = 'AGGREGATOR_BOOTSTRAP_VERIFIED'
AGGREGATOR_BOOTSTRAP_OPERATION_MARKER = 'AGGREGATOR_BOOTSTRAP_PENDING_V1'
FIXTURE_AGGREGATOR_BOOTSTRAP = 'fixture-aggregator-bootstrap-v1'
AGGREGATOR_BOOTSTRAP_HINT_SCHEMA = 'AGGREGATOR_BOOTSTRAP_HINT_V1'
AGGREGATOR_NATIVE_BOOTSTRAP_SCHEMA = 'AGGREGATOR_NATIVE_BOOTSTRAP_V1'
_INTERNAL_ATS_HINT_TOKEN = object()


def _validate_blocked_ats_hint(hint):
    if not isinstance(hint, dict):
        raise ValueError('DISCOVERY_TRIGGER_INVALID')
    if set(hint) != {'provider', 'tenant', 'host', 'candidate_url', 'verified'}:
        raise ValueError('DISCOVERY_TRIGGER_INVALID')
    if hint.get('verified') is not False:
        raise ValueError('DISCOVERY_TRIGGER_INVALID')
    fields = {key: hint.get(key) for key in ('provider', 'tenant', 'host', 'candidate_url')}
    if any(not isinstance(value, str) or not value for value in fields.values()):
        raise ValueError('DISCOVERY_TRIGGER_INVALID')
    # Keep this local so requests.py import order stays independent from
    # the redirect probe's public-client dependency.
    from services.dedupe.route_redirects import blocked_ats_hint_from_url
    derived = blocked_ats_hint_from_url(fields['candidate_url'])
    if derived is None or derived != {**fields, 'verified': False}:
        raise ValueError('DISCOVERY_TRIGGER_INVALID')
    return derived


def _audit(connection, request, action, **payload):
    connection.execute(m.audit.insert().values(id=uuid4().hex, entity_id=request['id'],
        action=action, payload={'revision': request['revision'], **payload}, timestamp=now()))


def _website(value):
    parsed = _parse_url(value)
    if parsed is None:
        raise ValueError('DISCOVERY_WEBSITE_INVALID')
    _, host, _ = parsed
    if is_aggregator_domain(host) or is_shared_ats_domain(host):
        raise ValueError('DISCOVERY_EMPLOYER_ORIGIN_REQUIRED')
    # Preserve the explicitly supplied path; the public client owns DNS and redirects.
    return value


def _personal(connection):
    return connection.execute(select(m.workspace_identity.c.operation_mode).where(
        m.workspace_identity.c.id == 'workspace')).scalar_one_or_none() == 'PERSONAL'


def _fixture(connection):
    return connection.execute(select(m.workspace_identity.c.operation_mode).where(
        m.workspace_identity.c.id == 'workspace')).scalar_one_or_none() == 'FIXTURE'


def _fixture_native_proof(connection, request):
    """Configured public intake can authorize only its exact native job candidate.

    The workspace stays FIXTURE; this is neither a manual domain review nor
    recurring employer monitoring. No marker or raw provider label is proof.
    """
    if not _fixture(connection) or not request['profile_id'] or not request['profile_version']:
        return None
    attributes = connection.execute(select(m.jobs.c.attributes).where(
        m.jobs.c.id == request['trigger_job_id'])).scalar_one()
    if attributes.get('fictional'):
        return None
    from services.company_discovery.domain_acquisition import native_job_link
    return native_job_link(connection, request)


def _origin(connection, company_id):
    rows = [dict(row) for row in connection.execute(select(m.company_domains).where(
        m.company_domains.c.company_id == company_id, m.company_domains.c.verified.is_(True)))
        .mappings() if row['verification_method'] in VERIFIED_METHODS and row['evidence']]
    if not rows:
        return None, []
    highest = max(row['confidence'] for row in rows)
    best = [row for row in rows if row['confidence'] == highest]
    if len({row['domain'] for row in best}) != 1:
        return None, []
    chosen = best[0]
    try:
        website = _website('https://' + chosen['domain'] + '/')
    except ValueError:
        return None, []
    owners = {row['company_id'] for row in connection.execute(select(m.company_domains).where(
        m.company_domains.c.domain == chosen['domain'], m.company_domains.c.verified.is_(True)))
        .mappings() if row['verification_method'] in VERIFIED_METHODS and row['evidence']}
    if owners != {company_id}:
        return None, []
    proof = {key: chosen[key] for key in ('id', 'company_id', 'domain', 'verification_method', 'evidence')}
    checksum = hashlib.sha256(json.dumps(proof, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return website, [dict(domain_id=chosen['id'], domain=chosen['domain'], sha256=checksum)]


def _lock_broad_search_profile_witness(connection, eligible_profiles, candidate_profile_ids):
    for profile_row_id in candidate_profile_ids:
        profile_query = select(m.search_profiles).where(
            m.search_profiles.c.id == profile_row_id)
        if connection.dialect.name == 'postgresql':
            # Profile writers take the parent career-profile lock before this
            # row. Never wait while holding source/monitor locks; a busy row is
            # not safe authority for suppressing discovery.
            profile_query = profile_query.with_for_update(read=True, skip_locked=True)
        profile_row = connection.execute(profile_query).mappings().one_or_none()
        if (profile_row is not None and profile_row['profile_id'] in eligible_profiles
                and profile_row['enabled'] and not profile_row['source_ids']):
            return True
    return False


def _has_healthy_direct_source(connection, company_id, website, *, exclude_source_id=None):
    """Check this company's verified-origin source against current monitor authority."""
    from services.company_discovery.monitoring import _profiles, _validate, supported_source

    employer = urlsplit(website)
    query = select(m.company_sources).where(
        m.company_sources.c.company_id == company_id,
        m.company_sources.c.enabled.is_(True),
        m.company_sources.c.last_success.is_not(None),
        m.company_sources.c.last_success != '',
    ).order_by(m.company_sources.c.id)
    candidates = []
    for row in connection.execute(query).mappings():
        source = dict(row)
        if (source['id'] == exclude_source_id or not supported_source(source)):
            continue
        try:
            source_origin = urlsplit(source['endpoint'])
        except (TypeError, ValueError):
            continue
        if (source_origin.scheme, source_origin.netloc) == (employer.scheme, employer.netloc):
            candidates.append(source)
    if not candidates:
        return False

    # Source writers and monitoring writers both lock source rows before monitor
    # rows. Skip busy PostgreSQL rows rather than suppressing intake from a stale
    # pre-lock observation; SQLite keeps the caller's transaction snapshot.
    if connection.dialect.name == 'postgresql':
        source_ids = [source['id'] for source in candidates]
        locked_query = select(m.company_sources).where(
            m.company_sources.c.id.in_(source_ids)).order_by(m.company_sources.c.id).with_for_update(
                skip_locked=True)
        candidates = [dict(row) for row in connection.execute(locked_query).mappings()]
    if not candidates:
        return False

    # _profiles is the shared authority predicate: profile IDs with at least
    # one enabled, source-unscoped search. Its result is only a candidate scan;
    # lock and revalidate a concrete row before relying on that authority.
    eligible_profiles = set(_profiles(connection))
    if not eligible_profiles:
        return False
    profile_rows = connection.execute(select(m.search_profiles).where(
        m.search_profiles.c.profile_id.in_(sorted(eligible_profiles))
    ).order_by(m.search_profiles.c.id)).mappings()
    candidate_profile_ids = [row['id'] for row in profile_rows
                             if row['enabled'] and not row['source_ids']]
    if not candidate_profile_ids:
        return False

    eligible_states = {'IDLE', 'SCHEDULED', 'HEALTHY'}
    for source in candidates:
        if (source['company_id'] != company_id or source['id'] == exclude_source_id
                or not source['enabled'] or not source['last_success']
                or not supported_source(source)):
            continue
        try:
            source_origin = urlsplit(source['endpoint'])
        except (TypeError, ValueError):
            continue
        if (source_origin.scheme, source_origin.netloc) != (employer.scheme, employer.netloc):
            continue
        monitor_query = select(m.company_source_monitoring).where(
            m.company_source_monitoring.c.source_id == source['id'])
        if connection.dialect.name == 'postgresql':
            monitor_query = monitor_query.with_for_update(skip_locked=True)
        monitor_row = connection.execute(monitor_query).mappings().one_or_none()
        if (monitor_row is None or not monitor_row['enabled']
                or monitor_row['status'] not in eligible_states):
            continue
        # Domain ownership and monitoring authority may have changed since the
        # initial candidate scan; re-read them while both rows remain locked.
        current_website, _ = _origin(connection, company_id)
        if current_website != website:
            continue
        try:
            _validate(connection, source, dict(monitor_row))
        except (ValueError, PublicFetchError):
            continue
        # Profile rows are the last authority in the source -> monitor ->
        # search-profile order. Do not lock them unless this source and monitor
        # already validate as current suppression authority.
        if _lock_broad_search_profile_witness(
                connection, eligible_profiles, candidate_profile_ids):
            return True
    return False


def _source_snapshot_digest(request):
    return hashlib.sha256(json.dumps(request['source_snapshot'], sort_keys=True,
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _confirmation_record(request, website, confirmed_company_name):
    record = dict(method='USER_CONFIRMED_DOMAIN', company_id=request['company_id'],
        request_id=request['id'], reviewed_revision=request['revision'], website=website,
        domain=normalize_domain(website), source_snapshot_sha256=_source_snapshot_digest(request))
    if confirmed_company_name is not None:
        record['confirmed_company_name'] = confirmed_company_name
    record['sha256'] = hashlib.sha256(json.dumps(record, sort_keys=True,
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return record


def _lock_source_rows(connection, request, *, lock=True):
    source_query = select(m.company_sources).where(m.company_sources.c.id == request['company_source_id'])
    if lock and connection.dialect.name == 'postgresql':
        source_query = source_query.with_for_update()
    source = connection.execute(source_query).mappings().one_or_none()
    if source is None:
        raise ValueError('DISCOVERY_SOURCE_CHANGED')
    if source['collector_source_id']:
        collector_query = select(m.job_sources).where(m.job_sources.c.id == source['collector_source_id'])
        if lock and connection.dialect.name == 'postgresql':
            collector_query = collector_query.with_for_update()
        connection.execute(collector_query).mappings().one_or_none()
    return source


def _lock_source_owners_for_domain(connection, host, expected_company_id, *, request_source_id=None, lock=True):
    """Refuse a user attestation that conflicts with an already enrolled portal."""
    rows = connection.execute(select(m.company_sources).order_by(m.company_sources.c.id)).mappings().all()
    related = []
    for row in rows:
        row_hosts = [normalize_domain(row[key]) for key in
                     ('endpoint', 'career_url', 'feed_url', 'public_api_url', 'search_url') if row[key]]
        if any(value and (value == host or value.endswith('.' + host) or host.endswith('.' + value))
               for value in row_hosts):
            related.append(row)
    lock_ids = {row['id'] for row in related}
    if request_source_id:
        lock_ids.add(request_source_id)
    locked = related
    if lock and connection.dialect.name == 'postgresql' and lock_ids:
        locked = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id.in_(sorted(lock_ids)))
            .order_by(m.company_sources.c.id).with_for_update()).mappings().all()
    for row in locked:
        row_hosts = [normalize_domain(row[key]) for key in
                     ('endpoint', 'career_url', 'feed_url', 'public_api_url', 'search_url') if row[key]]
        if (row['company_id'] != expected_company_id and
                any(value and (value == host or value.endswith('.' + host) or host.endswith('.' + value))
                    for value in row_hosts)):
            raise ValueError('DISCOVERY_COMPANY_IDENTITY_CONFLICT')
    collector_ids = sorted({row['collector_source_id'] for row in locked if row['collector_source_id']})
    for collector_id in collector_ids:
        collector_query = select(m.job_sources).where(m.job_sources.c.id == collector_id)
        if lock and connection.dialect.name == 'postgresql':
            collector_query = collector_query.with_for_update()
        connection.execute(collector_query).mappings().one_or_none()
    return next((row for row in locked if row['id'] == request_source_id), None)


def _domain_evidence_rows(connection, host, *, lock=True):
    if lock:
        return lock_domain_evidence(connection, host)
    domain = normalize_domain(host)
    if not domain:
        raise ValueError('COMPANY_DOMAIN_INVALID')
    return [dict(row) for row in connection.execute(select(m.company_domains).where(
        m.company_domains.c.domain == domain).order_by(m.company_domains.c.id)).mappings()]


def _user_confirmation_proof(connection, request, *, lock=True):
    host = normalize_domain(request['selected_website'])
    if not host:
        return None
    rows = _domain_evidence_rows(connection, host, lock=lock)
    if any(row['company_id'] != request['company_id'] for row in rows):
        return None
    confirmed_company_name = (request['domain_evidence'][0].get('confirmed_company_name')
        if request['domain_evidence'] and isinstance(request['domain_evidence'][0], dict) else None)
    expected = _confirmation_record(dict(request, revision=request['revision'] - 1),
        request['selected_website'], confirmed_company_name)
    if request['authorization'] != 'USER_CONFIRMED_DOMAIN' or request['domain_evidence'] != [expected]:
        return None
    audits = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == request['id'],
        m.audit.c.action == 'COMPANY_DISCOVERY_REQUEST_AUTHORIZED')).scalars().all()
    if not any(payload.get('operation_id') == request['operation_id']
               and payload.get('authorization') == 'USER_CONFIRMED_DOMAIN'
               and payload.get('website') == request['selected_website']
               and payload.get('domain_evidence') == [expected]
               and payload.get('reviewed_revision') == request['revision'] - 1
               and payload.get('source_snapshot_sha256') == _source_snapshot_digest(request)
               for payload in audits):
        return None
    return [expected]


def _source_authorization(request):
    return dict(kind='USER_CONFIRMED_DOMAIN', request_id=request['id'],
        revision=request['revision'], operation_id=request['operation_id'],
        website=request['selected_website'], proof_sha256=request['domain_evidence'][0]['sha256'])


def confirmed_source_domain(connection, source, *, lock=False):
    """Acquire domain authority before any source-host or row lock."""
    reference = source['identity_authorization']
    if not isinstance(reference, dict) or reference.get('kind') != 'USER_CONFIRMED_DOMAIN':
        raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    website = _website(reference.get('website'))
    host = normalize_domain(website)
    career_host = normalize_domain(source['career_url'])
    if not career_host or not (career_host == host or career_host.endswith('.' + host)):
        raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    _domain_evidence_rows(connection, host, lock=lock)
    return host


def source_binding_digest(source):
    fields = ('id', 'company_id', 'provider', 'tenant', 'endpoint', 'career_url', 'collector_source_id')
    return hashlib.sha256(json.dumps({key: source[key] for key in fields},
        sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def authorize_confirmed_source(connection, source, *, lock=False):
    """Revalidate a completed review without promoting it to verified domain proof.

    A locking caller owns ingestion, domain and source-host locks in that order.
    The original request, audit and source provenance remain live revocation gates.
    """
    reference = source['identity_authorization']
    host = confirmed_source_domain(connection, source, lock=False)
    initial = connection.execute(select(m.company_discovery_requests).where(
        m.company_discovery_requests.c.id == reference.get('request_id'))).mappings().one_or_none()
    if initial is None or initial['company_id'] != source['company_id']:
        raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    _lock_source_owners_for_domain(connection, host, source['company_id'],
        request_source_id=initial['company_source_id'], lock=lock)
    query = select(m.company_discovery_requests).where(m.company_discovery_requests.c.id == initial['id'])
    request = connection.execute(query.with_for_update() if lock else query).mappings().one()
    if (not _personal(connection) or request['state'] != 'QUEUED'
            or request['company_id'] != source['company_id']
            or _user_confirmation_proof(connection, request, lock=False) is None
            or reference != dict(_source_authorization(request), binding_sha256=source_binding_digest(source))):
        raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == request['operation_id'])).mappings().one_or_none()
    if (operation is None or operation['state'] not in {'RUNNING', 'COMPLETED'}
            or operation['kind'] != 'COMPANY_DISCOVER' or operation['entity_id'] != request['company_id']
            or not isinstance(operation['params'], dict)
            or not isinstance(operation['params'].get('candidate'), dict)
            or operation['params'].get('discovery_request_id') != request['id']
            or operation['params'].get('discovery_request_revision') != request['revision']
            or operation['params'].get('candidate', {}).get('company_website') != request['selected_website']):
        raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    _source(connection, request)
    return {'company_id': request['company_id'], 'evidence': ['USER_CONFIRMED_DOMAIN']}


def _source(connection, request):
    source = connection.execute(select(m.company_sources).where(
        m.company_sources.c.id == request['company_source_id'])).mappings().one()
    if {key: source[key] for key in SOURCE_FIELDS} != request['source_snapshot']:
        raise ValueError('DISCOVERY_SOURCE_CHANGED')
    if not source['enabled']:
        raise ValueError('DISCOVERY_SOURCE_DISABLED')
    if source['collector_source_id']:
        collector = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source['collector_source_id'])).mappings().one()
        if not collector['enabled']:
            raise ValueError('DISCOVERY_SOURCE_DISABLED')
        if collector['provider'] != source['provider'] or collector['tenant'] != source['tenant']:
            raise ValueError('DISCOVERY_SOURCE_CHANGED')
    candidate = connection.execute(select(m.posting_value_candidates, m.postings.c.job_id,
        m.jobs.c.company_id.label('job_company_id')).select_from(m.posting_value_candidates).join(m.postings,
        m.postings.c.id == m.posting_value_candidates.c.posting_id).join(m.jobs, m.jobs.c.id == m.postings.c.job_id).where(
        m.posting_value_candidates.c.id == request['candidate_id'])).mappings().one()
    if (candidate['job_id'] != request['trigger_job_id'] or candidate['job_company_id'] != request['company_id']
            or candidate['company_source_id'] != source['id']
            or _url(candidate['normalized']['attributes']['source_endpoint'], 'ENDPOINT') != source['endpoint']):
        raise ValueError('DISCOVERY_SOURCE_CHANGED')
    return source


def _parent_collection_binding(connection, request, source_id, parent_operation_id,
                               parent_operation_attempt, *, staging):
    if parent_operation_id is None and parent_operation_attempt is None:
        return None
    if (not isinstance(parent_operation_id, str) or not parent_operation_id
            or type(parent_operation_attempt) is not int or parent_operation_attempt < 1):
        return None
    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == parent_operation_id)).mappings().one_or_none()
    if operation is None or operation['kind'] != 'DISCOVER' or operation['attempt_count'] != parent_operation_attempt:
        return None
    params = operation['params'] or {}
    profiles = params.get('profile_ids') or [operation['entity_id']]
    if (params.get('source_id') != source_id or not profiles or profiles[0] != request['profile_id']
            or (params.get('profile_version') is not None
                and params.get('profile_version') != request['profile_version'])):
        return None
    if operation['cancel_requested']:
        return None
    if operation['state'] == 'RUNNING':
        if not operation['lease_expires_at'] or operation['lease_expires_at'] <= now():
            return None
    elif operation['state'] != 'COMPLETED':
        return None
    if staging and operation['state'] != 'RUNNING':
        return None
    return {'parent_operation_id': parent_operation_id,
            'parent_operation_attempt': parent_operation_attempt}


def _aggregator_bootstrap_pending(connection, request, hint, *, fixture=False, target_revision=None,
                                  parent_operation_id=None, parent_operation_attempt=None,
                                  validate_parent_staging=False, verification_version=None, lock=False):
    """Bind a generated, non-authoritative pointer to current persisted intake."""
    from services.company_discovery.aggregator_bootstrap import (
        AGGREGATORS, bootstrap_schemas, canonical_digest, normalized_projection, source_policy_projection,
    )
    from packages.domain.employer_verification import verification_policy_snapshot

    fields = {'schema', 'version', 'provider', 'listing_url', 'selected_requisition',
              'raw_sha256', 'normalized_sha256', 'candidate_url', 'candidate_kind'}
    if (not isinstance(hint, dict) or set(hint) != fields
            or hint.get('schema') != AGGREGATOR_BOOTSTRAP_HINT_SCHEMA
            or type(hint.get('version')) is not int or hint['version'] != 1
            or hint.get('provider') not in AGGREGATORS):
        return None
    try:
        source = _source(connection, request)
        collector = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source['collector_source_id'])).mappings().one()
        policy = source_policy_projection(collector)
        raw_join = connection.execute(select(
            m.posting_value_candidates,
            m.posting_snapshots.c.raw.label('snapshot_raw'),
            m.posting_snapshots.c.sha256.label('snapshot_sha256'),
            m.postings.c.raw.label('posting_raw'),
            m.jobs.c.attributes.label('job_attributes'),
        ).select_from(m.posting_value_candidates)
            .join(m.posting_snapshots, m.posting_snapshots.c.id == m.posting_value_candidates.c.posting_snapshot_id)
            .join(m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id)
            .join(m.jobs, m.jobs.c.id == m.postings.c.job_id)
            .where(m.posting_value_candidates.c.id == request['candidate_id'])).mappings().one()
        quality = connection.execute(select(m.source_quality_observations).where(
            m.source_quality_observations.c.id == raw_join['quality_observation_id'])).mappings().one()
        normalized = dict(raw_join['normalized'])
        normalized['application_url'] = raw_join['application_url']
        projection = normalized_projection(normalized)
        raw = raw_join['snapshot_raw']
        if lock and verification_version == 2:
            # Preserve the intake lock order: never wait on a profile writer
            # while holding ingestion/source/request locks. SHARE, not KEY
            # SHARE, blocks ordinary profile UPDATE through this transaction.
            locked_version = connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == request['profile_id']).with_for_update(
                    read=True, skip_locked=True)).scalar_one_or_none()
            if locked_version != request['profile_version']:
                return None
        profile = Store._profile_on(connection, request['profile_id']) if request['profile_id'] else None
        verification_policy = verification_policy_snapshot(profile) if profile else None
        profile_policy = ((profile or {}).get('preferences') or {}).get('company_discovery') or {}
        endpoint = urlsplit(str(source['endpoint']))
        listing = urlsplit(str(hint.get('listing_url') or ''))
    except (KeyError, TypeError, ValueError):
        return None
    if (not request['profile_id'] or not profile
            or profile['version'] != request['profile_version']
            or profile_policy.get('company_discovery_enabled', True) is not True
            or source['provider'] != hint['provider'] or source['tenant'] != 'default'
            or not source['enabled'] or not collector['enabled']
            or policy['id'] != source['collector_source_id']
            or policy['provider'] != hint['provider'] or policy['tenant'] != 'default'
            or (hint['provider'] == 'wwr' and policy['strategy'] != 'FEED')
            or (hint['provider'] in {'remotive', 'yubhub'} and policy['strategy'] != 'PUBLIC_JSON')
            or not endpoint.hostname or endpoint.scheme != 'https'
            or endpoint.hostname != AGGREGATORS[hint['provider']]
            or listing.scheme != 'https' or listing.hostname != endpoint.hostname
            or raw_join['snapshot_sha256'] != canonical_digest(raw)
            or canonical_digest(raw_join['posting_raw']) != raw_join['snapshot_sha256']
            or hint['raw_sha256'] != raw_join['snapshot_sha256']
            or hint['normalized_sha256'] != canonical_digest(projection)
            or hint['selected_requisition'] != projection['requisition']
            or raw_join['job_attributes'].get('fictional')
            or not quality['succeeded'] or not quality['available']
            or quality['configured_source_id'] != source['collector_source_id']
            or quality['source_endpoint'] != source['endpoint']
            or quality['company_source_id'] is not None):
        return None
    # Aggregator-origin verification has its own explicit opt-in. Do not turn
    # a missing/disabled policy into a legacy V1 bootstrap or a generic company
    # discovery request for the same aggregator candidate.
    if verification_policy is None:
        return None
    if hint['provider'] == 'yubhub':
        from services.discovery.sources.yubhub import API_URL

        if source['endpoint'] != API_URL:
            return None
    if fixture and not ((policy['provider'] == 'wwr' and policy['strategy'] == 'FEED')
                        or (policy['provider'] in {'remotive', 'yubhub'} and policy['strategy'] == 'PUBLIC_JSON')):
        return None
    company_source_snapshot = {key: source[key] for key in SOURCE_FIELDS}
    parent_binding = _parent_collection_binding(connection, request, source['collector_source_id'],
        parent_operation_id, parent_operation_attempt, staging=validate_parent_staging)
    if (parent_operation_id is not None or parent_operation_attempt is not None) and parent_binding is None:
        return None
    version = 2 if verification_policy is not None else 1
    if verification_version is not None and (
            type(verification_version) is not int or verification_version != version):
        return None
    extra_binding = {}
    if version == 2:
        if parent_binding is None:
            return None
        parent = connection.execute(select(m.operations).where(
            m.operations.c.id == parent_operation_id)).mappings().one_or_none()
        parent_request_id = (parent['params'] or {}).get('request_id') if parent else None
        if (type(parent_request_id) is not str
                or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', parent_request_id) is None):
            return None
        extra_binding = dict(parent_request_id=parent_request_id,
            verification_policy=verification_policy,
            verification_policy_sha256=canonical_digest(verification_policy))
    intent = {
        'schema': bootstrap_schemas(version)[0],
        'version': version,
        'hint': dict(hint),
        'binding': {
            'request_id': request['id'], 'company_id': request['company_id'],
            'request_revision': (request['revision'] + 1 if target_revision is None else target_revision),
            'company_source_id': source['id'], 'candidate_id': request['candidate_id'],
            'trigger_job_id': request['trigger_job_id'], 'profile_id': request['profile_id'],
            'profile_version': request['profile_version'],
            'posting_snapshot_id': raw_join['posting_snapshot_id'],
            'quality_observation_id': raw_join['quality_observation_id'],
            'source_id': source['collector_source_id'],
            'source_snapshot': company_source_snapshot,
            'source_snapshot_sha256': canonical_digest(company_source_snapshot),
            'source_policy': dict(policy), 'source_policy_sha256': canonical_digest(policy),
            'raw_sha256': raw_join['snapshot_sha256'],
            'normalized_sha256': canonical_digest(projection),
            'selected_requisition': projection['requisition'],
            **(parent_binding or {}),
            **extra_binding,
        },
    }
    intent['sha256'] = canonical_digest(intent)
    return intent


def _aggregator_bootstrap_receipt(connection, request, intent, receipt):
    """Validate resolver output against the current durable pending intent."""
    from services.company_discovery.aggregator_bootstrap import (
        bootstrap_schemas, canonical_digest, normalized_projection, source_policy_projection,
        validate_v2_observations,
    )

    try:
        version = intent['version']
        schemas = bootstrap_schemas(version)
    except (ValueError, TypeError, KeyError):
        return None

    receipt_fields = {
        'schema', 'version', 'execution_scope', 'raw_sha256', 'normalized_projection',
        'normalized_sha256', 'selected_requisition', 'source_id', 'source_snapshot',
        'source_snapshot_sha256', 'source_policy_sha256', 'profile_id', 'profile_version',
        'employer_url', 'job_response_sha256', 'apply_url', 'apply_response_sha256',
        'native', 'discovery_chain', 'budget', 'sha256',
    }
    if version == 2:
        receipt_fields |= {'pending_sha256', 'verification_policy_sha256', 'origin_policies'}
    if (not isinstance(receipt, dict) or set(receipt) != receipt_fields
            or receipt.get('schema') != schemas[1]
            or type(receipt.get('version')) is not int or receipt['version'] != version):
        return None
    unsigned = {key: value for key, value in receipt.items() if key != 'sha256'}
    if receipt.get('sha256') != canonical_digest(unsigned):
        return None
    binding = intent['binding']
    if version == 2 and (receipt['pending_sha256'] != intent['sha256']
            or not validate_v2_observations(receipt, binding, intent['hint'])):
        return None
    try:
        source = _source(connection, request)
        collector = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source['collector_source_id'])).mappings().one()
        policy = source_policy_projection(collector)
        candidate = connection.execute(select(m.posting_value_candidates).where(
            m.posting_value_candidates.c.id == request['candidate_id'])).mappings().one()
        normalized = dict(candidate['normalized'])
        normalized['application_url'] = candidate['application_url']
        projection = normalized_projection(normalized)
        profile = Store._profile_on(connection, request['profile_id'])
    except (KeyError, TypeError, ValueError):
        return None
    native = receipt.get('native')
    if not isinstance(native, dict) or set(native) != {
            'provider', 'tenant', 'job_id', 'title', 'absolute_url', 'endpoint',
            'native_response_sha256', 'native_json_sha256'}:
        return None
    tenant = native.get('tenant')
    job_id = native.get('job_id')
    employer = receipt.get('employer_url')
    expected_endpoint = f'https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs/{job_id}'
    hashes = (
        receipt.get('job_response_sha256'), receipt.get('normalized_sha256'),
        receipt.get('source_snapshot_sha256'), receipt.get('source_policy_sha256'),
        native.get('native_response_sha256'), native.get('native_json_sha256'),
    )
    try:
        employer_parsed = urlsplit(employer)
        apply_parsed = urlsplit(receipt['apply_url']) if receipt.get('apply_url') else None
        same_apply_origin = (apply_parsed is None or
            (employer_parsed.scheme == apply_parsed.scheme == 'https'
             and employer_parsed.hostname == apply_parsed.hostname
             and employer_parsed.port in (None, 443) and apply_parsed.port in (None, 443)
             and not employer_parsed.username and not employer_parsed.password
             and not apply_parsed.username and not apply_parsed.password))
    except (TypeError, ValueError):
        same_apply_origin = False
    chain = receipt.get('discovery_chain')
    chain_valid = (isinstance(chain, list) and 1 <= len(chain) <= 4 and all(
        isinstance(item, dict) and set(item) == {'url', 'final_url', 'sha256'}
        and isinstance(item.get('url'), str) and isinstance(item.get('final_url'), str)
        and re.fullmatch(r'[0-9a-f]{64}', str(item.get('sha256') or ''))
        for item in chain))
    budget = receipt.get('budget')
    budget_valid = isinstance(budget, dict) and (
        type(budget.get('document_requests')) is int and 1 <= budget['document_requests'] <= 4
        and type(budget.get('http_requests')) is int and 1 <= budget['http_requests'] <= 10
        and type(budget.get('reserved_or_received_bytes')) is int
        and 0 <= budget['reserved_or_received_bytes'] <= 20 * 1024 * 1024)
    if (receipt['execution_scope'] not in {'PUBLIC_READ_ONLY', 'CONTROLLED_TRANSPORT'}
            or receipt['raw_sha256'] != binding['raw_sha256']
            or receipt['normalized_projection'] != projection
            or receipt['normalized_sha256'] != binding['normalized_sha256']
            or receipt['selected_requisition'] != binding['selected_requisition']
            or receipt['source_id'] != binding['source_id']
            or receipt['source_snapshot'] != binding['source_snapshot']
            or receipt['source_snapshot_sha256'] != binding['source_snapshot_sha256']
            or receipt['source_policy_sha256'] != binding['source_policy_sha256']
            or receipt['profile_id'] != binding['profile_id']
            or receipt['profile_version'] != binding['profile_version']
            or profile['version'] != binding['profile_version']
            or ((profile.get('preferences') or {}).get('company_discovery') or {}).get(
                'company_discovery_enabled', True) is not True
            or receipt['source_snapshot'] != {key: source[key] for key in SOURCE_FIELDS}
            or receipt['source_snapshot_sha256'] != canonical_digest(receipt['source_snapshot'])
            or receipt['source_policy_sha256'] != canonical_digest(policy)
            or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', str(tenant or ''))
            or not re.fullmatch(r'[1-9][0-9]{0,18}', str(job_id or ''))
            or native.get('provider') != 'greenhouse'
            or native.get('endpoint') != expected_endpoint
            or native.get('absolute_url') != employer
            or native.get('title') != projection['title']
            or not re.fullmatch(r'[0-9a-f]{64}', str(receipt.get('job_response_sha256') or ''))
            or not re.fullmatch(r'[0-9a-f]{64}', str(receipt.get('normalized_sha256') or ''))
            or not re.fullmatch(r'[0-9a-f]{64}', str(receipt.get('source_snapshot_sha256') or ''))
            or not re.fullmatch(r'[0-9a-f]{64}', str(receipt.get('source_policy_sha256') or ''))
            or not re.fullmatch(r'[0-9a-f]{64}', str(native.get('native_response_sha256') or ''))
            or not re.fullmatch(r'[0-9a-f]{64}', str(native.get('native_json_sha256') or ''))
            or employer_parsed.scheme != 'https' or not employer_parsed.hostname
            or not same_apply_origin
            or (receipt.get('apply_url') is None) != (receipt.get('apply_response_sha256') is None)
            or (receipt.get('apply_response_sha256') is not None and not re.fullmatch(
                r'[0-9a-f]{64}', str(receipt.get('apply_response_sha256'))))
            or not chain_valid or not budget_valid):
        return None
    envelope = {'schema': schemas[2],
        'version': version, 'pending_sha256': intent['sha256'],
        'binding': dict(binding), 'receipt': dict(receipt)}
    envelope['sha256'] = canonical_digest(envelope)
    return envelope


def _current_aggregator_bootstrap(connection, operation, request, *, fixture, lock=False):
    """Rebuild the pending proof from DB state; operation parameters are references only."""
    from services.company_discovery.aggregator_bootstrap import bootstrap_schemas, canonical_digest

    params = operation.get('params') or {}
    version = params.get('aggregator_bootstrap_version')
    schemas = bootstrap_schemas(version)
    if (operation.get('kind') != 'COMPANY_DISCOVER'
            or params.get('aggregator_bootstrap') != schemas[0]
            or params.get('discovery_request_id') != request['id']
            or params.get('aggregator_bootstrap_pending_sha256') is None
            or params.get('candidate', {}).get('company_website') != request['selected_website']
            or any(key in params for key in ('fixture_monitoring', 'fixture_source_id',
                'fixture_native_acquisition', 'monitoring_source_id',
                'verification_policy', 'verification_policy_override'))):
        raise ValueError('DISCOVERY_AUTHORIZATION_CHANGED')
    fixture_marker = params.get('fixture_aggregator_bootstrap')
    if fixture:
        if (fixture_marker != schemas[3]
                or params.get('fetch_mode') != 'PUBLIC_HTTPS'):
            raise ValueError('DISCOVERY_AUTHORIZATION_REQUIRED')
    elif fixture_marker is not None or params.get('fetch_mode') != 'PUBLIC_HTTPS':
        raise ValueError('DISCOVERY_AUTHORIZATION_REQUIRED')
    evidence = request['domain_evidence']
    if not isinstance(evidence, list) or not evidence:
        raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
    stored_intent = evidence[0]
    if (not isinstance(stored_intent, dict) or stored_intent.get('schema') != schemas[0]
            or type(stored_intent.get('version')) is not int or stored_intent['version'] != version):
        raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
    if version == 2:
        binding_fields = {'request_id', 'company_id', 'request_revision', 'company_source_id',
            'candidate_id', 'trigger_job_id', 'profile_id', 'profile_version', 'posting_snapshot_id',
            'quality_observation_id', 'source_id', 'source_snapshot', 'source_snapshot_sha256',
            'source_policy', 'source_policy_sha256', 'raw_sha256', 'normalized_sha256',
            'selected_requisition', 'parent_operation_id', 'parent_operation_attempt',
            'parent_request_id', 'verification_policy', 'verification_policy_sha256'}
        if (set(stored_intent) != {'schema', 'version', 'hint', 'binding', 'sha256'}
                or not isinstance(stored_intent.get('binding'), dict)
                or set(stored_intent['binding']) != binding_fields):
            raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
    current = _aggregator_bootstrap_pending(connection, request, stored_intent.get('hint'),
        fixture=fixture, target_revision=request['revision'],
        parent_operation_id=(stored_intent.get('binding') or {}).get('parent_operation_id'),
        parent_operation_attempt=(stored_intent.get('binding') or {}).get('parent_operation_attempt'),
        verification_version=version, lock=lock)
    if (current is None or current != stored_intent
            or stored_intent.get('sha256') != canonical_digest({
                key: value for key, value in stored_intent.items() if key != 'sha256'})
            or params.get('aggregator_bootstrap_pending_sha256') != stored_intent.get('sha256')):
        raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
    state = request['authorization']
    if state == AGGREGATOR_BOOTSTRAP_PENDING:
        if len(evidence) != 1:
            raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
        return {'authorization': state, 'pending': stored_intent}
    if state == AGGREGATOR_BOOTSTRAP_VERIFIED:
        if len(evidence) not in {2, 3}:
            raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
        envelope = evidence[1]
        if version == 2 and (not isinstance(envelope, dict) or set(envelope) != {
                'schema', 'version', 'pending_sha256', 'binding', 'receipt', 'sha256'}):
            raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
        if (not isinstance(envelope, dict) or envelope.get('schema') != schemas[2]
                or type(envelope.get('version')) is not int or envelope['version'] != version
                or envelope.get('pending_sha256') != stored_intent['sha256']
                or envelope.get('binding') != stored_intent['binding']
                or envelope.get('sha256') != canonical_digest({
                    key: value for key, value in envelope.items() if key != 'sha256'})):
            raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
        checked = _aggregator_bootstrap_receipt(connection, request, stored_intent, envelope.get('receipt'))
        if checked != envelope:
            raise ValueError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
        domain_context = None
        if len(evidence) == 3:
            website, domain_proof = _origin(connection, request['company_id'])
            if not website or evidence[2:] != domain_proof:
                raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
            domain_context = {'website': website, 'evidence': domain_proof}
        return {'authorization': state, 'pending': stored_intent,
            'bootstrap_envelope': envelope, 'bootstrap_receipt': envelope['receipt'],
            'domain_context': domain_context}
    raise ValueError('DISCOVERY_AUTHORIZATION_REQUIRED')


def _status(connection, request):
    if request['operation_id']:
        return connection.execute(select(m.operations.c.state).where(
            m.operations.c.id == request['operation_id'])).scalar_one()
    return request['state']


def _queue(connection, request, website, authorization, evidence, *, audit_details=None):
    company = connection.execute(select(m.companies).where(m.companies.c.id == request['company_id'])).mappings().one()
    candidate = {'company_name': company['name'], 'company_website': website}
    if authorization in {'USER_CONFIRMED_DOMAIN', 'ATS_JOB_LINK_CANDIDATE',
                         AGGREGATOR_BOOTSTRAP_PENDING}:
        # Candidate reads retain their source employer identity. Neither these
        # reads nor a user's review grant shared verified domain authority.
        resolved = {'company_id': request['company_id'], 'evidence': [authorization]}
    else:
        resolved = resolve_public_company(None, candidate, connection=connection)
    if ('VERIFIED_DOMAIN_MATCH' in resolved['evidence'] and resolved['company_id'] != request['company_id']
            or authorization in {'VERIFIED_DOMAIN', 'USER_CONFIRMED_DOMAIN'}
            and resolved['company_id'] != request['company_id']):
        raise ValueError('DISCOVERY_COMPANY_IDENTITY_CONFLICT')
    revision = request['revision'] + 1
    trigger_reason = _request_trigger_reason(request['reasons'])
    params = dict(candidate=candidate, fetch_mode='PUBLIC_HTTPS',
        profile_id=request['profile_id'], profile_version=request['profile_version'],
        trigger_reason=trigger_reason,
        dispatch_priority='HIGH' if 'HIGH_MATCH_JOB' in request['reasons'] else 'NORMAL',
        discovery_request_id=request['id'], discovery_request_revision=revision)
    if authorization == 'ATS_JOB_LINK_CANDIDATE':
        params['native_job_link'] = evidence[0]
    if authorization == AGGREGATOR_BOOTSTRAP_PENDING:
        from services.company_discovery.aggregator_bootstrap import bootstrap_schemas
        version = evidence[0]['version']
        schemas = bootstrap_schemas(version)
        params.update(aggregator_bootstrap=schemas[0],
            aggregator_bootstrap_version=version,
            aggregator_bootstrap_pending_sha256=evidence[0]['sha256'])
        if _fixture(connection):
            params['fixture_aggregator_bootstrap'] = schemas[3]
    if _fixture(connection):
        native_fixture = (authorization == 'ATS_JOB_LINK_CANDIDATE' and evidence
            and _fixture_native_proof(connection, request) == evidence[0])
        bootstrap_fixture = (authorization == AGGREGATOR_BOOTSTRAP_PENDING and evidence
            and isinstance(evidence[0], dict)
            and evidence[0].get('schema') == params.get('aggregator_bootstrap')
            and type(evidence[0].get('version')) is int
            and evidence[0]['version'] == params.get('aggregator_bootstrap_version'))
        if not (native_fixture or bootstrap_fixture):
            raise ValueError('DISCOVERY_AUTHORIZATION_REQUIRED')
        if native_fixture:
            params['fixture_native_acquisition'] = FIXTURE_NATIVE_ACQUISITION
    operation_id = enqueue_operation(None, 'COMPANY_DISCOVER', resolved['company_id'], params, connection=connection)
    connection.execute(update(m.company_discovery_requests).where(m.company_discovery_requests.c.id == request['id'])
        .values(revision=revision, selected_website=website, authorization=authorization,
                domain_evidence=evidence, operation_id=operation_id, state='QUEUED'))
    _audit(connection, request, 'COMPANY_DISCOVERY_REQUEST_AUTHORIZED', new_revision=revision,
           operation_id=operation_id, authorization=authorization, website=website,
           **(audit_details or {}))
    return {'status': 'QUEUED', 'operation_id': operation_id, 'revision': revision}


_REQUEST_TRIGGER_PRIORITY = (
    'USER_SAVED_COMPANY',
    'USER_PREFERRED_COMPANY',
    'USER_ADDED_COMPANY',
    'HIGH_MATCH_JOB',
    'REPEATED_AGGREGATOR_APPEARANCE',
    'NEW_ATS_TENANT',
    'KNOWN_SOURCE_BROKEN',
    'MATCH_ELIGIBLE_JOB',
)


def _request_trigger_reason(reasons):
    """Preserve the reviewed request's primary trigger in queued operation readback.

    Explicit user actions and high-match jobs retain their existing precedence.
    Distinct reviewed discovery triggers (repeated aggregator appearance and
    new ATS tenant) outrank only the generic match-eligibility reason so a
    reviewed redirect or aggregator request keeps its own trigger readback.
    """
    for reason in _REQUEST_TRIGGER_PRIORITY:
        if reason in reasons:
            return reason
    return 'PREVIOUSLY_UNSEEN_COMPANY'


def _promote_queued_priority(connection, request):
    """Raise existing outbox priority without replacing its reviewed authority."""
    if (request['state'] != 'QUEUED' or not request['operation_id']
            or 'HIGH_MATCH_JOB' not in request['reasons']):
        return
    # Serialize with claim/cancellation. A worker that already claimed the task
    # keeps its snapshot; rescoring never creates another execution attempt.
    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == request['operation_id'],
        m.operations.c.kind == 'COMPANY_DISCOVER',
        m.operations.c.state == 'QUEUED',
        m.operations.c.cancel_requested.is_(False),
    ).with_for_update()).mappings().one_or_none()
    if operation is None:
        return
    params = operation['params']
    if (not isinstance(params, dict) or not isinstance(params.get('candidate'), dict)
            or params.get('discovery_request_id') != request['id']
            or params.get('discovery_request_revision') != request['revision']
            or params.get('profile_id') != request['profile_id']
            or params.get('profile_version') != request['profile_version']
            or params['candidate'].get('company_website') != request['selected_website']
            or (request['authorization'] != 'USER_CANDIDATE'
                and operation['entity_id'] != request['company_id'])
            or params.get('dispatch_priority', 'NORMAL') != 'NORMAL'):
        return
    # An unverified USER_CANDIDATE intentionally has a separate resolved company
    # identity. The same request/revision/profile/origin binding remains required;
    # the worker still revalidates that identity and all authority before egress.
    # Preserve queue age, backoff, attempts, cancellation and authorization.
    # Existing Redis deliveries use the company claim priority gate as well.
    connection.execute(update(m.operations).where(m.operations.c.id == operation['id'])
        .values(params={**params, 'dispatch_priority': 'HIGH'}))
    _audit(connection, request, 'COMPANY_DISCOVERY_REQUEST_PRIORITY_PROMOTED',
           operation_id=operation['id'], previous_priority='NORMAL', dispatch_priority='HIGH')


def record_discovery_requests(connection, job_ids, profile=None, *, new_company_ids=(),
                              aggregator_bootstrap_candidates=None, parent_operation_id=None,
                              parent_operation_attempt=None, allow_source_less=True):
    """Acquire coalesced request locks in one order after all job/match writes."""
    keys = []
    for job in connection.execute(select(m.jobs).where(m.jobs.c.id.in_(sorted(set(job_ids))))).mappings():
        selected = (job['attributes'].get('source_resolution') or {}).get('selected_candidate_id')
        if selected:
            source_id = connection.execute(select(m.posting_value_candidates.c.company_source_id).where(
                m.posting_value_candidates.c.id == selected)).scalar_one()
            keys.append((job['company_id'], source_id, job['id'], selected))
        else:
            # A canonical/manual job can have a real match without posting lineage.
            # Only a separately verified employer origin may authorize its trigger.
            keys.append((job['company_id'], '', job['id'], None))
    for company_id, _, job_id, selected in sorted(keys):
        if selected is None:
            if parent_operation_id is None and allow_source_less:
                queue_source_less_discovery(connection, job_id, profile, 'HIGH_MATCH_JOB')
            continue
        if (allow_source_less and parent_operation_id is None
                and not has_verified_company_source_binding(connection, job_id)):
            result = queue_source_less_discovery(connection, job_id, profile, 'HIGH_MATCH_JOB')
            if result['status'] in {'QUEUED', 'ALREADY_MONITORED'}:
                continue
        request_id = record_discovery_request(connection, job_id, profile, is_new_company=company_id in new_company_ids,
            expected_candidate_id=selected,
            aggregator_bootstrap_candidate=(aggregator_bootstrap_candidates or {}).get(selected)
                if isinstance(aggregator_bootstrap_candidates, dict) else None,
            parent_operation_id=parent_operation_id,
            parent_operation_attempt=parent_operation_attempt)
        if request_id is None and parent_operation_id is None and allow_source_less:
            queue_source_less_discovery(connection, job_id, profile, 'HIGH_MATCH_JOB')


def _verified_company_source_binding(connection, job, candidate, source):
    """Require posting, candidate, quality receipt and collector to agree exactly."""
    collector_id = source.get('collector_source_id')
    posting = connection.execute(select(m.postings).where(
        m.postings.c.id == candidate['posting_id'])).mappings().one_or_none()
    quality = connection.execute(select(m.source_quality_observations).where(
        m.source_quality_observations.c.id == candidate['quality_observation_id'])).mappings().one_or_none()
    attributes = (candidate.get('normalized') or {}).get('attributes')
    if (posting is None or quality is None or not isinstance(attributes, dict)
            or candidate['company_source_id'] not in {None, source['id']}
            or posting['job_id'] != job['id'] or job['company_id'] != source['company_id']
            or posting['source_url'] != source['endpoint']
            or quality['source_endpoint'] != source['endpoint']
            or not quality['succeeded'] or not quality['available']
            or attributes.get('source_endpoint') != source['endpoint']):
        return False
    if not collector_id:
        # Explicit company-feed source lineage remains valid without a global
        # collector; its exact endpoint and successful quality receipt are bound.
        return candidate['company_source_id'] == source['id'] and quality['company_source_id'] == source['id']
    collector = connection.execute(select(m.job_sources).where(
        m.job_sources.c.id == collector_id)).mappings().one_or_none()
    return bool(
        collector is not None and posting is not None and quality is not None
        and collector['enabled'] and collector['provider'] == source['provider']
        and collector['tenant'] == source['tenant']
        and (candidate['company_source_id'] in {None, source['id']})
        and quality['company_source_id'] in {None, source['id']}
        and quality['configured_source_id'] == collector_id
        and attributes.get('provider', source['provider']) == source['provider']
        and attributes.get('tenant', source['tenant']) == source['tenant']
        and attributes.get('source_endpoint', source['endpoint']) == source['endpoint']
        and attributes.get('source_id', source['id']) in {source['id'], collector_id})


def has_verified_company_source_binding(connection, job_id):
    """Return whether a job's selected posting has one exact collector binding."""
    job = connection.execute(select(m.jobs).where(m.jobs.c.id == job_id)).mappings().one_or_none()
    if job is None:
        return False
    selected = (job['attributes'].get('source_resolution') or {}).get('selected_candidate_id')
    if not selected:
        return False
    candidate = connection.execute(select(m.posting_value_candidates).where(
        m.posting_value_candidates.c.id == selected)).mappings().one_or_none()
    if candidate is None:
        return False
    source = connection.execute(select(m.company_sources).where(
        m.company_sources.c.id == candidate['company_source_id'])).mappings().one_or_none()
    return bool(source and _verified_company_source_binding(connection, job, candidate, source))


def queue_source_less_discovery(connection, job_id, profile, reason, *, company_id=None,
                                request_token=None):
    """Queue discovery from a canonical job only when its employer origin is verified.

    This path deliberately does not infer a company website from an aggregator,
    collector, application URL, or company name. Existing verified domain evidence
    is the only binding that can move the intent to the public discovery outbox.
    """
    if reason not in {'HIGH_MATCH_JOB', 'USER_PREFERRED_COMPANY'}:
        raise ValueError('DISCOVERY_TRIGGER_INVALID')
    if not profile:
        return {'status': 'NOT_QUEUED', 'reason': 'PROFILE_REQUIRED'}
    job = (connection.execute(select(m.jobs).where(m.jobs.c.id == job_id)).mappings().one_or_none()
           if job_id else None)
    if job_id and (job is None or job['attributes'].get('fictional')):
        return {'status': 'NOT_QUEUED', 'reason': 'JOB_NOT_ELIGIBLE'}
    company_id = job['company_id'] if job is not None else company_id
    if company_id is None:
        return {'status': 'NOT_QUEUED', 'reason': 'JOB_COMPANY_REQUIRED'}
    company = connection.execute(select(m.companies).where(
        m.companies.c.id == company_id)).mappings().one_or_none()
    if company is None:
        return {'status': 'NOT_QUEUED', 'reason': 'COMPANY_NOT_FOUND'}
    current_profile = Store._profile_on(connection, profile['id'])
    if current_profile is None or current_profile['version'] != profile['version']:
        return {'status': 'NOT_QUEUED', 'reason': 'PROFILE_CHANGED'}
    policy = (current_profile.get('preferences') or {}).get('company_discovery') or {}
    if policy.get('company_discovery_enabled', True) is not True:
        return {'status': 'NOT_QUEUED', 'reason': 'COMPANY_DISCOVERY_DISABLED'}
    if reason == 'HIGH_MATCH_JOB':
        score = connection.execute(select(m.matches.c.score).where(
            m.matches.c.job_id == job_id,
            m.matches.c.profile_id == profile['id'],
            m.matches.c.profile_version == profile['version'])).scalar_one_or_none()
        if score is None or score < policy.get('priority_match_for_discovery', 80):
            return {'status': 'NOT_QUEUED', 'reason': 'HIGH_MATCH_THRESHOLD_NOT_MET'}
    website, evidence = _origin(connection, company_id)
    if website is None or not evidence:
        return {'status': 'NOT_QUEUED', 'reason': 'EMPLOYER_ORIGIN_UNVERIFIED'}
    from services.company_discovery.public_resolution import resolve_public_company
    from services.discovery.pause import is_company_paused
    from workers.dispatch import enqueue_operation
    if is_company_paused(connection, company_id):
        return {'status': 'NOT_QUEUED', 'reason': 'COMPANY_AUTOMATION_PAUSED'}
    candidate = {'company_name': company['name'], 'company_website': website,
                 'trigger_evidence': [reason]}
    resolved = resolve_public_company(None, candidate, connection=connection)
    if resolved['company_id'] != company_id:
        return {'status': 'NOT_QUEUED', 'reason': 'COMPANY_IDENTITY_CONFLICT'}
    if reason == 'HIGH_MATCH_JOB':
        completed = connection.execute(select(m.operations.c.id).where(
            m.operations.c.kind == 'COMPANY_DISCOVER',
            m.operations.c.entity_id == company_id,
            m.operations.c.state == 'COMPLETED',
            m.operations.c.params['profile_id'].as_string() == profile['id'],
            m.operations.c.params['profile_version'].as_string() == profile['version'],
        ).limit(1)).scalar_one_or_none()
        if completed is not None:
            return {'status': 'NOT_QUEUED', 'reason': 'DISCOVERY_ALREADY_COMPLETED'}
    if _has_healthy_direct_source(connection, company_id, website):
        return {'status': 'ALREADY_MONITORED', 'company_id': company_id, 'operation_id': None,
                'reason': reason}
    trigger_id = identity('company-discovery-source-less-trigger-v1', profile['id'],
                          profile['version'], company_id, job_id, reason, request_token)
    prior = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.id == trigger_id,
        m.audit.c.entity_id == profile['id'],
        m.audit.c.action == 'COMPANY_DISCOVERY_SOURCELESS_TRIGGER')).scalar_one_or_none()
    if isinstance(prior, dict):
        return prior['response']
    hourly_cap = policy.get('max_new_company_discoveries_per_hour', 12)
    cutoff = (datetime.fromisoformat(now().replace('Z', '+00:00')) - timedelta(hours=1)).isoformat()
    recent = connection.execute(select(m.audit.c.id).where(
        m.audit.c.entity_id == profile['id'],
        m.audit.c.action == 'COMPANY_DISCOVERY_SOURCELESS_TRIGGER',
        m.audit.c.timestamp >= cutoff,
    )).scalars().all()
    if len(recent) >= hourly_cap:
        return {'status': 'NOT_QUEUED', 'reason': 'DISCOVERY_RATE_LIMIT'}
    params = {
        'candidate': candidate,
        'fetch_mode': 'PUBLIC_HTTPS',
        'trigger_reason': reason,
        'profile_id': profile['id'],
        'profile_version': profile['version'],
        'trigger_job_id': job_id,
        'source_binding': {'method': 'VERIFIED_COMPANY_DOMAIN', **evidence[0]},
        'resolution': {'company_id': company_id, 'confidence': resolved['confidence'],
                       'evidence': resolved['evidence']},
    }
    if request_token is not None:
        params['request_token'] = request_token
    if reason == 'HIGH_MATCH_JOB':
        params['dispatch_priority'] = 'HIGH'
    operation_id = enqueue_operation(None, 'COMPANY_DISCOVER', company_id, params,
                                     connection=connection)
    response = {'status': 'QUEUED', 'company_id': company_id, 'operation_id': operation_id,
                'reason': reason}
    connection.execute(m.audit.insert().values(
        id=trigger_id, entity_id=profile['id'], action='COMPANY_DISCOVERY_SOURCELESS_TRIGGER',
        payload={'company_id': company_id, 'job_id': job_id, 'reason': reason,
                 'operation_id': operation_id, 'response': response}, timestamp=now()))
    return response


def authorize_source_less_discovery(store, operation, *, connection=None):
    """Revalidate source-less trigger proof before public reads and enrollment."""
    from contextlib import nullcontext
    from services.company_discovery.public_resolution import resolve_public_company
    from services.discovery.pause import is_company_paused

    with (nullcontext(connection) if connection is not None else store.engine.connect()) as conn:
        params = operation.get('params') if isinstance(operation, dict) else None
        if (operation.get('kind') != 'COMPANY_DISCOVER' or not isinstance(params, dict)
                or params.get('trigger_reason') not in {'HIGH_MATCH_JOB', 'USER_PREFERRED_COMPANY'}
                or params.get('fetch_mode') != 'PUBLIC_HTTPS' or params.get('discovery_request_id')
                or params.get('monitoring_source_id')):
            raise ValueError('DISCOVERY_TRIGGER_INVALID')
        company_id = operation.get('entity_id')
        profile_id = params.get('profile_id')
        profile_version = params.get('profile_version')
        profile = Store._profile_on(conn, profile_id) if isinstance(profile_id, str) else None
        if (profile is None or profile.get('version') != profile_version
                or ((profile.get('preferences') or {}).get('company_discovery') or {}).get(
                    'company_discovery_enabled', True) is not True):
            raise ValueError('DISCOVERY_PROFILE_CHANGED')
        captured_job_id = params.get('trigger_job_id')
        job_id = captured_job_id
        if job_id is not None:
            aliases = m.canonical_job_aliases
            canonical_id = select(aliases.c.canonical_job_id).where(
                aliases.c.id == captured_job_id).scalar_subquery()
            job = conn.execute(select(m.jobs).where(
                m.jobs.c.id == func.coalesce(canonical_id, captured_job_id),
            )).mappings().one_or_none()
            if job is None or job['company_id'] != company_id or job['attributes'].get('fictional'):
                raise ValueError('DISCOVERY_SOURCE_CHANGED')
            job_id = job['id']
        elif params.get('trigger_reason') == 'HIGH_MATCH_JOB':
            raise ValueError('DISCOVERY_TRIGGER_INVALID')
        if params.get('trigger_reason') == 'HIGH_MATCH_JOB':
            policy = (profile.get('preferences') or {}).get('company_discovery') or {}
            score = conn.execute(select(m.matches.c.score).where(
                m.matches.c.job_id == job_id, m.matches.c.profile_id == profile_id,
                m.matches.c.profile_version == profile_version)).scalar_one_or_none()
            if score is None or score < policy.get('priority_match_for_discovery', 80):
                raise ValueError('DISCOVERY_MATCH_THRESHOLD_NOT_MET')
        else:
            request_token = params.get('request_token')
            if not isinstance(request_token, str) or not request_token:
                raise ValueError('DISCOVERY_TRIGGER_INVALID')
            preference_id = identity('company-preference', 1, profile_id, request_token)
            preference = conn.execute(select(m.audit.c.payload).where(
                m.audit.c.id == preference_id,
                m.audit.c.entity_id == profile_id,
                m.audit.c.action == 'COMPANY_PREFERENCE')).scalar_one_or_none()
            from services.matching.company_preferences import _latest_by_company
            preference_rows = conn.execute(select(
                m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp,
            ).where(
                m.audit.c.entity_id == profile_id,
                m.audit.c.action == 'COMPANY_PREFERENCE',
            ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings().all()
            current_preference = _latest_by_company(preference_rows).get(company_id)
            if (not isinstance(preference, dict) or preference.get('company_id') != company_id
                    or preference.get('status') != 'PREFERRED'
                    or not current_preference or current_preference.get('status') != 'PREFERRED'):
                raise ValueError('DISCOVERY_PREFERENCE_CHANGED')
        trigger_id = identity('company-discovery-source-less-trigger-v1', profile_id,
                              profile_version, company_id, captured_job_id,
                              params['trigger_reason'], params.get('request_token'))
        receipt = conn.execute(select(m.audit.c.payload).where(
            m.audit.c.id == trigger_id,
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == 'COMPANY_DISCOVERY_SOURCELESS_TRIGGER')).scalar_one_or_none()
        if (not isinstance(receipt, dict) or receipt.get('company_id') != company_id
                or receipt.get('job_id') != captured_job_id or receipt.get('reason') != params['trigger_reason']
                or receipt.get('operation_id') != operation.get('id')):
            raise ValueError('DISCOVERY_TRIGGER_INVALID')
        company = conn.execute(select(m.companies).where(
            m.companies.c.id == company_id)).mappings().one_or_none()
        candidate = params.get('candidate')
        binding = params.get('source_binding')
        website, evidence = _origin(conn, company_id)
        expected_binding = ({'method': 'VERIFIED_COMPANY_DOMAIN', **evidence[0]}
                            if website is not None and evidence else None)
        if (company is None or not isinstance(candidate, dict)
                or candidate.get('company_name') != company['name']
                or candidate.get('company_website') != website
                or binding != expected_binding or not expected_binding
                or is_company_paused(conn, company_id)):
            raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        resolved = resolve_public_company(None, candidate, connection=conn)
        if resolved['company_id'] != company_id:
            raise ValueError('DISCOVERY_COMPANY_IDENTITY_CHANGED')
        if _has_healthy_direct_source(conn, company_id, website):
            raise ValueError('COMPANY_ALREADY_MONITORED')
        return {'company_id': company_id, 'domain_evidence': expected_binding}


def record_blocked_ats_discovery_request(connection, job_id, profile, *, expected_candidate_id,
                                         blocked_ats_hint):
    """Internal evidence path for recording a NEEDS_ORIGIN_REVIEW NEW_ATS_TENANT intent."""
    if not profile or not expected_candidate_id:
        raise ValueError('DISCOVERY_TRIGGER_INVALID')
    validated = _validate_blocked_ats_hint(blocked_ats_hint)
    return record_discovery_request(
        connection,
        job_id,
        profile,
        expected_candidate_id=expected_candidate_id,
        _blocked_ats_hint=validated,
        _ats_hint_token=_INTERNAL_ATS_HINT_TOKEN,
    )


def record_discovery_request(connection, job_id, profile=None, *, is_new_company=False,
                             expected_candidate_id=None, explicit_reason=None,
                             aggregator_bootstrap_candidate=None, parent_operation_id=None,
                             parent_operation_attempt=None, _blocked_ats_hint=None,
                             _ats_hint_token=None):
    """No network or separate transaction: callers commit jobs, matches and intent together."""
    if explicit_reason not in {None, 'USER_PREFERRED_COMPANY', 'USER_SAVED_COMPANY'}:
        raise ValueError('DISCOVERY_TRIGGER_INVALID')
    if _blocked_ats_hint is not None:
        if _ats_hint_token is not _INTERNAL_ATS_HINT_TOKEN:
            raise ValueError('DISCOVERY_TRIGGER_INVALID')
        _validate_blocked_ats_hint(_blocked_ats_hint)
    fixture = _fixture(connection)
    if not _personal(connection) and not fixture:
        return None
    job = connection.execute(select(m.jobs).where(m.jobs.c.id == job_id)).mappings().one()
    if job['attributes'].get('fictional'):
        return None
    selected = (job['attributes'].get('source_resolution') or {}).get('selected_candidate_id')
    if not selected:
        return None
    if expected_candidate_id is not None and selected != expected_candidate_id:
        # A concurrent collector owns the new winner; never change the bulk lock order.
        return None
    candidate = connection.execute(select(m.posting_value_candidates).where(
        m.posting_value_candidates.c.id == selected)).mappings().one()
    source = connection.execute(select(m.company_sources).where(
        m.company_sources.c.id == candidate['company_source_id'])).mappings().one()
    request_id = identity('company-discovery-request', job['company_id'], source['id'])
    website, _ = _origin(connection, job['company_id'])
    if website and source['enabled'] and source['last_success']:
        endpoint = urlsplit(source['endpoint'])
        employer = urlsplit(website)
        if (endpoint.scheme, endpoint.netloc) == (employer.scheme, employer.netloc):
            # This exact employer origin already supplies successful direct reads.
            # Shared ATS board origins deliberately do not satisfy this check.
            return None
    existing_request = connection.execute(select(m.company_discovery_requests.c.id).where(
        m.company_discovery_requests.c.id == request_id)).scalar_one_or_none()
    if (not fixture and website and explicit_reason is None and _blocked_ats_hint is None
            and existing_request is None
            and _has_healthy_direct_source(connection, job['company_id'], website,
                                           exclude_source_id=source['id'])):
        # A distinct direct source satisfies automatic discovery. Existing
        # intents and explicit preferences retain their review/recovery path.
        return None
    score = None
    if profile:
        score = connection.execute(select(m.matches.c.score).where(m.matches.c.job_id == job_id,
            m.matches.c.profile_id == profile['id'], m.matches.c.profile_version == profile['version'])).scalar_one_or_none()
    preferences = (profile or {}).get('preferences') or {}
    policy = preferences.get('company_discovery') or {}
    if policy.get('company_discovery_enabled', True) is not True:
        return None
    aggregator_bootstrap_manual_review = False
    if aggregator_bootstrap_candidate is not None:
        from packages.domain.employer_verification import verification_policy_snapshot
        if not profile or verification_policy_snapshot(profile) is None:
            # Keep an operator-reviewable request in PERSONAL mode, but never
            # let it flow into automatic website, native-ATS, or bootstrap proof.
            # FIXTURE and ownerless candidates remain conservatively suppressed.
            if fixture or not profile:
                return None
            aggregator_bootstrap_manual_review = True
    minimum_match = policy.get('minimum_match_for_discovery', 60)
    priority_match = policy.get('priority_match_for_discovery', 80)
    hourly_cap = policy.get('max_new_company_discoveries_per_hour', 12)
    reasons = ['PREVIOUSLY_UNSEEN_COMPANY'] if is_new_company else []
    if explicit_reason:
        reasons.append(explicit_reason)
    if _blocked_ats_hint is not None:
        reasons.append('NEW_ATS_TENANT')
    if score is not None and score >= minimum_match:
        reasons.append('MATCH_ELIGIBLE_JOB')
    if score is not None and score >= priority_match:
        reasons.append('HIGH_MATCH_JOB')
    if (profile and explicit_reason is None and _blocked_ats_hint is None
            and is_aggregator_provider(source['provider'])
            and repeated_aggregator_evidence(connection, job['company_id'], now())):
        # Profile-scoped, derived from persisted lineage only; the shared
        # request id, hourly cap and review/queue path below still apply.
        reasons.append('REPEATED_AGGREGATOR_APPEARANCE')
    if not reasons:
        return None
    if profile and connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == profile['id'])).scalar_one_or_none() != profile['version']:
        # Reject stale caller snapshots before an upsert can create a stale
        # company-discovery intent. Recheck after the request lock as well.
        return None
    if (fixture and not aggregator_bootstrap_candidate and _blocked_ats_hint is None
            and not _fixture_native_proof(connection, dict(company_id=job['company_id'],
            company_source_id=source['id'], candidate_id=selected, trigger_job_id=job_id,
            profile_id=profile['id'] if profile else None,
            profile_version=profile['version'] if profile else None))):
        return None
    timestamp = now()
    if profile and connection.execute(select(m.company_discovery_requests.c.id).where(
            m.company_discovery_requests.c.id == request_id)).scalar_one_or_none() is None:
        cutoff = (datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                  - timedelta(hours=1)).isoformat()
        recent_count = connection.execute(select(m.company_discovery_requests.c.id).where(
            m.company_discovery_requests.c.profile_id == profile['id'],
            m.company_discovery_requests.c.created_at >= cutoff,
        )).scalars().all()
        if len(recent_count) >= hourly_cap:
            return None
    upsert(connection, m.company_discovery_requests, dict(id=request_id, company_id=job['company_id'],
        company_source_id=source['id'], candidate_id=selected, trigger_job_id=job_id,
        profile_id=profile['id'] if profile else None, profile_version=profile['version'] if profile else None,
        reasons=reasons, highest_match_score=score, created_at=timestamp, last_seen_at=timestamp,
        state='NEEDS_ORIGIN_REVIEW', revision=1, domain_evidence=[],
        source_snapshot={key: source[key] for key in SOURCE_FIELDS}))
    request = dict(connection.execute(select(m.company_discovery_requests).where(
        m.company_discovery_requests.c.id == request_id).with_for_update()).mappings().one())
    snapshot = {key: source[key] for key in SOURCE_FIELDS}
    incoming_profile_id = profile['id'] if profile else None
    incoming_profile_version = profile['version'] if profile else None
    # A company/source request is coalesced across intakes, not transferable
    # between applicant profiles. In particular, never merge another user's
    # preferences or high-score reasons into its existing authority.
    if request['profile_id'] != incoming_profile_id:
        return None
    if _blocked_ats_hint is not None and (
            request['state'] != 'NEEDS_ORIGIN_REVIEW'
            or request['selected_website'] is not None
            or request['authorization'] is not None
            or request['operation_id'] is not None
            or request['domain_evidence'] != []):
        # Never overwrite or downgrade reviewed, active, dismissed, or authorized intents.
        return request_id
    if aggregator_bootstrap_manual_review and (
            request['state'] != 'NEEDS_ORIGIN_REVIEW'
            or request['selected_website'] is not None
            or request['authorization'] is not None
            or request['operation_id'] is not None
            or request['domain_evidence'] != []):
        # A later intake without current opt-in cannot overwrite any reviewed,
        # active, terminal, or previously authorized request state.
        return request_id
    if profile and connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == incoming_profile_id).with_for_update(
                read=True, skip_locked=True)).scalar_one_or_none() != incoming_profile_version:
        # If the profile changed between preflight and the request lock, roll
        # back this intake transaction (including any newly inserted intent).
        # PostgreSQL SHARE also prevents a later profile UPDATE until commit.
        # A writer already holding the row fails closed without waiting while
        # this intake owns request/job locks (KEY SHARE would not block UPDATE).
        raise ValueError('DISCOVERY_PROFILE_CHANGED')
    if (request['source_snapshot'] != snapshot and request['state'] != 'DISMISSED'
            and _status(connection, request) not in {'QUEUED', 'RUNNING'}):
        fresh = dict(request, candidate_id=selected, trigger_job_id=job_id, source_snapshot=snapshot)
        try:
            _source(connection, fresh)
        except ValueError:
            return request_id
        _audit(connection, request, 'COMPANY_DISCOVERY_REQUEST_RENEWED',
            previous_operation_id=request['operation_id'], previous_candidate_id=request['candidate_id'],
            previous_source_snapshot=request['source_snapshot'], previous_website=request['selected_website'],
            previous_authorization=request['authorization'], previous_domain_evidence=request['domain_evidence'])
        renewed = dict(candidate_id=selected, trigger_job_id=job_id, source_snapshot=snapshot,
            profile_id=profile['id'] if profile else None, profile_version=profile['version'] if profile else None,
            revision=request['revision'] + 1, selected_website=None, authorization=None,
            domain_evidence=[], operation_id=None, state='NEEDS_ORIGIN_REVIEW')
        connection.execute(update(m.company_discovery_requests).where(
            m.company_discovery_requests.c.id == request_id).values(**renewed))
        request.update(renewed)
    if request['profile_version'] != incoming_profile_version:
        if (not profile or request['source_snapshot'] != snapshot
                or request['state'] != 'NEEDS_ORIGIN_REVIEW'
                or request['operation_id'] is not None or request['selected_website'] is not None
                or request['authorization'] is not None or request['domain_evidence'] != []):
            # Reviewed, dismissed, active and terminal intents keep their original
            # profile authority. A new profile revision cannot replay them.
            return request_id
        # The trigger-job foreign key requires a KEY SHARE lock. Do not wait
        # for a collector's competing job lock while holding this request lock.
        job_query = select(m.jobs.c.company_id, m.jobs.c.attributes).where(m.jobs.c.id == job_id)
        if connection.dialect.name == 'postgresql':
            job_query = job_query.with_for_update(read=True, key_share=True, skip_locked=True)
        current_job = connection.execute(job_query).mappings().one_or_none()
        current_selected = ((current_job['attributes'].get('source_resolution') or {}).get(
            'selected_candidate_id') if current_job else None)
        if (not current_job or current_job['company_id'] != request['company_id']
                or current_selected != selected):
            return request_id
        proposed = dict(request, candidate_id=selected, trigger_job_id=job_id,
                        profile_version=incoming_profile_version)
        try:
            _source(connection, proposed)
        except ValueError:
            return request_id
        next_revision = request['revision'] + 1
        _audit(connection, request, 'COMPANY_DISCOVERY_REQUEST_PROFILE_RENEWED',
               previous_profile_version=request['profile_version'],
               profile_version=incoming_profile_version,
               previous_candidate_id=request['candidate_id'], candidate_id=selected,
               previous_trigger_job_id=request['trigger_job_id'], trigger_job_id=job_id,
               new_revision=next_revision)
        renewed = dict(candidate_id=selected, trigger_job_id=job_id,
                       profile_version=incoming_profile_version, revision=next_revision,
                       reasons=list(reasons), highest_match_score=score)
        connection.execute(update(m.company_discovery_requests).where(
            m.company_discovery_requests.c.id == request_id).values(**renewed))
        request.update(renewed)
    if aggregator_bootstrap_manual_review:
        return request_id
    request['reasons'] = sorted(set(request['reasons']) | set(reasons))
    scores = [value for value in (score, request['highest_match_score']) if value is not None]
    connection.execute(update(m.company_discovery_requests).where(m.company_discovery_requests.c.id == request_id)
        .values(reasons=request['reasons'], highest_match_score=max(scores) if scores else None, last_seen_at=timestamp))
    if _blocked_ats_hint is not None:
        return request_id
    if request['state'] == 'NEEDS_ORIGIN_REVIEW':
        website, evidence = _origin(connection, request['company_id'])
        if website:
            if fixture:
                # This scope acquires a native candidate only; verified-domain
                # rediscovery retains its existing PERSONAL authorization path.
                return request_id
            try:
                _source(connection, request)
            except ValueError:
                return request_id
            _queue(connection, request, website, 'VERIFIED_DOMAIN', evidence)
        else:
            from services.company_discovery.domain_acquisition import native_job_link, CANDIDATE
            proof = native_job_link(connection, request)
            if (not proof and request['candidate_id'] != selected
                    and request['source_snapshot'] == snapshot
                    and request['operation_id'] is None and request['selected_website'] is None
                    and request['authorization'] is None and request['domain_evidence'] == []
                    and (request['profile_id'], request['profile_version']) == (
                        profile['id'] if profile else None, profile['version'] if profile else None)):
                # A parked intent without current authority can acquire better
                # evidence from a later job. Keep its identity and profile snapshot;
                # an active or reviewed operation must never be resnapshotted.
                # Refreshing the job FK takes KEY SHARE. Never wait for that
                # lock while holding the request: collectors lock jobs first.
                # Contention leaves this durable intent for a later intake.
                job_query = select(m.jobs.c.company_id, m.jobs.c.attributes).where(m.jobs.c.id == job_id)
                if connection.dialect.name == 'postgresql':
                    job_query = job_query.with_for_update(read=True, key_share=True, skip_locked=True)
                current_job = connection.execute(job_query).mappings().one_or_none()
                current_selected = ((current_job['attributes'].get('source_resolution') or {}).get(
                    'selected_candidate_id') if current_job else None)
                if (current_job and current_job['company_id'] == request['company_id']
                        and current_selected == selected):
                    incoming = dict(request, candidate_id=selected, trigger_job_id=job_id)
                    try:
                        _source(connection, incoming)
                    except ValueError:
                        pass
                    else:
                        proof = native_job_link(connection, incoming)
                if proof:
                    _audit(connection, request, 'COMPANY_DISCOVERY_REQUEST_CANDIDATE_REFRESHED',
                        previous_candidate_id=request['candidate_id'], candidate_id=selected,
                        previous_trigger_job_id=request['trigger_job_id'], trigger_job_id=job_id,
                        new_revision=request['revision'] + 1)
                    connection.execute(update(m.company_discovery_requests).where(
                        m.company_discovery_requests.c.id == request_id).values(
                            candidate_id=selected, trigger_job_id=job_id))
                    request.update(candidate_id=selected, trigger_job_id=job_id)
                    # The existing queue transition advances the revision once;
                    # workers revalidate source and proof before employer egress.
            if proof:
                _source(connection, request)
                _queue(connection, request, proof['website'], CANDIDATE, [proof])
            elif aggregator_bootstrap_candidate is not None:
                proposed = dict(request, candidate_id=selected, trigger_job_id=job_id)
                intent = _aggregator_bootstrap_pending(
                    connection, proposed, aggregator_bootstrap_candidate,
                    fixture=fixture, target_revision=request['revision'] + 1,
                    parent_operation_id=parent_operation_id,
                    parent_operation_attempt=parent_operation_attempt,
                    validate_parent_staging=parent_operation_id is not None
                        or parent_operation_attempt is not None)
                if intent is not None:
                    if request['candidate_id'] != selected or request['trigger_job_id'] != job_id:
                        _audit(connection, request, 'COMPANY_DISCOVERY_REQUEST_CANDIDATE_REFRESHED',
                            previous_candidate_id=request['candidate_id'], candidate_id=selected,
                            previous_trigger_job_id=request['trigger_job_id'], trigger_job_id=job_id,
                            new_revision=request['revision'] + 1)
                        connection.execute(update(m.company_discovery_requests).where(
                            m.company_discovery_requests.c.id == request['id']).values(
                                candidate_id=selected, trigger_job_id=job_id))
                        request.update(candidate_id=selected, trigger_job_id=job_id)
                    request['candidate_id'] = selected
                    request['trigger_job_id'] = job_id
                    _source(connection, request)
                    _queue(connection, request, aggregator_bootstrap_candidate['listing_url'],
                           AGGREGATOR_BOOTSTRAP_PENDING, [intent])
    else:
        _promote_queued_priority(connection, request)
    return request_id


def list_discovery_requests(store, profile_id=None):
    """Return one profile's high-match requests first, with live operation state.

    ``profile_id=None`` remains available to trusted in-process callers; the
    public API resolves an explicit or unambiguous single-profile scope before
    calling this function.
    """
    with store.engine.connect() as connection:
        query = (select(m.company_discovery_requests, m.companies.c.name.label('company_name'),
            m.jobs.c.title.label('job_title')).select_from(m.company_discovery_requests)
            .join(m.companies, m.companies.c.id == m.company_discovery_requests.c.company_id)
            .join(m.jobs, m.jobs.c.id == m.company_discovery_requests.c.trigger_job_id))
        if profile_id is not None:
            query = query.where(m.company_discovery_requests.c.profile_id == profile_id)
        high_match_first = case(
            (cast(m.company_discovery_requests.c.reasons, String).like('%"HIGH_MATCH_JOB"%'), 0),
            else_=1,
        )
        rows = connection.execute(query.order_by(
            high_match_first,
            m.company_discovery_requests.c.last_seen_at.desc(),
            m.company_discovery_requests.c.id,
        ).limit(100)).mappings().all()
        result = []
        for row in rows:
            status = _status(connection, row)
            error = connection.execute(select(m.operations.c.error).where(m.operations.c.id == row['operation_id'])).scalar_one_or_none() if row['operation_id'] else None
            result.append({**{key: row[key] for key in ('id', 'revision', 'company_name', 'job_title', 'reasons',
                'highest_match_score', 'selected_website', 'authorization', 'operation_id', 'last_seen_at')},
                'status': status, 'reason': error or ('EMPLOYER_ORIGIN_UNVERIFIED' if status == 'NEEDS_ORIGIN_REVIEW' else None)})
        return result


def _locked_request(connection, request_id, revision, *, transaction_locked=False):
    if connection.dialect.name == 'sqlite' and not transaction_locked:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
    if not _personal(connection):
        raise ValueError('DISCOVERY_PERSONAL_WORKSPACE_REQUIRED')
    row = connection.execute(select(m.company_discovery_requests).where(
        m.company_discovery_requests.c.id == request_id).with_for_update()).mappings().one_or_none()
    if row is None:
        raise ValueError('DISCOVERY_REQUEST_NOT_FOUND')
    if type(revision) is not int or revision != row['revision']:
        raise ValueError('DISCOVERY_REQUEST_REVISION_CONFLICT')
    return row


def _supersede_queued_aggregator_bootstrap(connection, request):
    """Cancel only the exact unclaimed bootstrap task before explicit review."""
    if request['authorization'] != AGGREGATOR_BOOTSTRAP_PENDING:
        return False
    if request['state'] != 'QUEUED' or not request['operation_id']:
        return False
    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == request['operation_id']).with_for_update()).mappings().one_or_none()
    if (operation is None or operation['kind'] != 'COMPANY_DISCOVER'
            or operation['entity_id'] != request['company_id']
            or operation['state'] != 'QUEUED' or operation['cancel_requested']):
        raise ValueError('DISCOVERY_REQUEST_NOT_REVIEWABLE')
    try:
        current = _current_aggregator_bootstrap(connection, operation, request,
            fixture=_fixture(connection))
    except ValueError:
        raise ValueError('DISCOVERY_REQUEST_NOT_REVIEWABLE') from None
    if current.get('authorization') != AGGREGATOR_BOOTSTRAP_PENDING:
        raise ValueError('DISCOVERY_REQUEST_NOT_REVIEWABLE')

    timestamp = now()
    cancelled = connection.execute(update(m.operations).where(
        m.operations.c.id == operation['id'],
        m.operations.c.state == 'QUEUED',
        m.operations.c.cancel_requested.is_(False),
    ).values(cancel_requested=True, state='CANCELLED', updated_at=timestamp,
        completed_at=timestamp, current_step='FINALIZING', next_attempt_at=None,
        recovery_metadata={'action': 'NONE'}))
    if cancelled.rowcount != 1:
        raise ValueError('DISCOVERY_REQUEST_NOT_REVIEWABLE')
    pending_sha256 = request['domain_evidence'][0]['sha256']
    _audit(connection, request, 'COMPANY_DISCOVERY_BOOTSTRAP_SUPERSEDED',
        previous_operation_id=operation['id'], previous_pending_sha256=pending_sha256,
        superseded_by='USER_REVIEW', next_revision=request['revision'] + 1)
    cleared = dict(state='NEEDS_ORIGIN_REVIEW', selected_website=None,
        authorization=None, domain_evidence=[], operation_id=None)
    connection.execute(update(m.company_discovery_requests).where(
        m.company_discovery_requests.c.id == request['id']).values(**cleared))
    request.update(cleared)
    return True


def approve_discovery_request(store, request_id, website, revision, confirm_company_identity=False,
                              confirmed_company_name=None):
    if type(confirm_company_identity) is not bool:
        raise ValueError('DISCOVERY_IDENTITY_CONFIRMATION_INVALID')
    website = _website(str(website).strip())
    with store.engine.begin() as connection:
        confirmation_rows = []
        if confirm_company_identity:
            if connection.dialect.name == 'sqlite':
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            # The request identity is immutable; this unlocked read only supplies
            # the first key in the global ingestion → domain → source → request order.
            initial = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id)).mappings().one_or_none()
            if initial is None:
                raise ValueError('DISCOVERY_REQUEST_NOT_FOUND')
            lock_company_ingestion(connection, [initial['company_id']])
            host = normalize_domain(website)
            confirmation_rows = lock_domain_evidence(connection, host)
            if any(row['company_id'] != initial['company_id'] for row in confirmation_rows):
                raise ValueError('DISCOVERY_COMPANY_IDENTITY_CONFLICT')
            lock_company_source_hosts(connection, [host])
            _lock_source_owners_for_domain(connection, host, initial['company_id'],
                request_source_id=initial['company_source_id'])
        row = dict(_locked_request(connection, request_id, revision,
            transaction_locked=confirm_company_identity))
        if (confirm_company_identity and
                (row['company_id'] != initial['company_id'] or row['company_source_id'] != initial['company_source_id'])):
            raise ValueError('DISCOVERY_REQUEST_CHANGED')
        status = _status(connection, row)
        if (status == 'QUEUED'
                and row['authorization'] == AGGREGATOR_BOOTSTRAP_PENDING):
            _supersede_queued_aggregator_bootstrap(connection, row)
            status = _status(connection, row)
        if status not in REVIEWABLE:
            raise ValueError('DISCOVERY_REQUEST_NOT_REVIEWABLE')
        _source(connection, row)
        if confirm_company_identity:
            current_name = connection.execute(select(m.companies.c.name).where(
                m.companies.c.id == row['company_id'])).scalar_one_or_none()
            if (not isinstance(current_name, str) or not current_name
                    or confirmed_company_name != current_name):
                raise ValueError('DISCOVERY_IDENTITY_NAME_CONFIRMATION_REQUIRED')
            evidence = [_confirmation_record(row, website, confirmed_company_name)]
            if row.get('profile_id') and row.get('trigger_job_id'):
                from services.company_discovery.domains import record_company_name_confirmation
                record_company_name_confirmation(
                    connection, row['profile_id'], row['company_id'],
                    confirmed_company_name, row['trigger_job_id'], now(),
                )
            return _queue(connection, row, website, 'USER_CONFIRMED_DOMAIN', evidence,
                audit_details=dict(reviewed_revision=row['revision'],
                    confirmation='USER_ASSERTED_COMPANY_DOMAIN', independent_verification=False,
                    confirmed_company_name=confirmed_company_name,
                    domain=normalize_domain(website), source_snapshot_sha256=_source_snapshot_digest(row),
                    domain_evidence=evidence))
        return _queue(connection, row, website, 'USER_CANDIDATE', [])


def dismiss_discovery_request(store, request_id, revision):
    with store.engine.begin() as connection:
        row = _locked_request(connection, request_id, revision)
        if _status(connection, row) != 'NEEDS_ORIGIN_REVIEW':
            raise ValueError('DISCOVERY_REQUEST_NOT_REVIEWABLE')
        connection.execute(update(m.company_discovery_requests).where(m.company_discovery_requests.c.id == request_id)
                           .values(state='DISMISSED', revision=revision + 1))
        _audit(connection, row, 'COMPANY_DISCOVERY_REQUEST_DISMISSED', new_revision=revision + 1)
    return {'status': 'DISMISSED'}


def authorize_discovery_request(store, operation, *, connection=None):
    """Queued parameters are historical evidence; authorize from live state before egress."""
    if connection is None:
        with store.engine.connect() as owned_connection:
            # This path is a standalone, observational egress check. It can run
            # while the import transaction already owns the identity locks, so
            # it must revalidate live evidence without reacquiring those locks.
            return _authorize_discovery_request(store, operation, owned_connection, lock=False)
    return _authorize_discovery_request(store, operation, connection, lock=True)


def _authorize_discovery_request(store, operation, connection, *, lock):
    params = operation['params']
    typed_route_markers = {
        "verified_route_intent_id",
        "verified_route_intent_fingerprint",
    }
    if any(key in params for key in typed_route_markers):
        try:
            from services.company_discovery.verified_route_intents import (
                authorize_verified_route_discovery_intent,
            )
            if (params.get("trigger_reason") != "NEW_ATS_TENANT"
                    or params.get("verified_route_intent_id") != params.get("discovery_request_id")):
                raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
            return authorize_verified_route_discovery_intent(
                store, operation, connection, lock=lock,
            )
        except ValueError as error:
            raise PublicFetchError(str(error)) from None
    try:
        initial = connection.execute(select(m.company_discovery_requests).where(
            m.company_discovery_requests.c.id == params['discovery_request_id'])).mappings().one_or_none()
        if initial is None:
            raise ValueError('DISCOVERY_AUTHORIZATION_CHANGED')
        if lock:
            lock_company_ingestion(connection, [initial['company_id']])
        if initial['authorization'] in {'VERIFIED_DOMAIN', 'USER_CONFIRMED_DOMAIN',
                                       'ATS_JOB_LINK_CANDIDATE', 'ATS_JOB_LINK_VERIFIED'}:
            host = normalize_domain(initial['selected_website'])
            _domain_evidence_rows(connection, host, lock=lock)
            if initial['authorization'] == 'USER_CONFIRMED_DOMAIN':
                if lock:
                    lock_company_source_hosts(connection, [host])
                _lock_source_owners_for_domain(connection, host, initial['company_id'],
                    request_source_id=initial['company_source_id'], lock=lock)
            else:
                _lock_source_rows(connection, initial, lock=lock)
        else:
            _lock_source_rows(connection, initial, lock=lock)
        request_query = select(m.company_discovery_requests).where(
            m.company_discovery_requests.c.id == params['discovery_request_id'])
        if lock:
            request_query = request_query.with_for_update()
        row = connection.execute(request_query).mappings().one_or_none()
        fixture_native = (row is not None and _fixture(connection)
            and params.get('fixture_native_acquisition') == FIXTURE_NATIVE_ACQUISITION
            and operation['kind'] == 'COMPANY_DISCOVER' and params.get('fetch_mode') == 'PUBLIC_HTTPS'
            and not params.get('monitoring_source_id')
            and row['authorization'] in {'ATS_JOB_LINK_CANDIDATE', 'ATS_JOB_LINK_VERIFIED'}
            and row['profile_id'] == params.get('profile_id')
            and row['profile_version'] == params.get('profile_version'))
        fixture_bootstrap = (row is not None and _fixture(connection)
            and type(params.get('aggregator_bootstrap_version')) is int
            and ((params['aggregator_bootstrap_version'] == 1
                  and params.get('fixture_aggregator_bootstrap') == FIXTURE_AGGREGATOR_BOOTSTRAP)
                 or (params['aggregator_bootstrap_version'] == 2
                     and params.get('fixture_aggregator_bootstrap') == 'fixture-aggregator-bootstrap-v2'))
            and row['authorization'] in {AGGREGATOR_BOOTSTRAP_PENDING, AGGREGATOR_BOOTSTRAP_VERIFIED})
        mode_authorized = ((_personal(connection) and 'fixture_native_acquisition' not in params
            and 'fixture_aggregator_bootstrap' not in params) or fixture_native or fixture_bootstrap)
        if (not mode_authorized or row is None
                or row['company_id'] != initial['company_id']
                or row['company_source_id'] != initial['company_source_id']
                or row['profile_id'] != params.get('profile_id')
                or row['profile_version'] != params.get('profile_version')
                or row['state'] != 'QUEUED'
                or row['revision'] != params.get('discovery_request_revision') or row['operation_id'] != operation['id']
                or row['selected_website'] != params.get('candidate', {}).get('company_website')):
            raise ValueError('DISCOVERY_AUTHORIZATION_CHANGED')
        _source(connection, row)
        if row['authorization'] not in {AGGREGATOR_BOOTSTRAP_PENDING, AGGREGATOR_BOOTSTRAP_VERIFIED}:
            _website(row['selected_website'])
        aggregator_bootstrap = None
        if row['authorization'] in {AGGREGATOR_BOOTSTRAP_PENDING, AGGREGATOR_BOOTSTRAP_VERIFIED}:
            aggregator_bootstrap = _current_aggregator_bootstrap(
                connection, operation, row, fixture=_fixture(connection), lock=lock)
        native_authorization = row['authorization'] in {'ATS_JOB_LINK_CANDIDATE', 'ATS_JOB_LINK_VERIFIED'}
        native_proof = None
        if native_authorization:
            from services.company_discovery.domain_acquisition import native_job_link
            native_proof = (_fixture_native_proof(connection, row) if fixture_native else native_job_link(connection, row))
            if (not native_proof or native_proof != params.get('native_job_link')
                    or not row['domain_evidence'] or native_proof != row['domain_evidence'][0]
                    or native_proof['website'] != row['selected_website']):
                raise ValueError('DISCOVERY_SOURCE_CHANGED')
            if row['authorization'] == 'ATS_JOB_LINK_VERIFIED':
                website, evidence = _origin(connection, row['company_id'])
                if (normalize_domain(website) != normalize_domain(row['selected_website'])
                        or evidence != row['domain_evidence'][1:]):
                    raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        if row['authorization'] == 'VERIFIED_DOMAIN':
            website, evidence = _origin(connection, row['company_id'])
            if website != row['selected_website'] or evidence != row['domain_evidence']:
                raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        elif row['authorization'] == 'USER_CONFIRMED_DOMAIN':
            evidence = _user_confirmation_proof(connection, row, lock=lock)
            if evidence is None or evidence != row['domain_evidence']:
                raise ValueError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        elif (row['authorization'] != 'USER_CANDIDATE' and not native_authorization
                and aggregator_bootstrap is None):
            raise ValueError('DISCOVERY_AUTHORIZATION_REQUIRED')
        if (row['authorization'] == 'USER_CONFIRMED_DOMAIN' or native_authorization
                or aggregator_bootstrap is not None):
            resolved = {'company_id': row['company_id']}
        else:
            resolved = resolve_public_company(None, params['candidate'], connection=connection)
        if resolved['company_id'] != operation['entity_id']:
            raise ValueError('DISCOVERY_COMPANY_IDENTITY_CHANGED')
        result = {'company_id': row['company_id'], 'authorization': row['authorization']}
        if row['authorization'] == 'VERIFIED_DOMAIN' and lock:
            # Only expose the exact lineage carried by the locked, validated
            # request/operation pair to the enrollment transaction.
            result.update(request_id=row['id'], operation_id=row['operation_id'])
        if native_authorization:
            result.update(request_id=row['id'], native_job_link=native_proof)
        if aggregator_bootstrap is not None:
            result.update(request_id=row['id'], operation_id=row['operation_id'],
                aggregator_bootstrap_pending=aggregator_bootstrap['pending'],
                aggregator_bootstrap_receipt=aggregator_bootstrap.get('bootstrap_receipt'),
                aggregator_bootstrap_envelope=aggregator_bootstrap.get('bootstrap_envelope'),
                aggregator_bootstrap_domain=aggregator_bootstrap.get('domain_context'))
        if row['authorization'] == 'USER_CONFIRMED_DOMAIN':
            result['source_authorization'] = _source_authorization(row)
        return result
    except ValueError as error:
        raise PublicFetchError(str(error)) from None


def load_aggregator_bootstrap_context(store, operation):
    """Rehydrate the authorized candidate and policy inputs for the bounded worker resolver."""
    from services.company_discovery.aggregator_bootstrap import (
        normalized_projection, source_policy_projection,
    )

    authorization = authorize_discovery_request(store, operation)
    if authorization['authorization'] not in {
            AGGREGATOR_BOOTSTRAP_PENDING, AGGREGATOR_BOOTSTRAP_VERIFIED}:
        raise PublicFetchError('DISCOVERY_AUTHORIZATION_REQUIRED')
    request_id = operation['params']['discovery_request_id']
    with store.engine.connect() as connection:
        request = connection.execute(select(m.company_discovery_requests).where(
            m.company_discovery_requests.c.id == request_id)).mappings().one_or_none()
        if request is None:
            raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
        source = _source(connection, request)
        collector = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source['collector_source_id'])).mappings().one_or_none()
        candidate = connection.execute(select(
            m.posting_value_candidates,
            m.posting_snapshots.c.raw.label('snapshot_raw'),
            m.posting_snapshots.c.sha256.label('snapshot_sha256'),
        ).select_from(m.posting_value_candidates)
            .join(m.posting_snapshots, m.posting_snapshots.c.id == m.posting_value_candidates.c.posting_snapshot_id)
            .where(m.posting_value_candidates.c.id == request['candidate_id'])).mappings().one_or_none()
        profile = Store._profile_on(connection, request['profile_id'])
        if collector is None or candidate is None or profile is None:
            raise PublicFetchError('DISCOVERY_SOURCE_CHANGED')
        normalized = dict(candidate['normalized'])
        normalized['application_url'] = candidate['application_url']
        projection = normalized_projection(normalized)
        pending = authorization['aggregator_bootstrap_pending']
        if (candidate['snapshot_sha256'] != pending['binding']['raw_sha256']
                or projection.get('requisition') != pending['binding']['selected_requisition']):
            raise PublicFetchError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
        return {
            'authorization': authorization['authorization'],
            'pending_intent': pending,
            'pending_sha256': pending['sha256'],
            'hint': dict(pending['hint']),
            'raw': dict(candidate['snapshot_raw']),
            'normalized': normalized,
            'source_snapshot': {key: source[key] for key in SOURCE_FIELDS},
            'source_policy': source_policy_projection(collector),
            'profile_snapshot': profile,
            'receipt': authorization.get('aggregator_bootstrap_receipt'),
        }


def persist_aggregator_bootstrap_proof(store, operation, receipt):
    """Persist resolver output only after revalidating its pending database bindings."""
    with store.engine.begin() as connection:
        if connection.dialect.name == 'sqlite':
            connection.exec_driver_sql('BEGIN IMMEDIATE')
        authorization = authorize_discovery_request(store, operation, connection=connection)
        if authorization['authorization'] == AGGREGATOR_BOOTSTRAP_VERIFIED:
            current = authorization.get('aggregator_bootstrap_receipt')
            if not current or current.get('sha256') != (receipt or {}).get('sha256'):
                raise PublicFetchError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
        elif authorization['authorization'] == AGGREGATOR_BOOTSTRAP_PENDING:
            request = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == operation['params']['discovery_request_id'])
                .with_for_update()).mappings().one_or_none()
            if request is None:
                raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
            intent = authorization['aggregator_bootstrap_pending']
            envelope = _aggregator_bootstrap_receipt(connection, request, intent, receipt)
            if envelope is None:
                raise PublicFetchError('DISCOVERY_BOOTSTRAP_PROOF_CHANGED')
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request['id']).values(
                    authorization=AGGREGATOR_BOOTSTRAP_VERIFIED,
                    domain_evidence=[intent, envelope]))
            _audit(connection, request, 'COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED',
                candidate_id=request['candidate_id'],
                source_snapshot_sha256=intent['binding']['source_snapshot_sha256'],
                source_policy_sha256=intent['binding']['source_policy_sha256'],
                raw_sha256=intent['binding']['raw_sha256'],
                normalized_sha256=intent['binding']['normalized_sha256'],
                receipt_sha256=envelope['sha256'],
                provider='greenhouse', tenant=receipt['native']['tenant'],
                native_job_id=receipt['native']['job_id'],
                **({'verification_policy_sha256': intent['binding']['verification_policy_sha256']}
                   if intent['version'] == 2 else {}))
        else:
            raise PublicFetchError('DISCOVERY_AUTHORIZATION_REQUIRED')
    return authorize_discovery_request(store, operation)
