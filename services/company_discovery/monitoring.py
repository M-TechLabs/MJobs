"""Durable schedules for exact, reviewed public employer feeds."""
from collections.abc import Mapping
import hashlib
import json
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from time import monotonic as _monotonic_clock
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.automation.global_switches import company_discovery_profile_enabled
from services.company_discovery.monitoring_policy import MonitoringPolicy, next_due
from services.company_discovery.source_learning import source_schedule_learning
from services.company_discovery.domains import VERIFIED_METHODS
from services.company_discovery.endpoints import (
    _external_documentation_url_reason,
    documented_feed_admission, machine_readable_job_endpoints, parse_public_job_feed,
    parse_structured_html_jobs,
)
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError, HTTPStatusError
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.requests import _website
from services.company_discovery.sources import _url
from services.discovery.pause import COMPANY_PAUSED_CODE, is_company_paused
from services.discovery.source_timing import monotonic_elapsed_ms as _monotonic_elapsed_ms
from services.discovery.sources.contract import (
    REQUIREMENT_COLLECTION_PRECEDENCE, collection_precedence_order,
)
from services.discovery.sources.errors import SourceError
from workers.dispatch import enqueue_operation
from workers.operations import OperationCancelled, timeout
from services.ats_detection.board_links import BOARD_TENANT_PARSERS
from services.company_discovery.ats_provider_contracts import PUBLIC_ATS_PROVIDER_REGISTRY
from services.ats_detection.detector import (
    KNOWN_ATS_PROVIDERS, detect_ats, fetched_url_advisory,
)
from services.ats_detection.observations import (
    ROLE_CAREER_PAGE, ROLE_JOB_FEED_ENDPOINT, ROLE_REFRESH_JOB_FEED,
    endpoint_url_provider, produce_endpoint_observation, produce_verify_observation,
    validate_endpoint_observation, validate_verify_observation,
)


FIELDS = ('company_id', 'provider', 'tenant', 'endpoint', 'career_url', 'collection_strategy', 'collector_source_id')
ACTIVE = {'QUEUED', 'RUNNING'}
MAX_RETRYABLE_SOURCE_FAILURES = 3
_BOARD_PROVIDERS = frozenset(PUBLIC_ATS_PROVIDER_REGISTRY.contracts)
_BOARD_STRUCTURAL_CODES = frozenset({
    'MONITOR_ATS_PROVIDER_CHANGED', 'MONITOR_ATS_TENANT_CHANGED',
    'MONITOR_ATS_PARSER_CHANGED', 'MONITOR_FEED_CHANGED',
})


def _snapshot(source):
    return {key: source[key] for key in FIELDS}


def source_version(source):
    return hashlib.sha256(json.dumps(_snapshot(source), sort_keys=True).encode()).hexdigest()


def _verify_fetch_timeout():
    operation_timeout = timeout()
    if operation_timeout is None:
        return 90
    return max(1.0, min(90.0, operation_timeout - 5.0))


def _board_tenant(provider, tenant):
    if provider == 'greenhouse':
        from services.discovery.sources.greenhouse import tenant_identifier
        return tenant_identifier(tenant)
    if provider == 'lever':
        from services.discovery.sources.lever import tenant_identity
        return tenant_identity(tenant)
    if provider == 'recruitee':
        from services.discovery.sources.recruitee import tenant_identity
        return tenant_identity(tenant)
    if provider == 'workable':
        from services.discovery.sources.workable import tenant_identifier
        return tenant_identifier(tenant)
    if provider == 'smartrecruiters':
        from services.discovery.sources.smartrecruiters import tenant_identifier
        return tenant_identifier(tenant)
    raise ValueError('MONITOR_SOURCE_UNSUPPORTED')


def _board_endpoint(provider, tenant):
    from services.company_discovery.ats_provider_contracts import public_ats_provider_contract
    from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
    contract = public_ats_provider_contract(provider)
    if contract is None:
        raise ValueError('MONITOR_SOURCE_UNSUPPORTED')
    return contract.build_endpoint(tenant, DEFAULT_SOURCE_ADAPTER_REGISTRY)


def _board_source_parts(source):
    """Recognize an enrolled supported ATS board bound to a canonical API endpoint."""
    try:
        provider = source['provider']
        strategy = source['collection_strategy']
        tenant = source['tenant']
        endpoint = source['endpoint']
        career_url = source['career_url']
        collector_source_id = source['collector_source_id']
    except (KeyError, IndexError, TypeError):
        return None
    if (provider not in _BOARD_PROVIDERS or strategy != 'API'
            or not isinstance(collector_source_id, str) or not collector_source_id
            or not isinstance(career_url, str) or not career_url
            or not isinstance(tenant, str) or not isinstance(endpoint, str)):
        return None
    try:
        canonical = _board_tenant(provider, tenant)
        expected = _board_endpoint(provider, canonical)
    except (ValueError, TypeError, KeyError):
        return None
    if canonical != tenant or expected != endpoint:
        return None
    return provider, tenant, expected


def _is_board_source(source):
    return _board_source_parts(source) is not None


def _supported_feed_source(source):
    try:
        return (not source['collector_source_id'] and source['tenant'] == source['company_id']
                and (source['provider'], source['collection_strategy']) in {
                    ('rss', 'RSS'), ('json_feed', 'PUBLIC_JSON'), ('structured_html', 'PUBLIC_HTML')}
                and (source['provider'] != 'structured_html' or source['endpoint'] == source['career_url']))
    except (KeyError, IndexError, TypeError):
        return False


def supported_source(source):
    return _supported_feed_source(source) or _is_board_source(source)


def _instant(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('MONITOR_TIME_INVALID')
    return result.astimezone(timezone.utc)


def _begin(connection):
    if connection.dialect.name == 'sqlite':
        connection.exec_driver_sql('BEGIN IMMEDIATE')


def _personal(connection):
    if connection.execute(select(m.workspace_identity.c.operation_mode).where(
            m.workspace_identity.c.id == 'workspace')).scalar_one_or_none() != 'PERSONAL':
        raise ValueError('MONITOR_PERSONAL_WORKSPACE_REQUIRED')


def _source(connection, source_id, lock=False):
    query = select(m.company_sources).where(m.company_sources.c.id == source_id)
    row = connection.execute(query.with_for_update() if lock else query).mappings().one_or_none()
    if row is None:
        raise ValueError('COMPANY_SOURCE_NOT_FOUND')
    return dict(row)


def _monitor(connection, source_id, lock=False):
    query = select(m.company_source_monitoring).where(m.company_source_monitoring.c.source_id == source_id)
    row = connection.execute(query.with_for_update() if lock else query).mappings().one_or_none()
    return dict(row) if row else None


def _board_authority(connection, source, authorization, expected_proof=None):
    """Revalidate an enrolled board binding and its employer identity authority."""
    provider, tenant, _ = _board_source_parts(source)
    collector = connection.execute(select(m.job_sources).where(
        m.job_sources.c.id == source['collector_source_id'])).mappings().one_or_none()
    if (collector is None or not collector['enabled']
            or collector['provider'] != provider or collector['tenant'] != tenant
            or collector['strategy'] != 'API'):
        raise ValueError('MONITOR_SOURCE_UNSUPPORTED')
    try:
        website = _website(source['career_url'])
        parsed = urlsplit(website)
    except (ValueError, TypeError):
        raise ValueError('MONITOR_ORIGIN_INVALID') from None
    if parsed.scheme.casefold() != 'https' or not parsed.hostname:
        raise ValueError('MONITOR_ORIGIN_INVALID')
    proof = []
    if source['identity_authorization'] is not None:
        from services.company_discovery.requests import authorize_confirmed_source
        try:
            resolved = authorize_confirmed_source(connection, source, lock=False)
        except (ValueError, PublicFetchError):
            raise ValueError('MONITOR_COMPANY_IDENTITY_CHANGED') from None
        if resolved.get('company_id') != source['company_id']:
            raise ValueError('MONITOR_COMPANY_IDENTITY_CHANGED')
    else:
        resolved = resolve_public_company(None, {'company_name': 'Stored employer',
            'company_website': website}, connection=connection)
        if resolved['company_id'] != source['company_id']:
            raise ValueError('MONITOR_COMPANY_IDENTITY_CHANGED')
        if 'VERIFIED_DOMAIN_MATCH' not in resolved['evidence']:
            raise ValueError('MONITOR_DOMAIN_AUTHORIZATION_CHANGED')
        for row in connection.execute(select(m.company_domains).where(
                m.company_domains.c.company_id == source['company_id'],
                m.company_domains.c.domain == parsed.hostname,
                m.company_domains.c.verified.is_(True)).order_by(m.company_domains.c.id)).mappings():
            if row['verification_method'] in VERIFIED_METHODS and row['evidence']:
                value = {key: row[key] for key in ('id', 'company_id', 'domain', 'verification_method', 'evidence')}
                proof.append(hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest())
        if not proof:
            raise ValueError('MONITOR_DOMAIN_AUTHORIZATION_CHANGED')
    if authorization == 'VERIFIED_DOMAIN' and not proof:
        raise ValueError('MONITOR_DOMAIN_AUTHORIZATION_CHANGED')
    if authorization not in {'VERIFIED_DOMAIN', 'USER_REVIEWED'}:
        raise ValueError('MONITOR_AUTHORIZATION_REQUIRED')
    if expected_proof is not None and proof != expected_proof:
        raise ValueError('MONITOR_DOMAIN_AUTHORIZATION_CHANGED')
    return proof


def _authority(connection, source, authorization, expected_proof=None):
    _personal(connection)
    if not source['enabled']:
        raise ValueError('MONITOR_SOURCE_DISABLED')
    if not supported_source(source):
        raise ValueError('MONITOR_SOURCE_UNSUPPORTED')
    if _is_board_source(source):
        return _board_authority(connection, source, authorization, expected_proof)
    try:
        website = _website(source['career_url'])
        endpoint = _website(source['endpoint'])
    except (ValueError, TypeError):
        raise ValueError('MONITOR_ORIGIN_INVALID') from None
    career, feed = urlsplit(website), urlsplit(endpoint)
    if (career.scheme, career.hostname, career.port or 443) != (feed.scheme, feed.hostname, feed.port or 443):
        raise ValueError('MONITOR_ORIGIN_CHANGED')
    resolved = resolve_public_company(None, {'company_name': 'Stored employer', 'company_website': website}, connection=connection)
    if resolved['company_id'] != source['company_id']:
        raise ValueError('MONITOR_COMPANY_IDENTITY_CHANGED')
    verified = 'VERIFIED_DOMAIN_MATCH' in resolved['evidence']
    proof = []
    if verified:
        for row in connection.execute(select(m.company_domains).where(
                m.company_domains.c.company_id == source['company_id'],
                m.company_domains.c.domain == career.hostname, m.company_domains.c.verified.is_(True))
                .order_by(m.company_domains.c.id)).mappings():
            if row['verification_method'] in VERIFIED_METHODS and row['evidence']:
                value = {key: row[key] for key in ('id', 'company_id', 'domain', 'verification_method', 'evidence')}
                proof.append(hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest())
    if authorization == 'VERIFIED_DOMAIN' and (not proof or expected_proof is not None and proof != expected_proof):
        raise ValueError('MONITOR_DOMAIN_AUTHORIZATION_CHANGED')
    if authorization not in {'VERIFIED_DOMAIN', 'USER_REVIEWED'}:
        raise ValueError('MONITOR_AUTHORIZATION_REQUIRED')
    return proof


def _profiles(connection):
    # A board-specific search is not permission to query unrelated employer sources.
    return sorted({row['profile_id'] for row in connection.execute(select(m.search_profiles).where(
        m.search_profiles.c.enabled.is_(True))).mappings() if not row['source_ids']})


def company_discovery_profile_on(store, connection, profile_id):
    """Fail closed: a missing profile or an OFF Company Discovery switch skips scheduling."""
    if not isinstance(profile_id, str) or not profile_id:
        return False
    try:
        profile = store.profile(profile_id, connection=connection)
    except NoResultFound:
        return False
    return company_discovery_profile_enabled(profile)


def _active(connection, operation_id):
    return bool(operation_id and connection.execute(select(m.operations.c.state).where(
        m.operations.c.id == operation_id)).scalar_one_or_none() in ACTIVE)


def _create(connection, source, authorization, proof, interval, timestamp, policy=None):
    due = _instant(source['last_success']) + timedelta(seconds=interval) if source['last_success'] else _instant(timestamp)
    row = dict(id=source['id'], source_id=source['id'], source_snapshot=_snapshot(source),
        authorization=authorization, domain_evidence=proof, revision=1, enabled=True, poll_interval=interval,
        status='IDLE', next_due=due.isoformat(), failure_count=0, created_at=timestamp, updated_at=timestamp)
    row.update((policy or MonitoringPolicy()).as_dict())
    row['next_due'] = next_due(row, due, interval=0).isoformat()
    upsert(connection, m.company_source_monitoring, row)
    return _monitor(connection, source['id'], lock=True)


def configure_monitoring(store, source_id, expected_source_version, revision, poll_interval, **policy_values):
    if type(poll_interval) is not int or not 300 <= poll_interval <= 604800:
        raise ValueError('MONITOR_INTERVAL_INVALID')
    with store.engine.begin() as c:
        _begin(c)
        source = _source(c, source_id, lock=True)
        if source_version(source) != expected_source_version:
            raise ValueError('MONITOR_SOURCE_VERSION_CONFLICT')
        current = _monitor(c, source_id, lock=True)
        if type(revision) is not int or revision != (current['revision'] if current else 0):
            raise ValueError('MONITOR_REVISION_CONFLICT')
        if current and (_active(c, current['operation_id']) or _active(c, current['rediscovery_operation_id'])):
            raise ValueError('MONITOR_ACTIVE_OPERATION')
        policy = MonitoringPolicy(**{**MonitoringPolicy.from_row(current or {}).as_dict(), **policy_values})
        proof = _authority(c, source, 'USER_REVIEWED')
        authorization = 'VERIFIED_DOMAIN' if proof else 'USER_REVIEWED'
        stamp = now()
        if current:
            c.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == current['id'])
                .values(source_snapshot=_snapshot(source), authorization=authorization, domain_evidence=proof,
                    revision=revision + 1, enabled=True, poll_interval=poll_interval, status='IDLE',
                    next_due=max(_instant(current['next_due']) if current['next_due'] else _instant(stamp),
                                 _instant(stamp)).isoformat(), last_error=None, failure_count=0,
                    **policy.as_dict(), updated_at=stamp))
        else:
            _create(c, source, authorization, proof, poll_interval, stamp, policy)
        store._audit(c, source_id, 'COMPANY_SOURCE_MONITORING_REVIEWED', dict(company_source_id=source_id,
            source_version=expected_source_version, authorization=authorization, poll_interval=poll_interval,
            monitoring_policy=policy.as_dict()))
        return _monitor(c, source_id)


def _proposal_digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
        separators=(',', ':')).encode('utf-8')).hexdigest()


def _monitor_origin(value):
    try:
        parsed = urlsplit(str(value or ''))
        if parsed.scheme.casefold() not in {'http', 'https'} or not parsed.hostname:
            return None
        scheme = parsed.scheme.casefold()
        port = parsed.port or (443 if scheme == 'https' else 80)
        return scheme, parsed.hostname.casefold().rstrip('.'), port
    except ValueError:
        return None


def _insert_replacement_source(connection, proposal):
    """Insert the reviewed replacement identity without updating a colliding row."""
    company_id = proposal.get('proposed_company_id')
    provider = proposal.get('provider')
    tenant = proposal.get('tenant')
    career_url = proposal.get('careers_url')
    endpoint = proposal.get('validated_feed_final_url')
    if (not all(isinstance(value, str) and value for value in
                (company_id, provider, tenant, career_url, endpoint))
            or provider != 'json_feed' or tenant != company_id
            or proposal.get('proposed_collection_strategy') != 'PUBLIC_JSON'
            or proposal.get('validated_feed_content_type') not in
                {'application/feed+json', 'application/json'}
            or not isinstance(proposal.get('validated_feed_sha256'), str)
            or len(proposal['validated_feed_sha256']) != 64
            or any(ch not in '0123456789abcdef' for ch in proposal['validated_feed_sha256'].casefold())):
        raise ValueError('MONITOR_REPLACEMENT_EVIDENCE_INVALID')
    try:
        career_url, endpoint = _url(career_url, 'CAREER_URL'), _url(endpoint, 'ENDPOINT')
    except (TypeError, ValueError):
        raise ValueError('MONITOR_REPLACEMENT_EVIDENCE_INVALID') from None
    expected_origin = _monitor_origin(proposal.get('verified_origin'))
    if (_monitor_origin(career_url) != _monitor_origin(endpoint)
            or _monitor_origin(career_url) != expected_origin):
        raise ValueError('MONITOR_REPLACEMENT_ORIGIN_INVALID')
    source_id = identity(company_id, provider, tenant, career_url)
    existing = connection.execute(select(m.company_sources).where(
        (m.company_sources.c.id == source_id) | (
            (m.company_sources.c.company_id == company_id)
            & (m.company_sources.c.provider == provider)
            & (m.company_sources.c.tenant == tenant)
            & (m.company_sources.c.career_url == career_url)
        ))).mappings().one_or_none()
    if existing is not None:
        raise ValueError('MONITOR_REPLACEMENT_SOURCE_CONFLICT')
    # INSERT only: unlike the ordinary discovery upsert this cannot rewrite a
    # watch, confidence, enabled flag, validation time, or existing source history.
    connection.execute(m.company_sources.insert().values(
        id=source_id, company_id=company_id, provider=provider, tenant=tenant,
        endpoint=endpoint, discovered_automatically=True, origin='AUTO_DISCOVERED',
        ats_tenant_id=None, career_url=career_url, search_url=None, feed_url=None,
        public_api_url=endpoint, collection_strategy='PUBLIC_JSON', confidence=0.88,
        enabled=False, priority='NORMAL', last_validation=None, last_success=None,
        collector_source_id=None,
    ))
    return dict(connection.execute(select(m.company_sources).where(
        m.company_sources.c.id == source_id).with_for_update()).mappings().one())


_JSON_MIGRATION_TRANSITIONS = frozenset({
    (('rss', 'RSS'), ('json_feed', 'PUBLIC_JSON')),
    (('structured_html', 'PUBLIC_HTML'), ('json_feed', 'PUBLIC_JSON')),
})


def _json_migration_transition_allowed(previous_provider, previous_strategy,
                                       provider, strategy):
    """Share exact predecessor/successor eligibility across discovery and approval."""
    return ((previous_provider, previous_strategy), (provider, strategy)) in _JSON_MIGRATION_TRANSITIONS


def approve_source_migration(store, proposal_id, proposal_digest, *, expected_source_id,
                             expected_source_version, monitoring_revision,
                             operation_id, operation_attempt, approved, profile_id=None,
                             profile_version=None):
    """Apply one explicit local approval of a verified same-origin feed change.

    This is an internal operator action, not an HTTP authorization primitive.
    It performs no fetch; the only admissible feed URL and proof come from the
    immutable rediscovery audit receipt created after bounded validation.
    """
    if approved is not True:
        raise ValueError('MONITOR_REPLACEMENT_APPROVAL_REQUIRED')
    if (type(monitoring_revision) is not int or type(operation_attempt) is not int
            or not isinstance(proposal_id, str) or not isinstance(proposal_digest, str)):
        raise ValueError('MONITOR_REPLACEMENT_RECEIPT_INVALID')
    with store.engine.begin() as c:
        _begin(c)
        _personal(c)
        receipt = c.execute(select(m.audit).where(
            m.audit.c.id == proposal_id,
            m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_REVIEW'
        )).mappings().one_or_none()
        if (receipt is None or receipt['entity_id'] != expected_source_id
                or _proposal_digest(receipt['payload']) != proposal_digest):
            raise ValueError('MONITOR_REPLACEMENT_RECEIPT_INVALID')
        proposal = dict(receipt['payload'])
        if (proposal.get('proposal_version') != 1 or proposal.get('proposal_state') != 'PENDING'
                or proposal.get('consent_ready') is not True
                or proposal.get('company_source_id') != expected_source_id
                or proposal.get('monitoring_operation_id') != operation_id
                or proposal.get('monitoring_revision') != monitoring_revision
                or proposal.get('monitoring_operation_attempt') != operation_attempt):
            raise ValueError('MONITOR_REPLACEMENT_PROPOSAL_STALE')
        old_host = urlsplit(str(proposal.get('verified_origin') or '')).hostname
        if not old_host:
            raise ValueError('MONITOR_REPLACEMENT_ORIGIN_INVALID')
        from services.company_discovery.domains import lock_domain_evidence
        lock_domain_evidence(c, old_host)
        replacement_id = identity(proposal['proposed_company_id'], proposal['provider'],
                                  proposal['tenant'], proposal['careers_url'])
        locked_sources = {row['id']: dict(row) for row in c.execute(
            select(m.company_sources).where(
                (m.company_sources.c.id.in_(sorted({expected_source_id, replacement_id})))
                | ((m.company_sources.c.company_id == proposal['proposed_company_id'])
                   & (m.company_sources.c.provider == proposal['provider'])
                   & (m.company_sources.c.tenant == proposal['tenant'])
                   & (m.company_sources.c.career_url == proposal['careers_url']))
            )
            .order_by(m.company_sources.c.id).with_for_update()).mappings()}
        old = locked_sources.get(expected_source_id)
        if old is None:
            raise ValueError('COMPANY_SOURCE_NOT_FOUND')
        replacement_conflict = any(source_id != expected_source_id
                                   for source_id in locked_sources)
        locked_monitors = {row['source_id']: dict(row) for row in c.execute(
            select(m.company_source_monitoring).where(m.company_source_monitoring.c.source_id.in_(
                sorted({expected_source_id, replacement_id})))
            .order_by(m.company_source_monitoring.c.source_id).with_for_update()).mappings()}
        old_monitor = locked_monitors.get(expected_source_id)
        op = c.execute(select(m.operations).where(m.operations.c.id == operation_id)
                        .with_for_update()).mappings().one_or_none()
        if (op is None or op['attempt_count'] != operation_attempt
                or op['kind'] != 'COMPANY_DISCOVER'
                or op['entity_id'] != old['company_id']
                or op['params'].get('monitoring_source_id') != expected_source_id
                or op['params'].get('monitoring_revision') != monitoring_revision
                or op['state'] != 'BLOCKED'
                or op.get('error') != 'COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED'):
            raise ValueError('MONITOR_REPLACEMENT_OPERATION_STALE')
        if c.execute(select(m.audit.c.id).where(
                m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_APPROVED',
                m.audit.c.payload['proposal_id'].as_string() == proposal_id)).first():
            raise ValueError('MONITOR_REPLACEMENT_ALREADY_APPLIED')
        if replacement_conflict:
            raise ValueError('MONITOR_REPLACEMENT_SOURCE_CONFLICT')
        if (old_monitor is None or old_monitor['revision'] != monitoring_revision
                or old_monitor['rediscovery_operation_id'] != operation_id
                or old_monitor['enabled'] is not True
                or source_version(old) != expected_source_version
                or proposal.get('source_version') != expected_source_version):
            raise ValueError('MONITOR_REPLACEMENT_SOURCE_STALE')
        if (not _json_migration_transition_allowed(
                    old['provider'], old['collection_strategy'],
                    proposal.get('provider'), proposal.get('proposed_collection_strategy'))
                or proposal.get('previous_collection_strategy') != old['collection_strategy']
                or proposal.get('previous_provider') != old['provider']
                or proposal.get('previous_company_id') != old['company_id']
                or proposal.get('previous_tenant') != old['tenant']
                or proposal.get('previous_endpoint') != old['endpoint']
                or proposal.get('verified_company_id') != old['company_id']
                or proposal.get('verified_tenant') != old['tenant']
                or proposal.get('proposed_company_id') != old['company_id']
                or proposal.get('tenant') != old['tenant']
                or proposal.get('verified_domain_match') is not True
                or proposal.get('identity_authorization') != 'VERIFIED_DOMAIN_MATCH'
                or proposal.get('resolution_evidence') != ['VERIFIED_DOMAIN_MATCH']
                or proposal.get('careers_url') != old['career_url']):
            raise ValueError('MONITOR_REPLACEMENT_IDENTITY_INVALID')
        if profile_id is not None:
            profile = c.execute(select(m.profiles).where(m.profiles.c.id == profile_id)
                                 .with_for_update()).mappings().one_or_none()
            if profile is None or profile['version'] != profile_version:
                raise ValueError('MONITOR_REPLACEMENT_PROFILE_STALE')
        proof = _authority(c, old, old_monitor['authorization'], old_monitor['domain_evidence'])
        if not proof:
            raise ValueError('MONITOR_REPLACEMENT_DOMAIN_UNVERIFIED')
        replacement = _insert_replacement_source(c, proposal)
        if source_version(replacement) == source_version(old):
            raise ValueError('MONITOR_REPLACEMENT_IDENTITY_NOT_DISTINCT')
        stamp = now()
        policy = {key: old_monitor[key] for key in (
            'authorization', 'domain_evidence', 'poll_interval', 'request_timeout',
            'rate_limit', 'concurrency', 'jitter_seconds', 'request_not_before')}
        replacement_monitor = dict(
            id=replacement['id'], source_id=replacement['id'], source_snapshot=_snapshot(replacement),
            authorization=policy['authorization'], domain_evidence=policy['domain_evidence'],
            revision=1, enabled=True, poll_interval=policy['poll_interval'],
            request_timeout=policy['request_timeout'], rate_limit=policy['rate_limit'],
            concurrency=policy['concurrency'], jitter_seconds=policy['jitter_seconds'],
            request_not_before=policy['request_not_before'], status='IDLE', last_attempt=None,
            next_due=now(), last_error=None, failure_count=0, operation_id=None,
            rediscovery_operation_id=None, completed_operation_id=None,
            created_at=stamp, updated_at=stamp)
        upsert(c, m.company_source_monitoring, replacement_monitor)
        c.execute(update(m.company_sources).where(m.company_sources.c.id == replacement['id'])
                  .values(enabled=True, last_validation=stamp))
        c.execute(update(m.company_source_monitoring).where(
            m.company_source_monitoring.c.id == old_monitor['id']).values(
                enabled=False, revision=old_monitor['revision'] + 1, status='BLOCKED',
                last_error='MONITOR_SOURCE_REPLACED', updated_at=stamp))
        c.execute(update(m.company_sources).where(m.company_sources.c.id == old['id'])
                  .values(enabled=False))
        store._audit(c, old['id'], 'COMPANY_SOURCE_MIGRATION_APPROVED', {
            'proposal_id': proposal_id, 'proposal_digest': proposal_digest,
            'company_source_id': old['id'], 'replacement_source_id': replacement['id'],
            'operation_id': operation_id, 'operation_attempt': operation_attempt,
            'profile_id': profile_id, 'profile_version': profile_version,
            'monitoring_revision': monitoring_revision, 'approved_at': stamp,
        })
        return dict(company_source_id=old['id'], replacement_source_id=replacement['id'],
                    monitoring_revision=1, approved=True)


def _validate(connection, source, monitor):
    if not monitor or not monitor['enabled']:
        raise ValueError('MONITOR_AUTHORIZATION_REQUIRED')
    if _snapshot(source) != monitor['source_snapshot']:
        raise ValueError('MONITOR_SOURCE_CHANGED')
    return _authority(connection, source, monitor['authorization'], monitor['domain_evidence'])


def _enqueue(connection, source, monitor, profiles, at, manual):
    params = dict(source_id=source['id'], monitoring_revision=monitor['revision'],
                  scheduled_for=monitor['next_due'], profile_ids=profiles, manual=manual,
                  predecessor_operation_id=monitor['operation_id'], monitoring_policy=MonitoringPolicy.from_row(monitor).as_dict())
    operation_id = enqueue_operation(None, 'COMPANY_SOURCE_REFRESH', source['id'], params, connection=connection)
    connection.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == monitor['id'])
        .values(status='SCHEDULED', operation_id=operation_id, updated_at=at.isoformat()))
    return dict(source_id=source['id'], operation_id=operation_id)


def _enqueue_rediscovery(connection, source, monitor, request_id, profile_id=None,
                         profile_ids=None):
    """Queue one identity-checked public rediscovery without replacing the reviewed source."""
    _validate(connection, source, monitor)
    candidate = dict(company_name='Stored employer', company_website=source['career_url'])
    params = dict(candidate=candidate, fetch_mode='PUBLIC_HTTPS', monitoring_source_id=source['id'],
        monitoring_revision=monitor['revision'], trigger_reason='KNOWN_SOURCE_BROKEN',
        request_id=request_id, profile_id=profile_id)
    if profile_ids is not None:
        params['profile_ids'] = sorted({
            profile_id for profile_id in profile_ids
            if isinstance(profile_id, str) and profile_id
        })
    if profile_id is not None:
        params['monitoring_snapshot'] = _snapshot(source)
        task_key = identity('manual-monitor-rediscovery-v1', source['id'], profile_id, request_id)
    else:
        task_key = None
    return enqueue_operation(None, 'COMPANY_DISCOVER', source['company_id'],
        params, connection=connection, task_key=task_key)


def queue_rediscovery(store, source_id, profile_id, expected_source_version,
                      monitoring_revision, request_id):
    """Queue a user-triggered retry bound to one saved monitored source."""
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
        raise ValueError('MONITOR_REDISCOVERY_REQUEST_INVALID')
    if not isinstance(profile_id, str) or not profile_id:
        raise ValueError('MONITOR_PROFILE_REQUIRED')
    receipt_id = identity('company-source-rediscovery-v1', source_id, profile_id, request_id)
    with store.engine.begin() as c:
        _begin(c)
        _personal(c)
        source = _source(c, source_id, lock=True)
        monitor = _monitor(c, source_id, lock=True)
        fingerprint = _proposal_digest({'source_id': source_id, 'profile_id': profile_id,
            'source_version': expected_source_version, 'monitoring_revision': monitoring_revision})
        receipt = c.execute(select(m.audit).where(m.audit.c.id == receipt_id)).mappings().one_or_none()
        if receipt is not None:
            if receipt['payload'].get('fingerprint') != fingerprint:
                raise ValueError('MONITOR_REDISCOVERY_REQUEST_CONFLICT')
            return dict(receipt['payload']['response'])
        if source_version(source) != expected_source_version:
            raise ValueError('MONITOR_SOURCE_VERSION_CONFLICT')
        if type(monitoring_revision) is not int or monitor is None or monitor['revision'] != monitoring_revision:
            raise ValueError('MONITOR_REVISION_CONFLICT')
        store.profile(profile_id, connection=c)
        associated = c.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action.in_(('COMPANY_DISCOVERED', 'COMPANY_SOURCE_ENROLLED')),
            m.audit.c.payload['company_id'].as_string() == source['company_id']).limit(1)).scalar_one_or_none()
        if not associated:
            raise ValueError('MONITOR_REDISCOVERY_SOURCE_OUT_OF_SCOPE')
        _validate(c, source, monitor)
        if is_company_paused(c, source['company_id']):
            raise ValueError(COMPANY_PAUSED_CODE)
        if _active(c, monitor['operation_id']) or _active(c, monitor['rediscovery_operation_id']):
            raise ValueError('MONITOR_ACTIVE_OPERATION')
        pending = c.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == source_id,
            m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_REVIEW',
            m.audit.c.payload['proposal_state'].as_string() == 'PENDING',
            m.audit.c.payload['monitoring_revision'].as_integer() == monitoring_revision,
        ).limit(1)).scalar_one_or_none()
        if pending:
            raise ValueError('MONITOR_MIGRATION_REVIEW_PENDING')
        at = datetime.now(timezone.utc)
        latest_receipt = c.execute(select(m.audit.c.timestamp).where(
            m.audit.c.entity_id == source_id,
            m.audit.c.action == 'COMPANY_SOURCE_REDISCOVERY_REQUEST').order_by(
                m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
        latest_operation = (c.execute(select(m.operations.c.updated_at).where(
            m.operations.c.id == monitor['rediscovery_operation_id'])).scalar_one_or_none()
            if monitor['rediscovery_operation_id'] else None)
        if ((monitor['last_attempt'] and _instant(monitor['last_attempt']) + timedelta(seconds=300) > at)
                or (latest_receipt and _instant(latest_receipt) + timedelta(seconds=300) > at)
                or (latest_operation and _instant(latest_operation) + timedelta(seconds=300) > at)):
            raise ValueError('MONITOR_COOLDOWN')
        op_id = _enqueue_rediscovery(c, source, monitor, request_id, profile_id=profile_id)
        stamp = now()
        c.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == source_id)
            .values(rediscovery_operation_id=op_id, updated_at=stamp))
        response = dict(source_id=source_id, operation_id=op_id, status='QUEUED', request_id=request_id)
        c.execute(m.audit.insert().values(id=receipt_id, entity_id=source_id,
            action='COMPANY_SOURCE_REDISCOVERY_REQUEST', payload={'fingerprint': fingerprint,
            'profile_id': profile_id, 'request_id': request_id, 'source_version': expected_source_version,
            'monitoring_revision': monitoring_revision, 'operation_id': op_id, 'response': response},
            timestamp=stamp))
        return response


_VERIFY_STATUSES = frozenset({'IDLE', 'SCHEDULED', 'HEALTHY', 'FAILED', 'BLOCKED', 'REDISCOVERY_REQUIRED'})
_VERIFY_RESULTS = frozenset({'ENDPOINT_AVAILABLE', 'ENDPOINT_CHANGED', 'ENDPOINT_UNAVAILABLE'})
_VERIFY_ERRORS = frozenset({'SOURCE_CHANGED', 'ENDPOINT_UNAVAILABLE', 'MONITOR_FEED_CHANGED'})
_VERIFY_FAILURE_REASONS = frozenset({
    *_VERIFY_ERRORS,
    *_BOARD_STRUCTURAL_CODES,
    'MONITOR_CAREER_URL_CHANGED', 'MONITOR_ATS_IDENTITY_CHANGED', 'MONITOR_SOURCE_UNSUPPORTED',
    'COMPANY_JOB_FEED_INVALID', 'COMPANY_JOB_FEED_STRATEGY_INVALID',
    'COMPANY_STRUCTURED_HTML_INVALID',
    'URL_NOT_ALLOWED', 'CLIENT_CLOSED',
    'FETCH_DEADLINE', 'NETWORK_FAILED', 'TRANSPORT_TRANSIENT', 'REQUEST_BUDGET',
    'RESPONSE_HEADERS_TOO_LARGE', 'RESPONSE_LENGTH_INVALID', 'RESPONSE_TOO_LARGE',
    'CONTENT_ENCODING_UNSUPPORTED',
    'DNS_INVALID', 'DNS_PRIVATE', 'DNS_NOT_GLOBAL', 'DNS_EMPTY', 'DNS_BUSY',
    'DNS_TIMEOUT', 'DNS_FAILED',
    'ROBOTS_DENIED', 'ROBOTS_UNAVAILABLE',
    'HTTP_STATUS_ERROR', 'HTTP_STATUS_BLOCKED',
    'REDIRECT_BLOCKED', 'REDIRECT_LIMIT', 'REDIRECT_LOOP', 'REDIRECT_LOCATION_MISSING',
    'MONITOR_RATE_DEFERRED',
})
_VERIFY_OPERATION_STATES = frozenset({
    'QUEUED', 'RUNNING', 'COMPLETED', 'CANCELLED', 'FAILED', 'BLOCKED', 'DEAD_LETTERED'})


def _verification_fingerprint(source_id, profile_id, request_id, source_hash, revision,
                              prior_operation_id, prior_status, prior_operation_state,
                              prior_operation_attempt_count):
    return _proposal_digest({'source_id': source_id, 'profile_id': profile_id,
        'request_id': request_id, 'source_version': source_hash, 'monitoring_revision': revision,
        'prior_operation_id': prior_operation_id, 'prior_status': prior_status,
        'prior_operation_state': prior_operation_state,
        'prior_operation_attempt_count': prior_operation_attempt_count})


def _find_verify_admission(connection, source_id, operation_id):
    return connection.execute(select(m.audit).where(
        m.audit.c.entity_id == source_id,
        m.audit.c.action == 'COMPANY_SOURCE_VERIFY_REQUEST',
        m.audit.c.payload['operation_id'].as_string() == operation_id).limit(1)).mappings().one_or_none()


def _validate_verify_admission(row, source_id, operation_id):
    if row is None:
        raise ValueError('MONITOR_VERIFY_ADMISSION_MISSING')
    payload = row['payload']
    keys = {'version', 'company_source_id', 'operation_id', 'profile_id', 'request_id',
            'source_version', 'monitoring_revision', 'fingerprint', 'prior_operation_id',
            'prior_status', 'prior_operation_state', 'prior_operation_attempt_count', 'response'}
    if (not isinstance(payload, dict) or set(payload) != keys or type(payload.get('version')) is not int
            or payload.get('version') != 1 or payload.get('company_source_id') != source_id
            or payload.get('operation_id') != operation_id or not isinstance(payload.get('profile_id'), str)
            or not payload['profile_id'].strip() or len(payload['profile_id']) > 128
            or not isinstance(payload.get('request_id'), str)
            or not 1 <= len(payload['request_id']) <= 128
            or not isinstance(payload.get('source_version'), str) or len(payload['source_version']) != 64
            or any(ch not in '0123456789abcdef' for ch in payload['source_version'])
            or type(payload.get('monitoring_revision')) is not int or payload['monitoring_revision'] < 1
            or not isinstance(payload.get('fingerprint'), str)
            or (payload.get('prior_operation_id') is not None
                and not isinstance(payload['prior_operation_id'], str))
            or (payload.get('prior_operation_state') is not None
                and (not isinstance(payload['prior_operation_state'], str)
                     or payload['prior_operation_state'] not in {
                        'COMPLETED', 'CANCELLED', 'FAILED', 'BLOCKED', 'DEAD_LETTERED'}))
            or (payload.get('prior_operation_attempt_count') is not None
                and (type(payload['prior_operation_attempt_count']) is not int
                     or payload['prior_operation_attempt_count'] < 0))
            or not isinstance(payload.get('prior_status'), str)
            or payload['prior_status'] not in _VERIFY_STATUSES
            or ((payload['prior_operation_id'] is None)
                != (payload['prior_operation_state'] is None or payload['prior_operation_attempt_count'] is None))
            or row['id'] != identity('company-source-verify-request-v1', source_id,
                payload['profile_id'], payload['request_id'])
            or payload['fingerprint'] != _verification_fingerprint(source_id, payload['profile_id'],
                payload['request_id'], payload['source_version'], payload['monitoring_revision'],
                payload['prior_operation_id'], payload['prior_status'],
                payload['prior_operation_state'], payload['prior_operation_attempt_count'])
            or payload.get('response') != {'source_id': source_id, 'operation_id': operation_id,
                'status': 'QUEUED', 'request_id': payload['request_id']}):
        raise ValueError('MONITOR_VERIFY_ADMISSION_INVALID')
    return dict(payload)


def _validated_verify_authority(connection, operation):
    spec = _verification_spec(operation)
    row = _find_verify_admission(connection, operation.get('entity_id'), operation.get('id'))
    admission = _validate_verify_admission(row, operation.get('entity_id'), operation.get('id'))
    if any(spec.get(key) != admission.get(key) for key in (
            'profile_id', 'request_id', 'source_version', 'monitoring_revision', 'fingerprint',
            'prior_operation_id', 'prior_status', 'prior_operation_state',
            'prior_operation_attempt_count')):
        raise ValueError('MONITOR_VERIFY_ADMISSION_MISMATCH')
    return admission, spec


def is_verify_terminal_candidate(connection, operation):
    if operation.get('kind') != 'COMPANY_SOURCE_REFRESH':
        return False
    params = operation.get('params')
    return (_find_verify_admission(connection, operation.get('entity_id'), operation.get('id')) is not None
        or isinstance(params, dict) and any(
            key in params for key in ('execution_mode', 'verification', 'verify_only', 'mode')))


def lock_verify_monitor_rows(connection, source_id):
    """Acquire the Verify terminal lock prefix in source-then-monitor order."""
    _source(connection, source_id, lock=True)
    _monitor(connection, source_id, lock=True)


def release_verify_monitor_pointer(connection, operation, terminal_state, attempt_count):
    """Restore only the admission-bound prior pointer; caller holds source/monitor/op locks."""
    source_id, operation_id = operation.get('entity_id'), operation.get('id')
    row = _find_verify_admission(connection, source_id, operation_id)
    if row is None:
        return False
    try:
        admission = _validate_verify_admission(row, source_id, operation_id)
    except (TypeError, ValueError, KeyError):
        return False
    current = connection.execute(select(m.operations).where(
        m.operations.c.id == operation_id)).mappings().one_or_none()
    if (current is None or current['kind'] != 'COMPANY_SOURCE_REFRESH'
            or current['entity_id'] != source_id or current['state'] != terminal_state
            or current['attempt_count'] != attempt_count):
        return False
    receipt_operation = dict(operation)
    receipt_operation['entity_id'] = source_id
    receipt_operation['id'] = operation_id
    receipt_spec = {key: admission[key] for key in (
        'profile_id', 'request_id', 'source_version', 'monitoring_revision', 'fingerprint',
        'prior_operation_id', 'prior_status', 'prior_operation_state',
        'prior_operation_attempt_count')}
    if _read_verify_receipt(connection, receipt_operation, receipt_spec) is not None:
        return False
    monitor = _monitor(connection, source_id)
    if (monitor is None or monitor['operation_id'] != operation_id
            or monitor['revision'] != admission['monitoring_revision']
            or monitor['status'] != admission['prior_status']):
        return False
    prior_id = admission['prior_operation_id']
    if prior_id is not None:
        prior = connection.execute(select(m.operations.c.kind, m.operations.c.entity_id,
            m.operations.c.state, m.operations.c.attempt_count).where(
            m.operations.c.id == prior_id)).mappings().one_or_none()
        if (prior is None or prior['kind'] != 'COMPANY_SOURCE_REFRESH'
                or prior['entity_id'] != source_id
                or prior['state'] != admission['prior_operation_state']
                or prior['attempt_count'] != admission['prior_operation_attempt_count']):
            return False
    changed = connection.execute(update(m.company_source_monitoring).where(
        m.company_source_monitoring.c.source_id == source_id,
        m.company_source_monitoring.c.operation_id == operation_id,
        m.company_source_monitoring.c.revision == admission['monitoring_revision'],
        m.company_source_monitoring.c.status == admission['prior_status']).values(
            operation_id=prior_id, updated_at=now()))
    return changed.rowcount == 1


def _verification_spec(operation):
    """Validate and return the strictly typed persisted Verify intent."""
    params = operation.get('params')
    if not isinstance(params, dict) or 'verification' not in params:
        raise ValueError('MONITOR_VERIFY_INTENT_INVALID')
    spec = params.get('verification')
    keys = {'version', 'profile_id', 'request_id', 'source_version', 'monitoring_revision',
            'fingerprint', 'prior_operation_id', 'prior_status', 'prior_operation_state',
            'prior_operation_attempt_count'}
    if (not isinstance(spec, dict) or set(spec) != keys or type(spec.get('version')) is not int
            or spec.get('version') != 1 or not isinstance(spec.get('profile_id'), str)
            or not spec['profile_id'] or not isinstance(spec.get('request_id'), str)
            or not 1 <= len(spec['request_id']) <= 128
            or not isinstance(spec.get('source_version'), str) or len(spec['source_version']) != 64
            or any(ch not in '0123456789abcdef' for ch in spec['source_version'])
            or type(spec.get('monitoring_revision')) is not int or spec['monitoring_revision'] < 1
            or not isinstance(spec.get('fingerprint'), str)
            or not isinstance(spec.get('prior_status'), str)
            or (spec.get('prior_operation_id') is not None and not isinstance(spec['prior_operation_id'], str))
            or (spec.get('prior_operation_state') is not None
                and (not isinstance(spec['prior_operation_state'], str)
                     or spec['prior_operation_state'] not in {
                        'COMPLETED', 'CANCELLED', 'FAILED', 'BLOCKED', 'DEAD_LETTERED'}))
            or (spec.get('prior_operation_attempt_count') is not None
                and (type(spec['prior_operation_attempt_count']) is not int
                     or spec['prior_operation_attempt_count'] < 0))
            or ((spec['prior_operation_id'] is None)
                != (spec['prior_operation_state'] is None or spec['prior_operation_attempt_count'] is None))
            or params.get('execution_mode') != 'VERIFY'
            or params.get('source_id') != operation.get('entity_id')
            or params.get('monitoring_revision') != spec['monitoring_revision']
            or params.get('manual') is not True or params.get('profile_ids') != [spec['profile_id']]
            or spec['prior_status'] not in _VERIFY_STATUSES
            or spec['fingerprint'] != _verification_fingerprint(operation.get('entity_id'),
                spec['profile_id'], spec['request_id'], spec['source_version'], spec['monitoring_revision'],
                spec['prior_operation_id'], spec['prior_status'], spec['prior_operation_state'],
                spec['prior_operation_attempt_count'])
            or identity('COMPANY_SOURCE_REFRESH', operation.get('entity_id'), params) != operation.get('id')):
        raise ValueError('MONITOR_VERIFY_INTENT_INVALID')
    return spec


def queue_verify(store, source_id, profile_id, expected_source_version, monitoring_revision, request_id):
    """Queue one idempotent, profile-bound verification without granting import authority."""
    if (not isinstance(expected_source_version, str) or len(expected_source_version) != 64
            or any(ch not in '0123456789abcdef' for ch in expected_source_version)
            or type(monitoring_revision) is not int or monitoring_revision < 1):
        raise ValueError('MONITOR_VERIFY_VERSION_INVALID')
    if (not isinstance(request_id, str) or not 1 <= len(request_id) <= 128
            or request_id != request_id.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in request_id)):
        raise ValueError('MONITOR_VERIFY_REQUEST_INVALID')
    if (not isinstance(profile_id, str) or not profile_id.strip() or len(profile_id) > 128):
        raise ValueError('MONITOR_PROFILE_REQUIRED')
    receipt_id = identity('company-source-verify-request-v1', source_id, profile_id, request_id)
    with store.engine.begin() as c:
        _begin(c)
        _personal(c)
        source = _source(c, source_id, lock=True)
        monitor = _monitor(c, source_id, lock=True)
        old_receipt = c.execute(select(m.audit).where(m.audit.c.id == receipt_id,
            m.audit.c.action == 'COMPANY_SOURCE_VERIFY_REQUEST')).mappings().one_or_none()
        if old_receipt is not None:
            raw_payload = old_receipt['payload']
            if not isinstance(raw_payload, dict) or not isinstance(raw_payload.get('operation_id'), str):
                raise ValueError('MONITOR_VERIFY_REQUEST_CONFLICT')
            payload = _validate_verify_admission(old_receipt, source_id, raw_payload['operation_id'])
            expected_payload = {'company_source_id': source_id, 'profile_id': profile_id,
                'request_id': request_id, 'source_version': expected_source_version,
                'monitoring_revision': monitoring_revision}
            if any(payload.get(key) != value for key, value in expected_payload.items()):
                raise ValueError('MONITOR_VERIFY_REQUEST_CONFLICT')
            return dict(old_receipt['payload']['response'])
        if source_version(source) != expected_source_version:
            raise ValueError('MONITOR_SOURCE_VERSION_CONFLICT')
        if type(monitoring_revision) is not int or monitor is None or monitor['revision'] != monitoring_revision:
            raise ValueError('MONITOR_REVISION_CONFLICT')
        if c.execute(select(m.profiles.c.id).where(m.profiles.c.id == profile_id)).scalar_one_or_none() is None:
            raise ValueError('MONITOR_PROFILE_REQUIRED')
        store.profile(profile_id, connection=c)
        associated = c.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action.in_(('COMPANY_DISCOVERED', 'COMPANY_SOURCE_ENROLLED')),
            m.audit.c.payload['company_id'].as_string() == source['company_id']).limit(1)).scalar_one_or_none()
        if not associated:
            raise ValueError('MONITOR_VERIFY_SOURCE_OUT_OF_SCOPE')
        _validate(c, source, monitor)
        if is_company_paused(c, source['company_id']):
            raise ValueError(COMPANY_PAUSED_CODE)
        if monitor['status'] in {'BLOCKED', 'REDISCOVERY_REQUIRED'}:
            raise ValueError('MONITOR_REVIEW_REQUIRED')
        if _active(c, monitor['operation_id']) or _active(c, monitor['rediscovery_operation_id']):
            raise ValueError('MONITOR_ACTIVE_OPERATION')
        pending = c.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == source_id,
            m.audit.c.action == 'COMPANY_SOURCE_MIGRATION_REVIEW',
            m.audit.c.payload['proposal_state'].as_string() == 'PENDING',
            m.audit.c.payload['monitoring_revision'].as_integer() == monitoring_revision,
        ).limit(1)).scalar_one_or_none()
        if pending:
            raise ValueError('MONITOR_MIGRATION_REVIEW_PENDING')
        at = datetime.now(timezone.utc)
        latest = c.execute(select(m.audit.c.timestamp).where(
            m.audit.c.entity_id == source_id,
            m.audit.c.action == 'COMPANY_SOURCE_VERIFY_REQUEST').order_by(
                m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
        latest_rediscovery = c.execute(select(m.audit.c.timestamp).where(
            m.audit.c.entity_id == source_id,
            m.audit.c.action == 'COMPANY_SOURCE_REDISCOVERY_REQUEST').order_by(
                m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
        rediscovery_updated = (c.execute(select(m.operations.c.updated_at).where(
            m.operations.c.id == monitor['rediscovery_operation_id'])).scalar_one_or_none()
            if monitor['rediscovery_operation_id'] else None)
        if ((monitor['last_attempt'] and _instant(monitor['last_attempt']) + timedelta(seconds=300) > at)
                or (latest and _instant(latest) + timedelta(seconds=300) > at)
                or (latest_rediscovery and _instant(latest_rediscovery) + timedelta(seconds=300) > at)
                or (rediscovery_updated and _instant(rediscovery_updated) + timedelta(seconds=300) > at)):
            raise ValueError('MONITOR_COOLDOWN')
        prior_operation_id, prior_status = monitor['operation_id'], monitor['status']
        prior_operation_state = prior_operation_attempt_count = None
        if prior_operation_id is not None:
            prior = c.execute(select(m.operations).where(
                m.operations.c.id == prior_operation_id)).mappings().one_or_none()
            if (prior is None or prior['kind'] != 'COMPANY_SOURCE_REFRESH'
                    or prior['entity_id'] != source_id or prior['state'] in ACTIVE):
                raise ValueError('MONITOR_VERIFY_PRIOR_OPERATION_INVALID')
            prior_operation_state, prior_operation_attempt_count = prior['state'], prior['attempt_count']
        fingerprint = _verification_fingerprint(source_id, profile_id, request_id,
            expected_source_version, monitoring_revision, prior_operation_id, prior_status,
            prior_operation_state, prior_operation_attempt_count)
        spec = dict(version=1, profile_id=profile_id, request_id=request_id,
            source_version=expected_source_version, monitoring_revision=monitoring_revision,
            fingerprint=fingerprint, prior_operation_id=monitor['operation_id'],
            prior_status=monitor['status'], prior_operation_state=prior_operation_state,
            prior_operation_attempt_count=prior_operation_attempt_count)
        params = dict(source_id=source_id, execution_mode='VERIFY', monitoring_revision=monitoring_revision,
            profile_ids=[profile_id], manual=True,
            monitoring_policy=MonitoringPolicy.from_row(monitor).as_dict(), verification=spec)
        operation_id = enqueue_operation(None, 'COMPANY_SOURCE_REFRESH', source_id, params, connection=c)
        c.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == monitor['id'])
            .values(operation_id=operation_id, updated_at=now()))
        response = dict(source_id=source_id, operation_id=operation_id, status='QUEUED', request_id=request_id)
        c.execute(m.audit.insert().values(id=receipt_id, entity_id=source_id,
            action='COMPANY_SOURCE_VERIFY_REQUEST', payload={'version': 1,
                'company_source_id': source_id, 'operation_id': operation_id,
                'profile_id': profile_id, 'request_id': request_id,
                'source_version': expected_source_version, 'monitoring_revision': monitoring_revision,
                'fingerprint': fingerprint, 'prior_operation_id': prior_operation_id,
                'prior_status': prior_status, 'prior_operation_state': prior_operation_state,
                'prior_operation_attempt_count': prior_operation_attempt_count,
                'response': response}, timestamp=now()))
        return response


def queue_refresh(store, source_id, profile_id):
    store.profile(profile_id)
    at = datetime.now(timezone.utc)
    with store.engine.begin() as c:
        _begin(c)
        source, monitor = _source(c, source_id, lock=True), _monitor(c, source_id, lock=True)
        _validate(c, source, monitor)
        if is_company_paused(c, source['company_id']):
            raise ValueError(COMPANY_PAUSED_CODE)
        if _active(c, monitor['operation_id']) or _active(c, monitor['rediscovery_operation_id']):
            raise ValueError('MONITOR_ACTIVE_OPERATION')
        if monitor['status'] in {'BLOCKED', 'REDISCOVERY_REQUIRED'}:
            raise ValueError('MONITOR_REVIEW_REQUIRED')
        if monitor['last_attempt'] and _instant(monitor['last_attempt']) + timedelta(seconds=300) > at:
            raise ValueError('MONITOR_COOLDOWN')
        return _enqueue(c, source, monitor, [profile_id], at, True)


def schedule_company_sources(store, at=None):
    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None:
        raise ValueError('MONITOR_TIME_INVALID')
    scheduled, skipped = [], []
    with store.engine.connect() as c:
        if c.execute(select(m.workspace_identity.c.operation_mode).where(
                m.workspace_identity.c.id == 'workspace')).scalar_one_or_none() != 'PERSONAL':
            return dict(scheduled=[], skipped=[])
        ids = list(c.execute(select(m.company_sources.c.id).where(m.company_sources.c.enabled.is_(True))
            .order_by(m.company_sources.c.id)).scalars())
    for source_id in ids:
        with store.engine.begin() as c:
            _begin(c)
            source = _source(c, source_id, lock=True)
            if not supported_source(source):
                continue
            if is_company_paused(c, source['company_id']):
                skipped.append(dict(
                    source_id=source_id,
                    company_id=source['company_id'],
                    reason=COMPANY_PAUSED_CODE,
                ))
                continue
            monitor = _monitor(c, source_id, lock=True)
            try:
                if monitor is None:
                    authorization = ('USER_REVIEWED'
                        if _is_board_source(source) and source['identity_authorization'] is not None
                        else 'VERIFIED_DOMAIN')
                    proof = _authority(c, source, authorization)
                    monitor = _create(c, source, authorization, proof, 3600, at.isoformat())
                _validate(c, source, monitor)
            except (ValueError, PublicFetchError) as failure:
                if monitor and not _active(c, monitor['operation_id']):
                    c.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == source_id)
                        .values(status='BLOCKED', last_error=str(failure), updated_at=at.isoformat()))
                skipped.append(dict(source_id=source_id, reason=str(failure)))
                continue
            if monitor['status'] in {'BLOCKED', 'REDISCOVERY_REQUIRED'}:
                continue
            if (monitor['status'] == 'FAILED'
                    and monitor['failure_count'] >= MAX_RETRYABLE_SOURCE_FAILURES):
                continue
            if _active(c, monitor['operation_id']) or _active(c, monitor['rediscovery_operation_id']):
                continue
            if monitor['status'] == 'SCHEDULED' and monitor['operation_id']:
                terminal = c.execute(select(m.operations.c.state).where(
                    m.operations.c.id == monitor['operation_id'])).scalar_one()
                c.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == source_id)
                    .values(status='IDLE', last_error='OPERATION_' + terminal,
                        next_due=next_due(monitor, at).isoformat(), updated_at=at.isoformat()))
                continue
            profiles = _profiles(c)
            if not profiles:
                skipped.append(dict(source_id=source_id, reason='NO_UNRESTRICTED_SEARCH_PROFILE'))
                continue
            profiles = [pid for pid in profiles if company_discovery_profile_on(store, c, pid)]
            if not profiles:
                skipped.append(dict(source_id=source_id, reason='AUTOMATION_COMPANY_DISCOVERY_DISABLED'))
                continue
            if monitor['next_due'] and _instant(monitor['next_due']) > at:
                continue
            scheduled.append(_enqueue(c, source, monitor, profiles, at, False))
        if len(scheduled) >= 20:
            break
    return dict(scheduled=scheduled, skipped=skipped)


def _authorize(connection, operation, rediscovery=False, lock_operation=False):
    params = operation['params']
    source_id = params.get('monitoring_source_id') if rediscovery else operation['entity_id']
    source, monitor = _source(connection, source_id), _monitor(connection, source_id)
    _validate(connection, source, monitor)
    if is_company_paused(connection, source['company_id']):
        raise ValueError(COMPANY_PAUSED_CODE)
    pointer = 'rediscovery_operation_id' if rediscovery else 'operation_id'
    if monitor[pointer] != operation['id'] or monitor['revision'] != params.get('monitoring_revision'):
        raise ValueError('MONITOR_OPERATION_SUPERSEDED')
    query = select(m.operations).where(m.operations.c.id == operation['id'])
    current = connection.execute(query.with_for_update() if lock_operation else query).mappings().one()
    if current['state'] != 'RUNNING' or current['attempt_count'] != operation['attempt_count'] or current['cancel_requested']:
        raise ValueError('MONITOR_OPERATION_OWNERSHIP_CHANGED')
    if not current['lease_expires_at'] or _instant(current['lease_expires_at']) <= datetime.now(timezone.utc):
        raise ValueError('MONITOR_OPERATION_LEASE_EXPIRED')
    if not params.get('manual') and not rediscovery and not set(params['profile_ids']) & set(_profiles(connection)):
        raise ValueError('MONITOR_SEARCH_PAUSED')
    if any(key in params for key in ('execution_mode', 'verification', 'verify_only', 'mode')):
        _, spec = _validated_verify_authority(connection, operation)
        if source_version(source) != spec['source_version']:
            raise ValueError('MONITOR_SOURCE_VERSION_CONFLICT')
        store_profile = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == spec['profile_id'])).scalar_one_or_none()
        if store_profile is None:
            raise ValueError('MONITOR_PROFILE_REQUIRED')
        associated = connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == spec['profile_id'],
            m.audit.c.action.in_(('COMPANY_DISCOVERED', 'COMPANY_SOURCE_ENROLLED')),
            m.audit.c.payload['company_id'].as_string() == source['company_id']).limit(1)).scalar_one_or_none()
        if not associated:
            raise ValueError('MONITOR_VERIFY_SOURCE_OUT_OF_SCOPE')
    return source, monitor


def _lock_import_authority(connection, operation, rediscovery=False):
    from services.company_discovery.domains import lock_domain_evidence
    source_id = operation['params']['monitoring_source_id'] if rediscovery else operation['entity_id']
    source = _source(connection, source_id)
    host = urlsplit(source['career_url'] or '').hostname
    if host:
        lock_domain_evidence(connection, host)
    _source(connection, source_id, lock=True)
    _monitor(connection, source_id, lock=True)
    return _authorize(connection, operation, rediscovery=rediscovery, lock_operation=True)


def authorize_rediscovery(store, operation, *, connection=None):
    from contextlib import nullcontext
    try:
        with (nullcontext(connection) if connection is not None else store.engine.connect()) as c:
            source, _ = (_lock_import_authority(c, operation, rediscovery=True) if connection is not None
                          else _authorize(c, operation, rediscovery=True))
            if operation['params']['candidate']['company_website'] != source['career_url']:
                raise ValueError('MONITOR_ORIGIN_CHANGED')
            snapshot = operation['params'].get('monitoring_snapshot')
            if snapshot is not None and snapshot != _snapshot(source):
                raise ValueError('MONITOR_SOURCE_CHANGED')
    except ValueError as failure:
        raise PublicFetchError(str(failure)) from None


def reserve_request(store, operation, delay, deadline, local_wait=0.):
    """Reserve one request start durably; no sleeping or network under row locks.

    Reservations survive replacement, cancellation and policy review. Unused slots
    are intentionally conservative; a worker may never refund another attempt.
    """
    with store.engine.begin() as c:
        _begin(c)
        params = operation.get('params') or {}
        if any(key in params for key in ('execution_mode', 'verification', 'verify_only', 'mode')):
            source = _source(c, operation['entity_id'])
            host = urlsplit(source['career_url'] or '').hostname
            if host:
                from services.company_discovery.domains import lock_domain_evidence
                lock_domain_evidence(c, host)
            _source(c, operation['entity_id'], lock=True)
            _monitor(c, operation['entity_id'], lock=True)
            _, monitor = _authorize(c, operation, lock_operation=True)
        else:
            _source(c, operation['entity_id'], lock=True)
            _monitor(c, operation['entity_id'], lock=True)
            _, monitor = _authorize(c, operation, lock_operation=True)
        policy = MonitoringPolicy.from_row(monitor)
        if operation['params'].get('monitoring_policy', policy.as_dict()) != policy.as_dict():
            raise PublicFetchError('MONITOR_POLICY_CHANGED')
        stamp = datetime.now(timezone.utc)
        start = max(stamp + timedelta(seconds=local_wait),
                    _instant(monitor['request_not_before']) if monitor['request_not_before'] else stamp)
        wait = max(0., (start - stamp).total_seconds())
        if wait >= deadline - time.monotonic():
            raise PublicFetchError('MONITOR_RATE_DEFERRED')
        spacing = max(delay, 60. / policy.rate_limit)
        c.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == monitor['id'])
                  .values(request_not_before=(start + timedelta(seconds=spacing)).isoformat()))
        return wait


def _verify_marker(operation):
    params = operation.get('params')
    return isinstance(params, dict) and any(
        key in params for key in ('execution_mode', 'verification', 'verify_only', 'mode'))


def _verify_result_id(source_id, profile_id, request_id):
    return identity('company-source-verify-result-v1', source_id, profile_id, request_id)


def _verify_career_ats_observation(page_detection, response, source, operation, spec):
    """Project only ATS identity visible in the URL of the fetched response."""
    # Resource hints and embeds in HTML describe possible requests, not requests
    # made by this VERIFY role. Re-detect from the completed response URL only.
    url_detection = detect_ats(str(response.url), redirect_chain=[
        str(item.url) for item in getattr(response, 'history', ())])
    fetched_advisory = fetched_url_advisory(url_detection)
    if (page_detection.status != 'MATCH'
            or page_detection.provider not in KNOWN_ATS_PROVIDERS
            or fetched_advisory is None
            or fetched_advisory.provider != page_detection.provider):
        return None
    return {
        'version': 1,
        'role': ROLE_CAREER_PAGE,
        'company_source_id': source['id'],
        'company_id': source['company_id'],
        'profile_id': spec['profile_id'],
        'operation_id': operation['id'],
        'source_version': spec['source_version'],
        'monitoring_revision': spec['monitoring_revision'],
        'provider': fetched_advisory.provider,
        'signal': fetched_advisory.signal,
        'advisory': fetched_advisory.advisory,
    }


def _lost_route_code(detection):
    """Name why a reviewed route is gone, after that has already been decided.

    Monitored sources are employer feeds or pages with no ATS binding, so ATS
    evidence alone never stops one whose route still works. On a lost route it
    labels a probable ATS change for review; it enrolls and replaces nothing.
    """
    return 'MONITOR_ATS_IDENTITY_CHANGED' if detection.status == 'MATCH' else 'MONITOR_FEED_CHANGED'


def _detect_career_ats(careers):
    return detect_ats(str(careers.url), careers.text,
        redirect_chain=[str(response.url) for response in getattr(careers, 'history', ())])


def _lost_feed_code(careers):
    """Label an already lost feed; unreadable ATS markup must not change that outcome."""
    try:
        return _lost_route_code(_detect_career_ats(careers))
    except (ValueError, RecursionError):
        return 'MONITOR_FEED_CHANGED'


def _lost_html_code(careers, code):
    """Label an already invalid HTML source; unreadable ATS markup keeps the parser code."""
    try:
        detected = _detect_career_ats(careers)
    except (ValueError, RecursionError):
        return code
    return 'MONITOR_ATS_IDENTITY_CHANGED' if detected.status == 'MATCH' else code


def _safe_detect_career_ats(careers):
    try:
        return _detect_career_ats(careers)
    except (ValueError, RecursionError):
        return None


def _validate_board_career_identity(careers, detected, source):
    """Detect changed provider or tenant from authoritative board links on the career page."""
    url = str(careers.url)
    page_tenants = {}
    for provider, parser in BOARD_TENANT_PARSERS.items():
        try:
            page_tenants[provider] = parser(url, careers.text)
        except (ValueError, RecursionError):
            page_tenants[provider] = set()
    provider, tenant = source['provider'], source['tenant']
    configured = page_tenants.get(provider, set())
    conflicting = set().union(*(values for name, values in page_tenants.items()
                                if name != provider))
    if configured and tenant not in configured:
        raise PublicFetchError('MONITOR_ATS_TENANT_CHANGED')
    if conflicting and tenant not in configured:
        raise PublicFetchError('MONITOR_ATS_PROVIDER_CHANGED')
    if (detected is not None and detected.status == 'MATCH'
            and detected.provider in KNOWN_ATS_PROVIDERS
            and detected.provider != provider and not configured):
        raise PublicFetchError('MONITOR_ATS_PROVIDER_CHANGED')


def _validate_board_api_payload(response, source):
    """Validate the board API contract and provider parser without importing jobs."""
    provider, tenant = source['provider'], source['tenant']
    try:
        payload = json.loads(response.text)
    except (TypeError, ValueError):
        raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED') from None
    if provider == 'smartrecruiters':
        if (not isinstance(payload, dict) or not isinstance(payload.get('content'), list)
                or len(payload['content']) > 50 or type(payload.get('totalFound')) is not int
                or payload['totalFound'] < len(payload['content'])):
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        from services.discovery.sources.smartrecruiters import SmartRecruiters
        adapter, rows = SmartRecruiters(tenant), payload['content']
    elif provider == 'greenhouse':
        if not isinstance(payload, dict) or not isinstance(payload.get('jobs'), list):
            if isinstance(payload, list):
                raise PublicFetchError('MONITOR_ATS_PROVIDER_CHANGED')
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        if len(payload['jobs']) > 1000:
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        from services.discovery.sources.greenhouse import Greenhouse
        adapter = Greenhouse(tenant)
        rows = payload['jobs']
    elif provider == 'lever':
        if not isinstance(payload, list):
            if isinstance(payload, dict) and isinstance(payload.get('jobs'), list):
                raise PublicFetchError('MONITOR_ATS_PROVIDER_CHANGED')
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        if len(payload) > 100:
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        from services.discovery.sources.lever import Lever
        adapter = Lever(tenant)
        rows = payload
    elif provider == 'workable':
        if not isinstance(payload, dict) or not isinstance(payload.get('jobs'), list):
            if isinstance(payload, list) or isinstance(payload, dict) and 'offers' in payload:
                raise PublicFetchError('MONITOR_ATS_PROVIDER_CHANGED')
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        if len(payload['jobs']) > 1000:
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        from services.discovery.sources.workable import Workable
        adapter = Workable(tenant)
        rows = payload['jobs']
    elif provider == 'recruitee':
        if not isinstance(payload, dict) or not isinstance(payload.get('offers'), list):
            if isinstance(payload, list) or isinstance(payload, dict) and 'jobs' in payload:
                raise PublicFetchError('MONITOR_ATS_PROVIDER_CHANGED')
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        if len(payload['offers']) > 1000:
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        from services.discovery.sources.recruitee import Recruitee
        adapter = Recruitee(tenant)
        rows = payload['offers']
    else:
        raise PublicFetchError('MONITOR_SOURCE_UNSUPPORTED')
    seen = set()
    for raw in rows:
        try:
            normalized = adapter.normalize(raw)
        except SourceError as failure:
            if failure.code == 'COMPANY_ATS_JOB_TENANT_MISMATCH':
                raise PublicFetchError('MONITOR_ATS_TENANT_CHANGED') from None
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED') from None
        except (TypeError, ValueError, KeyError, AttributeError):
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED') from None
        identifier = normalized.get('requisition')
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise PublicFetchError('MONITOR_ATS_PARSER_CHANGED')
        seen.add(identifier)


def _validate_board_endpoint(store, operation, source, policy, check):
    expected = _board_endpoint(source['provider'], source['tenant'])
    if expected != source['endpoint']:
        raise PublicFetchError('MONITOR_FEED_CHANGED')
    with closing(PublicCompanyClient(source['endpoint'], check=check,
            total_timeout=_verify_fetch_timeout(), policy=policy,
            reserve_rate=lambda delay, deadline, wait: reserve_request(
                store, operation, delay, deadline, wait))) as client:
        try:
            response = client.get(source['endpoint'])
        except HTTPStatusError as failure:
            if failure.status_code in {404, 410}:
                raise PublicFetchError('MONITOR_FEED_CHANGED') from None
            raise
        if _url(str(response.url), 'ENDPOINT') != source['endpoint']:
            raise PublicFetchError('MONITOR_FEED_CHANGED')
        _validate_board_api_payload(response, source)


def _verify_endpoint_ats_observation(page_detection, response, source, operation, spec):
    """Project advice only from the dynamically requested public source endpoint."""
    return produce_verify_observation(
        role=ROLE_JOB_FEED_ENDPOINT,
        page_detection=page_detection,
        response=response,
        authorized_url=source['endpoint'],
        source_id=operation['entity_id'],
        company_id=source['company_id'],
        profile_id=spec['profile_id'],
        operation_id=operation['id'],
        source_version=spec['source_version'],
        monitoring_revision=spec['monitoring_revision'],
    )


def _valid_verify_ats_observation(value, operation, spec, source, *,
                                  role=ROLE_CAREER_PAGE):
    return validate_verify_observation(
        value,
        expected_role=role,
        source_id=operation['entity_id'],
        company_id=source['company_id'],
        profile_id=spec['profile_id'],
        operation_id=operation['id'],
        source_version=spec['source_version'],
        monitoring_revision=spec['monitoring_revision'],
    )


def _previous_verify_failure_count(connection, source_id, spec):
    """Read a failure streak only for the exact source configuration."""
    row = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == source_id,
        m.audit.c.action == 'COMPANY_SOURCE_VERIFIED',
        m.audit.c.payload['source_version'].as_string() == spec['source_version'],
        m.audit.c.payload['monitoring_revision'].as_integer() == spec['monitoring_revision'],
        m.audit.c.payload['profile_id'].as_string() == spec['profile_id'],
        m.audit.c.payload['result'].as_string().in_(_VERIFY_RESULTS)).order_by(
            m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
    if not isinstance(row, dict) or row.get('result') not in _VERIFY_RESULTS:
        return 0
    if row['result'] == 'ENDPOINT_AVAILABLE':
        return 0
    count = row.get('consecutive_verification_failures')
    if type(count) is int and 1 <= count <= 2:
        return count
    # Only a legacy unavailable result has the semantics of one failed check.
    # Older ENDPOINT_CHANGED receipts used SOURCE_CHANGED for an immediate
    # mismatch and must not count as a new two-strike verification failure.
    return 1 if row['result'] == 'ENDPOINT_UNAVAILABLE' else 0


_FEED_DECLARATION_MEDIA_TYPES = frozenset({
    'application/feed+json',
    'application/rss+xml',
    'application/atom+xml',
    'application/json',
})
_FEED_DECLARATION_BASES = frozenset({
    'EXPLICIT_JSON_FEED',
    'RSS_ATOM',
    'GENERIC_JSON',
})
_FEED_VERIFICATION_BASIS = 'SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT'
_LEGACY_FEED_VERIFICATION_BASIS = 'SAME_ORIGIN_DECLARATION_AND_OBSERVED_FORMAT'
_FEED_VERIFIED_TIER = 'DOCUMENTED_PUBLIC_FEED'
_FEED_UNVERIFIED_TIERS = frozenset({'RSS_ATOM', 'PUBLIC_STRUCTURED_JSON'})
_FEED_OBSERVED_MEDIA_TYPES = frozenset({
    'JSON_FEED', 'JSON', 'RSS', 'ATOM', 'XML', 'MISSING', 'OTHER',
})
_FEED_OBSERVED_FORMATS = frozenset({'JSON_FEED', 'RSS', 'ATOM'})
_FEED_VERIFICATION_REASONS = frozenset({
    'DECLARATION_MISSING',
    'DECLARATION_PAGE_INVALID',
    'DECLARATION_MEDIA_TYPE_INVALID',
    'DECLARATION_STRATEGY_MISMATCH',
    'DECLARATION_BASIS_MISMATCH',
    'DECLARATION_ORIGIN_MISMATCH',
    'DECLARATION_INVALID',
    'RESPONSE_MEDIA_TYPE_MISSING',
    'RESPONSE_MEDIA_TYPE_MISMATCH',
    'RESPONSE_FINAL_URL_MISMATCH',
    'FEED_FORMAT_MISMATCH',
    'EXTERNAL_DOCUMENTATION_UNVERIFIED',
    'EXTERNAL_DOCUMENTATION_HTTPS_REQUIRED',
    'EXTERNAL_DOCUMENTATION_PORT_INVALID',
    'EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED',
    'EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED',
})
_MAX_FEED_REASONS = len(_FEED_VERIFICATION_REASONS)


def _valid_feed_declaration_receipt(declaration):
    """Validate bounded documented-feed verification provenance in a receipt."""
    if type(declaration) is not dict:
        return False
    legacy_keys = {
        'page_url', 'media_type', 'basis',
        'endpoint_documentation_verified', 'verification',
    }
    external_keys = legacy_keys | {
        'external_documentation_url', 'external_documentation_verified',
        'same_origin_declaration_verified',
    }
    if set(declaration) not in (legacy_keys, external_keys):
        return False
    legacy_receipt = set(declaration) == legacy_keys
    verified = declaration.get('endpoint_documentation_verified')
    external_verified = declaration.get('external_documentation_verified', False)
    same_origin_verified = declaration.get('same_origin_declaration_verified', verified)
    if (type(verified) is not bool or type(external_verified) is not bool
            or type(same_origin_verified) is not bool):
        return False
    external_url = declaration.get('external_documentation_url')
    if external_url is not None and (
            type(external_url) is not str or not external_url.startswith('https://')
            or len(external_url) > 2000
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in external_url)):
        return False
    if external_verified and external_url is None:
        return False
    page_url = declaration.get('page_url')
    if page_url is not None and (
            type(page_url) is not str or not page_url or len(page_url) > 2000
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in page_url)):
        return False
    media_type = declaration.get('media_type')
    if media_type is not None and (
            type(media_type) is not str or len(media_type) > 128
            or media_type not in _FEED_DECLARATION_MEDIA_TYPES):
        return False
    basis = declaration.get('basis')
    if basis is not None and (
            type(basis) is not str or len(basis) > 64
            or basis not in _FEED_DECLARATION_BASES):
        return False
    verification = declaration.get('verification')
    if type(verification) is not dict:
        return False
    vkeys = set(verification)
    required_vkeys = {
        'status', 'basis', 'precedence_tier', 'precedence_order',
        'observed_media_type', 'reasons',
    }
    if not required_vkeys.issubset(vkeys) or not vkeys - required_vkeys <= {
            'observed_format', 'external_documentation_url', 'external_documentation_basis',
            'external_documentation_redirect_chain'}:
        return False
    redirect_chain = verification.get('external_documentation_redirect_chain')
    if redirect_chain is not None and (
            type(redirect_chain) is not list or not 1 <= len(redirect_chain) <= 12
            or any(type(value) is not str or not value.startswith('https://')
                   or len(value) > 2000
                   or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
                   for value in redirect_chain)):
        return False
    if external_verified and (
            not isinstance(redirect_chain, list)
            or not redirect_chain
            or any(_external_documentation_url_reason(value) is not None
                   for value in redirect_chain)):
        return False
    if external_verified:
        final_documentation_url = verification.get('external_documentation_url')
        if (type(final_documentation_url) is not str
                or not final_documentation_url.startswith('https://')
                or len(final_documentation_url) > 2000
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in final_documentation_url)
                or verification.get('external_documentation_basis') != 'EXACT_ENDPOINT_REFERENCE'
                or redirect_chain is None or not redirect_chain
                or redirect_chain[0] != external_url
                or redirect_chain[-1] != final_documentation_url):
            return False
    elif ('external_documentation_url' in verification
          or 'external_documentation_basis' in verification
          or 'external_documentation_redirect_chain' in verification):
        return False
    status = verification.get('status')
    if type(status) is not str or status not in {
            'VERIFIED', 'COMPANY_DECLARED', 'SAME_ORIGIN_VERIFIED', 'UNVERIFIED'}:
        return False
    if (status == 'VERIFIED') != verified:
        return False
    if status in {'COMPANY_DECLARED', 'SAME_ORIGIN_VERIFIED'} and (
            not same_origin_verified or external_verified or verified):
        return False
    if status == 'VERIFIED' and (
            not same_origin_verified or (not external_verified and not legacy_receipt)):
        return False
    if status == 'UNVERIFIED' and verified:
        return False
    verification_basis = verification.get('basis')
    if type(verification_basis) is not str or verification_basis not in {
            _FEED_VERIFICATION_BASIS, _LEGACY_FEED_VERIFICATION_BASIS}:
        return False
    tier = verification.get('precedence_tier')
    order = verification.get('precedence_order')
    if (type(tier) is not str or tier not in REQUIREMENT_COLLECTION_PRECEDENCE
            or type(order) is not int
            or not 1 <= order <= len(REQUIREMENT_COLLECTION_PRECEDENCE)
            or collection_precedence_order(tier) != order):
        return False
    if (tier == _FEED_VERIFIED_TIER) != (status == 'VERIFIED'):
        return False
    observed_media_type = verification.get('observed_media_type')
    if (type(observed_media_type) is not str or len(observed_media_type) > 16
            or observed_media_type not in _FEED_OBSERVED_MEDIA_TYPES):
        return False
    if 'observed_format' in verification:
        observed_format = verification.get('observed_format')
        if (type(observed_format) is not str or len(observed_format) > 16
                or observed_format not in _FEED_OBSERVED_FORMATS):
            return False
    reasons = verification.get('reasons')
    if (type(reasons) is not list or len(reasons) > _MAX_FEED_REASONS
            or any(type(reason) is not str or len(reason) > 64
                   or reason not in _FEED_VERIFICATION_REASONS for reason in reasons)):
        return False
    if verified:
        if (tier != _FEED_VERIFIED_TIER or reasons
                or page_url is None or media_type is None or basis is None
                or 'observed_format' not in verification):
            return False
    else:
        if tier not in _FEED_UNVERIFIED_TIERS or not reasons:
            return False
    return True


def _read_verify_receipt(connection, operation, spec, *, include_failure_reason=False):
    row = connection.execute(select(m.audit).where(
        m.audit.c.id == _verify_result_id(operation['entity_id'], spec['profile_id'], spec['request_id']),
        m.audit.c.entity_id == operation['entity_id'],
        m.audit.c.action == 'COMPANY_SOURCE_VERIFIED')).mappings().one_or_none()
    if row is None:
        return None
    payload = row['payload']
    keys = {'version', 'company_source_id', 'operation_id', 'profile_id', 'request_id',
            'source_version', 'monitoring_revision', 'fingerprint', 'prior_operation_id',
            'prior_status', 'prior_operation_state', 'prior_operation_attempt_count',
            'result', 'error_code'}
    expected = {'version': 1, 'company_source_id': operation['entity_id'],
        'operation_id': operation['id'], 'profile_id': spec['profile_id'],
        'request_id': spec['request_id'], 'source_version': spec['source_version'],
        'monitoring_revision': spec['monitoring_revision'], 'fingerprint': spec['fingerprint'],
        'prior_operation_id': spec['prior_operation_id'], 'prior_status': spec['prior_status'],
        'prior_operation_state': spec['prior_operation_state'],
        'prior_operation_attempt_count': spec['prior_operation_attempt_count']}
    source = connection.execute(select(m.company_sources).where(
        m.company_sources.c.id == operation['entity_id'])).mappings().one_or_none()
    if (not isinstance(payload, dict) or not keys.issubset(set(payload))
            or not set(payload) - keys <= {
                'ats_observation', 'ats_endpoint_observation',
                'ats_endpoint_redirected', 'consecutive_verification_failures',
                'failure_reason', 'feed_declaration',
            }
            or type(payload.get('version')) is not int
            or type(payload.get('monitoring_revision')) is not int
            or (payload.get('prior_operation_attempt_count') is not None
                and type(payload['prior_operation_attempt_count']) is not int)
            or any(payload.get(key) != value for key, value in expected.items())
            or not isinstance(payload.get('result'), str) or payload['result'] not in _VERIFY_RESULTS
            or not isinstance(payload.get('error_code'), (str, type(None)))
            or (payload['result'] == 'ENDPOINT_AVAILABLE' and payload.get('error_code') is not None)
            or (payload['result'] != 'ENDPOINT_AVAILABLE'
                and payload.get('error_code') not in _VERIFY_ERRORS)
            or ('failure_reason' in payload and (
                not isinstance(payload['failure_reason'], str)
                or not payload['failure_reason'] or len(payload['failure_reason']) > 80
                or not payload['failure_reason'].replace('_', '').isalnum()
                or payload['result'] == 'ENDPOINT_AVAILABLE'))
            or ('ats_endpoint_redirected' in payload
                and (type(payload['ats_endpoint_redirected']) is not bool
                     or payload['ats_endpoint_redirected'] is not True
                     or payload['result'] != 'ENDPOINT_AVAILABLE'))
            or ('feed_declaration' in payload
                and (payload['result'] != 'ENDPOINT_AVAILABLE'
                     or not _valid_feed_declaration_receipt(payload.get('feed_declaration'))))
            or ('consecutive_verification_failures' in payload
                and (type(payload['consecutive_verification_failures']) is not int
                     or not 0 <= payload['consecutive_verification_failures'] <= 2
                     or (payload['result'] == 'ENDPOINT_AVAILABLE'
                         and payload['consecutive_verification_failures'] != 0)
                     or (payload['result'] == 'ENDPOINT_UNAVAILABLE'
                         and payload['consecutive_verification_failures'] != 1)
                     or (payload['result'] == 'ENDPOINT_CHANGED'
                         and payload['consecutive_verification_failures'] != 2)))
            or any(
                field in payload and (
                    payload['result'] != 'ENDPOINT_AVAILABLE' or source is None
                    or not _valid_verify_ats_observation(
                        payload.get(field), operation, spec, source, role=role))
                for field, role in (
                    ('ats_observation', ROLE_CAREER_PAGE),
                    ('ats_endpoint_observation', ROLE_JOB_FEED_ENDPOINT),
                ))):
        return None
    if ('ats_observation' in payload and 'ats_endpoint_observation' in payload
            and payload['ats_observation'].get('provider')
            != payload['ats_endpoint_observation'].get('provider')):
        return None
    result = dict(source_id=operation['entity_id'], operation_id=operation['id'],
        profile_id=spec['profile_id'], request_id=spec['request_id'],
        status=payload['result'], error_code=payload.get('error_code'))
    reason = payload.get('failure_reason')
    if include_failure_reason and type(reason) is str and reason in _VERIFY_FAILURE_REASONS:
        result['failure_reason'] = reason
    return result


def read_verify_status(store, profile_id, source_id, request_id):
    """Read one exact durable Verify request and result without scheduling or I/O."""
    if (not isinstance(profile_id, str) or not profile_id.strip() or len(profile_id) > 128
            or not isinstance(source_id, str) or not source_id
            or not isinstance(request_id, str) or not 1 <= len(request_id) <= 128
            or request_id != request_id.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in request_id)):
        raise ValueError('MONITOR_VERIFY_REQUEST_INVALID')
    request_id_key = identity('company-source-verify-request-v1', source_id, profile_id, request_id)
    with store.engine.connect() as connection:
        if (connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == profile_id)).scalar_one_or_none() is None
                or connection.execute(select(m.company_sources.c.id).where(
                    m.company_sources.c.id == source_id)).scalar_one_or_none() is None):
            raise ValueError('MONITOR_VERIFY_REQUEST_NOT_FOUND')
        admission_row = connection.execute(select(m.audit).where(
            m.audit.c.id == request_id_key, m.audit.c.entity_id == source_id,
            m.audit.c.action == 'COMPANY_SOURCE_VERIFY_REQUEST')).mappings().one_or_none()
        if admission_row is None:
            raise ValueError('MONITOR_VERIFY_REQUEST_NOT_FOUND')
        payload = admission_row['payload']
        if not isinstance(payload, dict) or not isinstance(payload.get('operation_id'), str):
            raise ValueError('MONITOR_VERIFY_REQUEST_INVALID')
        operation_id = payload['operation_id']
        admission = _validate_verify_admission(admission_row, source_id, operation_id)
        if admission['profile_id'] != profile_id or admission['request_id'] != request_id:
            raise ValueError('MONITOR_VERIFY_REQUEST_NOT_FOUND')
        operation_row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id, m.operations.c.kind == 'COMPANY_SOURCE_REFRESH',
            m.operations.c.entity_id == source_id)).mappings().one_or_none()
        if operation_row is None:
            raise ValueError('MONITOR_VERIFY_OPERATION_INVALID')
        operation = dict(operation_row)
        try:
            _, spec = _validated_verify_authority(connection, operation)
        except (TypeError, KeyError, ValueError):
            raise ValueError('MONITOR_VERIFY_OPERATION_INVALID') from None
        if operation['state'] not in _VERIFY_OPERATION_STATES:
            raise ValueError('MONITOR_VERIFY_OPERATION_INVALID')
        result_row = connection.execute(select(m.audit.c.id).where(
            m.audit.c.id == _verify_result_id(source_id, profile_id, request_id),
            m.audit.c.entity_id == source_id, m.audit.c.action == 'COMPANY_SOURCE_VERIFIED'))\
            .scalar_one_or_none()
        result = _read_verify_receipt(
            connection, operation, spec, include_failure_reason=True)
        if result_row is not None and result is None:
            raise ValueError('MONITOR_VERIFY_RESULT_INVALID')
        readback = dict(profile_id=profile_id, source_id=source_id, request_id=request_id,
            operation_id=operation_id, operation_status=operation['state'],
            verification_status=result['status'] if result else None,
            error_category=result['error_code'] if result else None)
        if result and 'failure_reason' in result:
            readback['failure_reason'] = result['failure_reason']
        return readback


def _refresh_receipt_observation(payload, operation, source):
    """Validate an optional refresh endpoint observation, returning (valid, value)."""
    if not isinstance(payload, Mapping):
        return False, None
    if 'feed_declaration' in payload and not _valid_feed_declaration_receipt(
            payload.get('feed_declaration')):
        return False, None
    if 'ats_endpoint_observation' not in payload:
        return True, None
    observation = payload.get('ats_endpoint_observation')
    params = operation.get('params') if isinstance(operation, Mapping) else None
    profile_ids = params.get('profile_ids') if isinstance(params, Mapping) else None
    if (not isinstance(operation, Mapping) or not isinstance(params, Mapping)
            or not isinstance(profile_ids, list) or not profile_ids
            or any(not isinstance(item, str) or not item or item != item.strip()
                   or len(item) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in item)
                   for item in profile_ids)
            or not isinstance(source, Mapping)
            or not isinstance(observation, Mapping)):
        return False, None
    profile_id = observation.get('profile_id')
    if profile_id not in profile_ids:
        return False, None
    if (not validate_endpoint_observation(
            observation,
            expected_role=ROLE_REFRESH_JOB_FEED,
            source_id=operation.get('entity_id'),
            company_id=source.get('company_id'),
            profile_id=profile_id,
            operation_id=operation.get('id'),
            source_version=source_version(source),
            monitoring_revision=params.get('monitoring_revision'))
            or endpoint_url_provider(source.get('endpoint')) != observation.get('provider')):
        return False, None
    return True, dict(observation)


def read_refresh_endpoint_observation(store, source_id, operation_id):
    """Read and strictly validate the persisted refresh endpoint observation."""
    if (not isinstance(source_id, str) or not source_id or not isinstance(operation_id, str)
            or not operation_id):
        raise ValueError('MONITOR_REFRESH_REQUEST_INVALID')
    with store.engine.connect() as connection:
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.kind == 'COMPANY_SOURCE_REFRESH',
            m.operations.c.entity_id == source_id)).mappings().one_or_none()
        if operation is None:
            raise ValueError('MONITOR_REFRESH_OPERATION_INVALID')
        operation = dict(operation)
        payload = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.action == 'COMPANY_SOURCE_REFRESHED',
            m.audit.c.entity_id == source_id,
            m.audit.c.payload['company_source_id'].as_string() == source_id,
            m.audit.c.payload['operation_id'].as_string() == operation_id)).scalar_one_or_none()
        if payload is None:
            raise ValueError('MONITOR_REFRESH_RECEIPT_NOT_FOUND')
        source = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id)).mappings().one_or_none()
        valid, observation = _refresh_receipt_observation(
            payload, operation, dict(source) if source is not None else None)
        if not valid:
            raise ValueError('MONITOR_REFRESH_RECEIPT_INVALID')
        return observation


def _verify_company_source(store, operation, check):
    """Verify a saved source in isolation; this branch has no import or health writes."""
    source_id = operation.get('entity_id')
    try:
        with store.engine.connect() as c:
            admission, spec = _validated_verify_authority(c, operation)
            saved = _read_verify_receipt(c, operation, spec)
            if saved is not None:
                return saved

        def authorized():
            check()
            with store.engine.connect() as c:
                return _authorize(c, operation)

        source, monitor = authorized()
        if source_version(source) != spec['source_version']:
            raise PublicFetchError('MONITOR_SOURCE_VERSION_CONFLICT')
        policy = MonitoringPolicy.from_row(monitor)
        if operation['params'].get('monitoring_policy') != policy.as_dict():
            raise PublicFetchError('MONITOR_POLICY_CHANGED')
        available = False
        outcome, code = 'ENDPOINT_UNAVAILABLE', None
        ats_observation = None
        ats_endpoint_observation = None
        ats_endpoint_redirected = False
        verify_feed_declaration = None
        failure_reason = None
        try:
            with closing(PublicCompanyClient(source['career_url'], check=authorized,
                    total_timeout=_verify_fetch_timeout(), policy=policy,
                    reserve_rate=lambda delay, deadline, wait: reserve_request(
                        store, operation, delay, deadline, wait))) as client:
                careers = client.get(source['career_url'])
                careers_valid = _url(str(careers.url), 'CAREER_URL') == source['career_url']
                if not careers_valid:
                    outcome, code = 'ENDPOINT_UNAVAILABLE', 'ENDPOINT_UNAVAILABLE'
                    failure_reason = 'MONITOR_CAREER_URL_CHANGED'
                else:
                    if _is_board_source(source):
                        detected = _safe_detect_career_ats(careers)
                    else:
                        detected = detect_ats(str(careers.url), careers.text,
                            redirect_chain=[str(response.url) for response in getattr(careers, 'history', ())])
                    if detected is not None:
                        ats_observation = _verify_career_ats_observation(
                            detected, careers, source, operation, spec)
                if careers_valid and _is_board_source(source):
                    try:
                        _validate_board_career_identity(careers, detected, source)
                        _validate_board_endpoint(store, operation, source, policy, authorized)
                        available, outcome = True, 'ENDPOINT_AVAILABLE'
                    except PublicFetchError as failure:
                        failure_reason = failure.code
                elif (careers_valid and outcome == 'ENDPOINT_UNAVAILABLE'
                        and source['collection_strategy'] == 'PUBLIC_HTML'):
                    feeds = machine_readable_job_endpoints(str(careers.url), careers.text)
                    media_type = (careers.headers.get('content-type') or '').split(';', 1)[0].strip().casefold()
                    if feeds or detected.status != 'NO_MATCH' or source['endpoint'] != source['career_url']:
                        outcome, code = 'ENDPOINT_UNAVAILABLE', 'ENDPOINT_UNAVAILABLE'
                        failure_reason = 'COMPANY_JOB_FEED_STRATEGY_INVALID'
                    elif media_type not in {'text/html', 'application/xhtml+xml'}:
                        outcome, code = 'ENDPOINT_UNAVAILABLE', 'ENDPOINT_UNAVAILABLE'
                        failure_reason = 'COMPANY_STRUCTURED_HTML_INVALID'
                    else:
                        with store.engine.connect() as c:
                            company_name = c.execute(select(m.companies.c.name).where(
                                m.companies.c.id == source['company_id'])).scalar_one_or_none()
                        parse_structured_html_jobs(careers.text, str(careers.url), company_name)
                        available, outcome = True, 'ENDPOINT_AVAILABLE'
                elif careers_valid and outcome == 'ENDPOINT_UNAVAILABLE':
                    feeds = machine_readable_job_endpoints(
                        str(careers.url), careers.text, include_provenance=True)
                    matched_feed = next(
                        (feed for feed in feeds
                         if _url(feed['url'], 'ENDPOINT') == source['endpoint']
                         and feed['strategy'] == source['collection_strategy']),
                        None,
                    )
                    if matched_feed is None:
                        outcome, code = 'ENDPOINT_UNAVAILABLE', 'ENDPOINT_UNAVAILABLE'
                        failure_reason = 'MONITOR_FEED_CHANGED'
                    else:
                        if (_monitor_origin(source['endpoint'])
                                != _monitor_origin(source['career_url'])):
                            raise PublicFetchError('REDIRECT_BLOCKED')
                        response = client.get(source['endpoint'])
                        # PublicCompanyClient constrains each redirect to the
                        # authorized origin and hop limit. A successful changed
                        # same-origin final URL is a valid feed, but only a
                        # review-only observation; it never changes the source.
                        final_endpoint = _url(str(response.url), 'ENDPOINT')
                        if _monitor_origin(final_endpoint) != _monitor_origin(source['endpoint']):
                            raise PublicFetchError('REDIRECT_BLOCKED')
                        ats_endpoint_redirected = final_endpoint != source['endpoint']
                        parse_public_job_feed(response.text, source['collection_strategy'])
                        verify_feed_declaration = _feed_declaration_admission(
                            matched_feed, response, authorized)
                        available, outcome = True, 'ENDPOINT_AVAILABLE'
                        ats_endpoint_observation = _verify_endpoint_ats_observation(
                            detected, response, source, operation, spec)
        except (OperationCancelled,):
            raise
        except Exception as failure:
            code = getattr(failure, 'code', None)
            if (isinstance(failure, PublicFetchError) and isinstance(code, str)
                    and code.replace('_', '').isalnum() and len(code) <= 80):
                failure_reason = code
            else:
                error_name = type(failure).__name__
                failure_reason = (error_name if error_name.replace('_', '').isalnum()
                                  and len(error_name) <= 80 else 'VERIFY_FAILED')
            outcome, code = 'ENDPOINT_UNAVAILABLE', 'ENDPOINT_UNAVAILABLE'
        check()
        with store.engine.begin() as c:
            _begin(c)
            source = _source(c, source_id, lock=True)
            current = _monitor(c, source_id, lock=True)
            _authorize(c, operation, lock_operation=True)
            if source_version(source) != spec['source_version']:
                raise PublicFetchError('MONITOR_SOURCE_VERSION_CONFLICT')
            # SQLite BEGIN IMMEDIATE and the source row lock on PostgreSQL
            # serialize the read/receipt-write sequence per configured source.
            if available:
                consecutive_failures = 0
                code = None
            else:
                previous_failures = _previous_verify_failure_count(c, source_id, spec)
                consecutive_failures = min(previous_failures + 1, 2)
                if consecutive_failures >= 2:
                    outcome, code = 'ENDPOINT_CHANGED', 'MONITOR_FEED_CHANGED'
                else:
                    outcome, code = 'ENDPOINT_UNAVAILABLE', 'ENDPOINT_UNAVAILABLE'
                ats_observation = None
                ats_endpoint_observation = None
                ats_endpoint_redirected = False
                verify_feed_declaration = None
            payload = dict(version=1, company_source_id=source_id, operation_id=operation['id'],
                profile_id=spec['profile_id'], request_id=spec['request_id'],
                source_version=spec['source_version'], monitoring_revision=spec['monitoring_revision'],
                fingerprint=spec['fingerprint'], prior_operation_id=spec['prior_operation_id'],
                prior_status=spec['prior_status'], prior_operation_state=spec['prior_operation_state'],
                prior_operation_attempt_count=spec['prior_operation_attempt_count'],
                result=outcome, error_code=code,
                consecutive_verification_failures=consecutive_failures)
            if not available and failure_reason:
                payload['failure_reason'] = failure_reason
            if ats_endpoint_redirected:
                payload['ats_endpoint_redirected'] = True
            if verify_feed_declaration is not None:
                payload['feed_declaration'] = verify_feed_declaration
            response = dict(source_id=source_id, operation_id=operation['id'],
                profile_id=spec['profile_id'], request_id=spec['request_id'],
                status=outcome, error_code=code)
            if ats_observation is not None and _valid_verify_ats_observation(
                    ats_observation, operation, spec, source):
                payload['ats_observation'] = ats_observation
            if ats_endpoint_observation is not None and _valid_verify_ats_observation(
                    ats_endpoint_observation, operation, spec, source,
                    role=ROLE_JOB_FEED_ENDPOINT):
                payload['ats_endpoint_observation'] = ats_endpoint_observation
            existing = _read_verify_receipt(c, operation, spec)
            if existing is not None:
                return existing
            c.execute(m.audit.insert().values(id=_verify_result_id(source_id, spec['profile_id'], spec['request_id']),
                entity_id=source_id, action='COMPANY_SOURCE_VERIFIED', payload=payload, timestamp=now()))
            restored = c.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.id == current['id'],
                m.company_source_monitoring.c.operation_id == operation['id'],
                m.company_source_monitoring.c.revision == spec['monitoring_revision'],
                m.company_source_monitoring.c.status == spec['prior_status']).values(
                    operation_id=spec['prior_operation_id'], updated_at=now()))
            if restored.rowcount != 1:
                raise PublicFetchError('MONITOR_OPERATION_SUPERSEDED')
        return response
    except ValueError as failure:
        raise PublicFetchError(str(failure) if str(failure).isidentifier() else 'MONITOR_VERIFY_INVALID') from None


def _feed_declaration_admission(feed, response, check=None):
    """Verify one declared employer feed against its bounded HTTP response."""
    if not isinstance(feed, dict) or "declaration" not in feed:
        return None
    headers = getattr(response, "headers", None)
    response_media_type = None
    try:
        if headers is not None:
            response_media_type = headers.get("content-type")
            if response_media_type is None:
                for key, value in headers.items():
                    if str(key).casefold() == "content-type":
                        response_media_type = value
                        break
    except (AttributeError, TypeError):
        response_media_type = None
    external_documentation_body = None
    external_documentation_url = None
    external_documentation_redirect_chain = None
    declaration = feed.get("declaration")
    declared_documentation_url = (
        declaration.get("external_documentation_url")
        if isinstance(declaration, dict) else None)
    if (isinstance(declared_documentation_url, str)
            and _external_documentation_url_reason(declared_documentation_url) is None):
        try:
            documentation_response = _fetch_external_feed_documentation(
                declared_documentation_url, check or (lambda: None))
            external_documentation_body = documentation_response.text
            external_documentation_url = str(
                getattr(documentation_response, "url", "") or "") or None
            external_documentation_redirect_chain = [
                str(getattr(hop, "url", "") or "")
                for hop in getattr(documentation_response, "history", ())
            ]
        except (PublicFetchError, ValueError):
            pass
    admission = documented_feed_admission(
        feed,
        body=response.text,
        response_media_type=response_media_type,
        final_url=str(getattr(response, "url", "") or "") or None,
        external_documentation_body=external_documentation_body,
        external_documentation_url=external_documentation_url,
        external_documentation_redirect_chain=external_documentation_redirect_chain,
    )
    declaration = admission["feed"].get("declaration")
    if not _valid_feed_declaration_receipt(declaration):
        return None
    return declaration


def _fetch_external_feed_documentation(documentation_url, check):
    """Fetch explicitly linked documentation through the public GET client."""
    with closing(PublicCompanyClient(documentation_url, check=check, total_timeout=10)) as client:
        return client.get(documentation_url)


def refresh_company_source(store, operation, check=None):
    check = check or (lambda: None)
    if not isinstance(operation.get('params'), dict):
        raise PublicFetchError('MONITOR_OPERATION_PARAMS_INVALID')
    with store.engine.connect() as c:
        admitted = _find_verify_admission(c, operation.get('entity_id'), operation.get('id')) is not None
    if admitted or _verify_marker(operation):
        return _verify_company_source(store, operation, check)
    source_id = operation['entity_id']
    params = operation['params']
    profiles = [
        profile_id for profile_id in params.get('profile_ids', ())
        if isinstance(profile_id, str) and profile_id
    ]
    source = None
    imported = False
    import_attempted = False
    network_started = False
    feed_attempted = False
    board_revalidation = False
    available = None
    career_detection = None
    endpoint_response = None
    refresh_feed_declaration = None
    authorization_rejected = False
    client = None
    def authorized():
        nonlocal authorization_rejected
        check()
        try:
            with store.engine.connect() as c:
                return _authorize(c, operation)
        except (ValueError, PublicFetchError):
            authorization_rejected = True
            raise
    try:
        # The durable receipt closes the import-commit / worker-acknowledgment gap.
        with store.engine.connect() as c:
            monitor = _monitor(c, source_id)
            if monitor and monitor['completed_operation_id'] == operation['id']:
                return
        source, monitor = authorized()
        with store.engine.begin() as c:
            _begin(c)
            _source(c, source_id, lock=True)
            _monitor(c, source_id, lock=True)
            _authorize(c, operation)
            c.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == source_id)
                .values(last_attempt=now(), updated_at=now()))
        started_monotonic = _monotonic_clock()
        policy = MonitoringPolicy.from_row(monitor)
        if params.get('monitoring_policy', policy.as_dict()) != policy.as_dict():
            raise PublicFetchError('MONITOR_POLICY_CHANGED')
        with closing(PublicCompanyClient(source['career_url'], check=authorized, total_timeout=_verify_fetch_timeout(),
                     policy=policy, reserve_rate=lambda delay, deadline, wait: reserve_request(store, operation, delay, deadline, wait))) as client:
            network_started = True
            careers = client.get(source['career_url'])
            if _url(str(careers.url), 'CAREER_URL') != source['career_url']:
                raise PublicFetchError('MONITOR_CAREER_URL_CHANGED')
            career_detection = _safe_detect_career_ats(careers)
            if _is_board_source(source):
                detected = career_detection
                _validate_board_career_identity(careers, detected, source)
                _validate_board_endpoint(store, operation, source, policy, authorized)
                available = True
                board_revalidation = True
                items = ()
                reports = None
            elif source['collection_strategy'] == 'PUBLIC_HTML':
                if source['endpoint'] != source['career_url']:
                    raise PublicFetchError('MONITOR_FEED_CHANGED')
                feeds = machine_readable_job_endpoints(str(careers.url), careers.text)
                # A newly appeared higher-precedence endpoint never silently
                # retargets an existing monitored source.
                if feeds:
                    raise PublicFetchError('MONITOR_FEED_CHANGED')
                feed_attempted = True
                media_type = (careers.headers.get('content-type') or '').split(';', 1)[0].strip().casefold()
                if media_type not in {'text/html', 'application/xhtml+xml'}:
                    raise PublicFetchError('COMPANY_STRUCTURED_HTML_MEDIA_TYPE_INVALID')
                with store.engine.connect() as c:
                    company_name = c.execute(select(m.companies.c.name).where(
                        m.companies.c.id == source['company_id'])).scalar_one_or_none()
                try:
                    items = parse_structured_html_jobs(careers.text, str(careers.url), company_name)
                except ValueError as invalid:
                    code = str(invalid)
                    if not code.startswith('COMPANY_STRUCTURED_HTML_'):
                        raise
                    raise PublicFetchError(_lost_html_code(careers, code)) from None
                available = True
                reports = None
            else:
                feeds = machine_readable_job_endpoints(
                    str(careers.url), careers.text, include_provenance=True)
                matched_feed = next(
                    (feed for feed in feeds
                     if _url(feed['url'], 'ENDPOINT') == source['endpoint']
                     and feed['strategy'] == source['collection_strategy']),
                    None,
                )
                if matched_feed is None:
                    raise PublicFetchError(_lost_feed_code(careers))
                feed_attempted = True
                response = client.get(source['endpoint'])
                available = True
                if _url(str(response.url), 'ENDPOINT') != source['endpoint']:
                    raise PublicFetchError('MONITOR_FEED_CHANGED')
                items = parse_public_job_feed(response.text, source['collection_strategy'])
                refresh_feed_declaration = _feed_declaration_admission(
                    matched_feed, response, authorized)
                endpoint_response = response
                from services.company_discovery.application_links import sample_feed_links
                reports = sample_feed_links(items, source['collection_strategy'], source['endpoint'], client, check=authorized)
        if board_revalidation:
            with store.engine.begin() as c:
                _begin(c)
                current_source = _source(c, source_id, lock=True)
                current = _monitor(c, source_id, lock=True)
                _authorize(c, operation, lock_operation=True)
                if source_version(current_source) != source_version(source):
                    raise PublicFetchError('MONITOR_SOURCE_VERSION_CONFLICT')
                stamp = now()
                instant = _instant(stamp)
                duration_ms = _monotonic_elapsed_ms(started_monotonic, _monotonic_clock())
                changed = c.execute(update(m.company_source_monitoring).where(
                    m.company_source_monitoring.c.id == source_id,
                    m.company_source_monitoring.c.operation_id == operation['id'],
                    m.company_source_monitoring.c.revision == params.get('monitoring_revision')).values(
                        status='HEALTHY', last_error=None, failure_count=0,
                        completed_operation_id=operation['id'],
                        last_collection_duration_ms=duration_ms,
                        last_collection_new_postings=None,
                        last_collection_duplicates=None,
                        next_due=next_due(current, instant).isoformat(), updated_at=stamp))
                if changed.rowcount != 1:
                    raise PublicFetchError('MONITOR_OPERATION_SUPERSEDED')
                c.execute(update(m.company_sources).where(
                    m.company_sources.c.id == source_id).values(last_validation=stamp))
                store._audit(c, source_id, 'COMPANY_SOURCE_REFRESHED', dict(
                    company_source_id=source_id, operation_id=operation['id'],
                    jobs_enumerated=None, duration_ms=duration_ms,
                    new_postings=None, duplicates=None, revalidation=True))
            return None
        profiles = params['profile_ids']
        if not params.get('manual'):
            with store.engine.connect() as c:
                profiles = sorted(set(profiles) & set(_profiles(c)))
        if not profiles:
            raise PublicFetchError('MONITOR_SEARCH_PAUSED')
        refresh_observation = None
        if endpoint_response is not None and career_detection is not None:
            candidate_observation = produce_endpoint_observation(
                role=ROLE_REFRESH_JOB_FEED,
                page_detection=career_detection,
                response=endpoint_response,
                authorized_url=source['endpoint'],
                source_id=source_id,
                company_id=source['company_id'],
                profile_id=profiles[0],
                operation_id=operation['id'],
                source_version=source_version(source),
                monitoring_revision=params.get('monitoring_revision'),
            )
            if (candidate_observation is not None and validate_endpoint_observation(
                    candidate_observation,
                    expected_role=ROLE_REFRESH_JOB_FEED,
                    source_id=source_id,
                    company_id=source['company_id'],
                    profile_id=profiles[0],
                    operation_id=operation['id'],
                    source_version=source_version(source),
                    monitoring_revision=params.get('monitoring_revision'))):
                refresh_observation = candidate_observation
        def import_guard(connection):
            _lock_import_authority(connection, operation)
            if not params.get('manual'):
                # Serialize pause/scope edits with the matches they authorize.
                # Every selected profile needs authority, not just one survivor.
                rows = connection.execute(select(m.search_profiles).where(
                    m.search_profiles.c.profile_id.in_(profiles))
                    .order_by(m.search_profiles.c.id).with_for_update()).mappings()
                eligible = {row['profile_id'] for row in rows if row['enabled'] and not row['source_ids']}
                if not set(profiles).issubset(eligible):
                    raise ValueError('MONITOR_SEARCH_PROFILE_CHANGED')
        batch_counts = {}

        def _nonnegative_count(value):
            return value if type(value) is int and value >= 0 else None

        def imported_receipt(connection):
            stamp = now()
            instant = _instant(stamp)
            # Manual refreshes do not grant recurring search permission.
            learned = source_schedule_learning(
                connection, {source_id: monitor['poll_interval']}, _profiles(connection), at=instant)
            interval = learned[source_id]['effective_seconds'] if source_id in learned else None
            duration_ms = _monotonic_elapsed_ms(started_monotonic, _monotonic_clock())
            new_postings = _nonnegative_count(batch_counts.get('new_postings'))
            # parse_public_job_feed (PUBLIC_JSON, RSS) preserves identical repeats;
            # parse_structured_html_jobs (PUBLIC_HTML) collapses them before import.
            duplicates = (_nonnegative_count(batch_counts.get('duplicates'))
                          if source['collection_strategy'] in {'PUBLIC_JSON', 'RSS'} else None)
            c_values = dict(status='HEALTHY', last_error=None, failure_count=0,
                completed_operation_id=operation['id'],
                last_collection_duration_ms=duration_ms,
                last_collection_new_postings=new_postings,
                last_collection_duplicates=duplicates,
                next_due=next_due(monitor, instant, interval=interval).isoformat(), updated_at=stamp)
            connection.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == source_id).values(**c_values))
            connection.execute(update(m.company_sources).where(m.company_sources.c.id == source_id).values(last_validation=stamp))
            refresh_payload = dict(
                company_source_id=source_id, operation_id=operation['id'],
                jobs_enumerated=len(items), duration_ms=duration_ms,
                new_postings=new_postings, duplicates=duplicates)
            if refresh_observation is not None:
                refresh_payload['ats_endpoint_observation'] = refresh_observation
            if refresh_feed_declaration is not None:
                refresh_payload['feed_declaration'] = refresh_feed_declaration
            store._audit(connection, source_id, 'COMPANY_SOURCE_REFRESHED', refresh_payload)
        from services.discovery.company_feed import import_company_feed_jobs
        import_attempted = True
        import_company_feed_jobs(store, company_id=source['company_id'], source_id=source_id,
            provider=source['provider'], tenant=source['tenant'], endpoint=source['endpoint'],
            strategy=source['collection_strategy'], items=items, profile_id=profiles[0],
            check=check, fetch_available=True, link_reports=reports,
            import_guard=import_guard, import_receipt=imported_receipt, extra_profile_ids=profiles[1:],
            batch_counts=batch_counts)
        imported = True
        try:  # Advisory ranking must never fail a completed collection.
            from services.company_discovery.source_priority import recompute_source_priorities
            for profile_id in profiles:
                recompute_source_priorities(store, profile_id, source_ids=[source_id])
        except Exception:
            pass
    except Exception as failure:
        code = failure.code if isinstance(failure, PublicFetchError) else str(failure) if isinstance(failure, ValueError) and str(failure).isidentifier() else type(failure).__name__
        structural = (code in (_BOARD_STRUCTURAL_CODES | {
            'MONITOR_CAREER_URL_CHANGED', 'MONITOR_ATS_IDENTITY_CHANGED',
            'COMPANY_JOB_FEED_INVALID', 'COMPANY_JOB_FEED_STRATEGY_INVALID', 'REDIRECT_BLOCKED'})
                      or code.startswith('COMPANY_STRUCTURED_HTML_')
                      or isinstance(failure, HTTPStatusError) and failure.status_code in {404,410})
        retryable = (isinstance(failure, HTTPStatusError) and failure.status_code >= 500) or code in {
            'NETWORK_FAILED', 'TRANSPORT_TRANSIENT', 'FETCH_DEADLINE',
            'DNS_TIMEOUT', 'DNS_FAILED', 'DNS_BUSY', 'DNS_EMPTY',
        }
        if not imported:
            with store.engine.begin() as c:
                _begin(c)
                current_source = _source(c, source_id, lock=True)
                current = _monitor(c, source_id, lock=True)
                live = c.execute(select(m.operations).where(m.operations.c.id == operation['id']).with_for_update()).mappings().one()
                if (current and current['operation_id'] == operation['id'] and current['revision'] == params.get('monitoring_revision')
                        and live['attempt_count'] == operation['attempt_count'] and live['state'] == 'RUNNING'):
                    cancelled = isinstance(failure, OperationCancelled) or live['cancel_requested']
                    deferred = code in {'MONITOR_RATE_DEFERRED', COMPANY_PAUSED_CODE}
                    failures = current['failure_count'] + (0 if cancelled or deferred else 1)
                    if cancelled or deferred:
                        state = 'IDLE'
                    elif structural:
                        state = 'REDISCOVERY_REQUIRED'
                    elif retryable:
                        state = ('IDLE' if failures < MAX_RETRYABLE_SOURCE_FAILURES
                                 else 'FAILED')
                    else:
                        state = 'BLOCKED'
                    rediscovery = None
                    rediscovery_due = structural or (retryable and failures == MAX_RETRYABLE_SOURCE_FAILURES)
                    if rediscovery_due:
                        try:
                            rediscovery = _enqueue_rediscovery(
                                c, current_source, current, operation['id'],
                                profile_ids=profiles,
                            )
                        except (ValueError, PublicFetchError):
                            state = 'BLOCKED'
                    stamp = now()
                    if (network_started and not import_attempted and not cancelled and not authorization_rejected
                            and (not code.startswith('MONITOR_') or structural)):
                        from services.company_discovery.quality import record_observation
                        observed_available = False if feed_attempted and (isinstance(failure, HTTPStatusError) or retryable) else available
                        record_observation(c, company_source_id=source_id, source_endpoint=source['endpoint'],
                            succeeded=False, available=observed_available, error_code=code)
                    if (code == 'REDIRECT_BLOCKED' and client is not None
                            and not cancelled and not authorization_rejected):
                        from services.company_discovery.redirect_detection import blocked_redirect_detection
                        detection = blocked_redirect_detection(client, current_source['career_url'])
                        if detection is not None:
                            detection['company_source_id'] = source_id
                            store._audit(c, current_source['company_id'],
                                         'COMPANY_ATS_DETECTION_REVIEW', detection)
                    c.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == source_id).values(
                        status=state, last_error=code[:128], failure_count=failures,
                        rediscovery_operation_id=rediscovery,
                        next_due=max(next_due(current, _instant(stamp), failures=failures),
                                     _instant(current['request_not_before']) if current['request_not_before'] else _instant(stamp)).isoformat(), updated_at=stamp))
                    store._audit(c, source_id, 'COMPANY_SOURCE_REFRESH_FAILED', dict(company_source_id=source_id,
                        operation_id=operation['id'], error_code=code, status=state, rediscovery_operation_id=rediscovery))
        if isinstance(failure, ValueError):
            raise PublicFetchError(code) from None
        raise
