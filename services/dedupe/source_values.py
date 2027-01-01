"""Resolve already-attached posting values without promoting inferred authority."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from math import isfinite
from urllib.parse import urlsplit

from sqlalchemy import func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.persistence import models as m
from packages.persistence.store import identity, upsert
from services.company_discovery.domains import VERIFIED_METHODS, is_aggregator_domain, normalize_domain
from services.company_discovery.quality import company_source_quality
from services.company_discovery.sources import _url
from services.dedupe.policy import SOURCE_AUTHORITY


BUNDLE_FIELDS = ('title', 'description', 'skills', 'location', 'remote_type', 'attributes')
LIFECYCLE_FIELDS = ('first_seen_at', 'last_seen_at', 'last_collected_at')
PROMOTED_ATTRIBUTE_FIELDS = (
    'normalized_title', 'title_family', 'description_html', 'responsibilities',
    'required_qualifications', 'preferred_qualifications', 'employment_type',
    'experience_level', 'salary_min', 'salary_max', 'salary_currency',
    'salary_period', 'salary_source', 'city', 'state', 'country',
    'remote_regions', 'reported_posted_at', 'expires_at',
)


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def lock_candidate_job(connection, values):
    upsert(connection, m.jobs, values)
    current = connection.execute(select(m.jobs).where(m.jobs.c.id == values['id']).with_for_update()).mappings().one()
    if current['company_id'] != values['company_id'] or current['requisition'] != values['requisition']:
        raise ValueError('SOURCE_VALUE_CANONICAL_IDENTITY_MISMATCH')
    return dict(current)


def record_candidate(connection, *, posting_id, company_source_id, observation_id, normalized):
    """Capture normalized values only alongside their exact committed source evidence."""
    posting = connection.execute(select(m.postings).where(m.postings.c.id == posting_id)).mappings().one()
    job = connection.execute(select(m.jobs).where(m.jobs.c.id == posting['job_id'])).mappings().one()
    source = connection.execute(select(m.company_sources).where(m.company_sources.c.id == company_source_id)).mappings().one()
    observation = connection.execute(select(m.source_quality_observations).where(
        m.source_quality_observations.c.id == observation_id)).mappings().one()
    values = deepcopy(normalized)
    if set(values) != set(BUNDLE_FIELDS) | {'requisition'} or not isinstance(values['attributes'], dict):
        raise ValueError('SOURCE_VALUE_BUNDLE_INVALID')
    attrs = values['attributes']
    if (source['company_id'] != job['company_id']
            or attrs.get('provider') != source['provider'] or attrs.get('tenant') != source['tenant']
            or _url(posting['source_url'], 'ENDPOINT') != source['endpoint']
            or _url(attrs.get('source_endpoint'), 'ENDPOINT') != source['endpoint']):
        raise ValueError('SOURCE_VALUE_IDENTITY_MISMATCH')
    if observation['source_endpoint'] != source['endpoint'] or not observation['succeeded'] or not (
        observation['company_source_id'] == source['id'] or
        (source['collector_source_id'] is not None and
         observation['configured_source_id'] == source['collector_source_id'])):
        raise ValueError('SOURCE_VALUE_OBSERVATION_MISMATCH')
    if attrs.get('source_id') not in {source['id'], source['collector_source_id']}:
        raise ValueError('SOURCE_VALUE_IDENTITY_MISMATCH')
    previous_capture = connection.execute(select(m.posting_value_candidates.c.first_party_observed).where(
        m.posting_value_candidates.c.quality_observation_id == observation_id).limit(1)).mappings().first()
    if previous_capture is None:
        _, _, first_party_observed = _authority_details(connection, {**source,
            'endpoint': _url(attrs['source_endpoint'], 'ENDPOINT'),
            'provider': attrs['provider'], 'tenant': attrs['tenant'],
            'collector_source_id': observation['configured_source_id'] or source['collector_source_id']})
    else:
        # A source observation can produce revised candidate bundles on replay;
        # its first capture-time trust result remains the authority for all of them.
        first_party_observed = previous_capture['first_party_observed']
    observed_at = _canonical_observed_at(observation['observed_at'])
    # Import timestamps belong to the canonical lifecycle, not the source's claims.
    for key in (*LIFECYCLE_FIELDS, 'source_resolution', 'field_provenance'):
        attrs.pop(key, None)
    application_url = posting['application_url'] or ''
    if application_url:
        _url(application_url, 'APPLICATION_URL', required=True)
    checksum = hashlib.sha256(_json(posting['raw']).encode()).hexdigest()
    snapshot_id = identity(posting_id, checksum)
    snapshot = connection.execute(select(m.posting_snapshots).where(
        m.posting_snapshots.c.id == snapshot_id, m.posting_snapshots.c.posting_id == posting_id)).mappings().one()
    if snapshot['sha256'] != checksum:
        raise ValueError('SOURCE_VALUE_SNAPSHOT_MISMATCH')
    candidate_id = identity('posting-value', posting_id, snapshot_id, company_source_id, observation_id, _json(values))
    candidate = dict(id=candidate_id, posting_id=posting_id,
        posting_snapshot_id=snapshot_id, company_source_id=company_source_id,
        quality_observation_id=observation_id, observed_at=observed_at,
        first_party_observed=first_party_observed,
        normalized=values, application_url=application_url)
    insert = {'postgresql': postgres_insert, 'sqlite': sqlite_insert}[connection.dialect.name]
    connection.execute(insert(m.posting_value_candidates).values(**candidate).on_conflict_do_nothing())
    from services.discovery.lifecycle import observe_candidate
    observe_candidate(connection, candidate_id)
    return candidate_id


def _observed_instant(value):
    """Parse one persisted observation timestamp as an aware UTC instant."""
    if not isinstance(value, str):
        raise ValueError('SOURCE_VALUE_OBSERVATION_TIME_INVALID')
    try:
        timestamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('SOURCE_VALUE_OBSERVATION_TIME_INVALID') from None
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError('SOURCE_VALUE_OBSERVATION_TIME_INVALID')
    return timestamp.astimezone(timezone.utc)


def _canonical_observed_at(value):
    """Normalize a successful collection timestamp to UTC before indexed ordering."""
    return _observed_instant(value).isoformat()


def _authority_details(connection, source):
    """Return authority plus capture-time employer-source qualification."""
    parsed = urlsplit(source['endpoint'])
    collector_id = source['collector_source_id']
    from services.company_discovery.ats_provider_contracts import public_ats_provider_contract
    provider = source['provider']
    contract = public_ats_provider_contract(provider)
    if collector_id and contract is not None:
        collector = connection.execute(select(m.job_sources).where(m.job_sources.c.id == collector_id)).mappings().one()
        tenant = connection.execute(select(m.company_ats_tenants).where(
            m.company_ats_tenants.c.id == source['ats_tenant_id'])).mappings().one_or_none()
        if provider == 'greenhouse':
            exact_endpoint = (parsed.scheme == 'https' and parsed.netloc == 'boards-api.greenhouse.io'
                and parsed.path == f"/v1/boards/{source['tenant']}/jobs" and not parsed.query)
        else:
            from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
            try:
                exact_endpoint = source['endpoint'] == contract.build_endpoint(
                    source['tenant'], DEFAULT_SOURCE_ADAPTER_REGISTRY)
            except (TypeError, ValueError):
                exact_endpoint = False
        collector_identity_matches = (collector['provider'] == source['provider']
            and collector['tenant'] == source['tenant'] and exact_endpoint)
        collector_matches = collector['enabled'] and collector_identity_matches
        tenant_matches = (tenant and tenant['company_id'] == source['company_id']
            and tenant['provider'] == source['provider'] and tenant['tenant_identifier'] == source['tenant'])
        if (provider == 'greenhouse' and collector_identity_matches and tenant_matches
                and source['company_id'] == identity('greenhouse', source['tenant'])):
            return ('VERIFIED_ATS', ['Collected from the configured native Greenhouse API and matching board tenant.',
                                    'This verifies the ATS feed origin, not the employer domain or identity.'], None)
        if collector_matches and tenant_matches:
            from services.company_discovery.ats_enrollment import bound_company_source
            from services.company_discovery.public_client import PublicFetchError
            try:
                # The collector may deliberately retain an aggregator's employer
                # ID. Reuse its live domain/review authorization, then bind the
                # historical candidate to this exact source and endpoint.
                bound = bound_company_source(None, connection, collector)
            except (ValueError, PublicFetchError):
                bound = None
            if bound and all(bound[key] == source[key] for key in (
                    'id', 'company_id', 'provider', 'tenant', 'endpoint', 'collector_source_id')):
                return ('VERIFIED_ATS', [f"Collected from the exact {source['provider'].title()} inventory bound to this employer.",
                                        'The official-domain or user-reviewed binding is currently authorized.'], True)
    domain = normalize_domain(source['endpoint'])
    verified = connection.execute(select(m.company_domains).where(
        m.company_domains.c.company_id == source['company_id'], m.company_domains.c.domain == domain,
        m.company_domains.c.verified.is_(True))).mappings().all()
    if not is_aggregator_domain(domain) and any(row['verification_method'] in VERIFIED_METHODS and row['evidence'] for row in verified):
        return 'VERIFIED_EMPLOYER', ['Feed origin matches an independently verified domain for this company.'], True
    if is_aggregator_domain(domain):
        return 'AGGREGATOR', ['Source origin is a known aggregator domain.'], False
    return 'UNKNOWN', ['No qualifying independent source-authority evidence is stored.'], None


def _authority(connection, source):
    """Compatibility view for callers that need route/source authority only."""
    authority, evidence, _ = _authority_details(connection, source)
    return authority, evidence


def _freshness_metrics(connection, job_id):
    """Aggregate the full observation ledger, keyed by persisted company-source ID.

    Jobs without candidate history intentionally have unknown timestamps; the
    separate canonical lifecycle first_seen_at is not source-observation proof.
    """
    statement = select(
        m.posting_value_candidates.c.company_source_id,
        m.posting_value_candidates.c.observed_at,
        m.posting_value_candidates.c.first_party_observed,
    ).select_from(
        m.postings.join(m.posting_value_candidates,
                        m.posting_value_candidates.c.posting_id == m.postings.c.id)
    ).where(
        m.postings.c.job_id == job_id,
    ).execution_options(yield_per=500)
    first_by_source = {}
    first_party = None
    first_anywhere = None
    with connection.execute(statement) as result:
        for row in result.mappings():
            instant = _observed_instant(row['observed_at'])
            source_id = row['company_source_id']
            current = first_by_source.get(source_id)
            if current is None or instant < current[0]:
                first_by_source[source_id] = (instant, instant.isoformat())
            if first_anywhere is None or instant < first_anywhere[0]:
                first_anywhere = (instant, instant.isoformat())
            if row['first_party_observed'] is True and (first_party is None or instant < first_party[0]):
                first_party = (instant, instant.isoformat())
    by_source = {source_id: value[1] for source_id, value in sorted(first_by_source.items())}
    return {
        'first_seen_anywhere': first_anywhere[1] if first_anywhere else None,
        'first_seen_first_party': first_party[1] if first_party else None,
        'first_seen_by_source': by_source,
    }


def _refresh_match(connection, job, profile):
    if profile is None:
        return
    from services.discovery.matching import score_ordinary_match
    from services.matching.user_match_feedback import list_feedback_preferences_on
    feedback_preferences = list_feedback_preferences_on(
        connection, profile['id'],
    )["items"]
    explanation = score_ordinary_match(
        job, profile, feedback_preferences=feedback_preferences,
    )
    data = dict(id=identity(job['id'], profile['id'], profile['version']),
        job_id=job['id'], profile_id=profile['id'], profile_version=profile['version'], **explanation)
    statement = _match_upsert_statement(connection, data)
    affected_id = connection.execute(statement).scalar_one_or_none()
    score = explanation.get("score")
    if (affected_id == data["id"] and type(score) in (int, float)
            and isfinite(score)):
        from services.audit_history import record_match_scored
        record_match_scored(connection, profile['id'], job['id'], profile['version'])


def _match_upsert_statement(connection, data):
    values = select(*(literal(data[column.name], type_=column.type) for column in m.matches.c)).select_from(
        m.profiles).where(m.profiles.c.id == data['profile_id'],
            m.profiles.c.version == data['profile_version'])
    columns = list(m.matches.c)
    insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}.get(connection.dialect.name)
    if insert is None:
        raise ValueError("Unsupported persistence backend")
    return insert(m.matches).from_select(columns, values).on_conflict_do_update(
        index_elements=[m.matches.c.id],
        set_={column.name: getattr(insert(m.matches).excluded, column.name)
              for column in columns if column.name != 'id'}).returning(m.matches.c.id)


def _candidate_field_provenance(winner):
    """Describe promoted normalized values, without inventing raw paths/confidence.

    Source authority describes the independently checked origin, not the accuracy
    of individual fields. Exact normalized values remain in the immutable candidate;
    the snapshot is supporting source evidence, not a claim of verbatim extraction.
    """
    attrs = winner['normalized']['attributes']
    hostname = urlsplit(attrs['source_endpoint']).hostname or ''
    source = hostname if 0 < len(hostname) <= 80 else 'NORMALIZED_POSTING'
    evidence = dict(
        source=source, confidence=None, basis='NORMALIZED_CANDIDATE',
        candidate_id=winner['id'], posting_id=winner['posting_id'],
        posting_snapshot_id=winner['posting_snapshot_id'],
        company_source_id=winner['company_source_id'],
        quality_observation_id=winner['quality_observation_id'],
        source_endpoint=attrs['source_endpoint'], provider=attrs['provider'],
        source_authority=winner['authority'], observed_at=winner['observed_at'],
    )
    fields = {field: dict(evidence, normalized_field=field)
              for field in BUNDLE_FIELDS if field != 'attributes'}
    fields.update({field: dict(evidence, normalized_field='attributes.' + field)
                   for field in PROMOTED_ATTRIBUTE_FIELDS if field in attrs})
    if not attrs.get('normalized_title'):
        fields['normalized_title'] = dict(fields['title'], derivation='CANONICAL_TITLE_FALLBACK')
    # These are read-view aliases of the same promoted canonical values.
    fields['description_text'] = dict(fields['description'], derivation='CANONICAL_DESCRIPTION_TEXT')
    fields['location_text'] = dict(fields['location'], derivation='CANONICAL_LOCATION_TEXT')
    fields['application_url'] = {
        **evidence, 'basis': 'SELECTED_LISTING_URL',
        'candidate_field': 'application_url',
    }
    return fields


def resolve_job_values(connection, job_id, *, at, seen_at=None, profile=None,
                       merged_route_id=None):
    """Apply one whole candidate bundle, with source authority outranking quality."""
    job = dict(connection.execute(select(m.jobs).where(m.jobs.c.id == job_id).with_for_update()).mappings().one())
    from services.discovery.lifecycle import capture_revision, resolve_lifecycle
    ranked = select(m.posting_value_candidates, func.row_number().over(
        partition_by=m.posting_value_candidates.c.posting_id,
        order_by=(m.posting_value_candidates.c.observed_at.desc(), m.posting_value_candidates.c.id.desc())).label('rank'))
    ranked = ranked.join(m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id).where(m.postings.c.job_id == job_id).subquery()
    candidates = [dict(row) for row in connection.execute(select(ranked).where(ranked.c.rank == 1)).mappings()]
    if not candidates:
        return job
    capture_revision(connection, job, recorded_at=at,
                     observed_at=job['attributes'].get('last_seen_at'))
    for candidate in candidates:
        source = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == candidate['company_source_id'])).mappings().one()
        if source['company_id'] != job['company_id']:
            raise ValueError('SOURCE_VALUE_IDENTITY_MISMATCH')
        observation = connection.execute(select(m.source_quality_observations).where(
            m.source_quality_observations.c.id == candidate['quality_observation_id'])).mappings().one()
        original = candidate['normalized']['attributes']
        # A retargeted portal must not lend its new origin or collector identity
        # to a historical candidate. These fields were validated at capture.
        source = {**source, 'endpoint': _url(original['source_endpoint'], 'ENDPOINT'),
                  'provider': original['provider'], 'tenant': original['tenant'],
                  'collector_source_id': observation['configured_source_id']}
        authority, evidence = _authority(connection, source)
        quality = company_source_quality(connection, source, at=at)
        candidate.update(authority=authority, authority_evidence=evidence,
                         quality={'score': quality['score'], 'coverage': quality['coverage']},
                         effective_quality=None if quality['score'] is None else quality['score'] * quality['coverage'] / 100)
    winner = max(candidates, key=lambda row: (SOURCE_AUTHORITY[row['authority']],
        row['effective_quality'] if row['effective_quality'] is not None else -1,
        row['observed_at'], row['id']))
    attrs = deepcopy(winner['normalized']['attributes'])
    # Legacy candidates may predate capture-time filtering. Never let their
    # self-reported attribution shadow provenance derived by this resolver.
    attrs.pop('field_provenance', None)
    old_attrs = dict(job['attributes'])
    attrs.update({key: old_attrs.get(key) for key in LIFECYCLE_FIELDS})
    attrs['first_seen_at'] = old_attrs.get('first_seen_at') or at
    attrs['last_seen_at'] = seen_at or at
    attrs['last_collected_at'] = seen_at or at
    # These are durable derived summaries, never candidate-supplied values.
    # Rebuild them from the full observation history after every resolution so
    # winner changes and repeated polls cannot erase earlier source sightings.
    attrs.update(_freshness_metrics(connection, job_id))
    conflicts = [field for field in BUNDLE_FIELDS if field != 'attributes' and
                 len({_json(row['normalized'][field]) for row in candidates}) > 1]
    if len({_json({k:v for k,v in row['normalized']['attributes'].items() if k.startswith('salary_')}) for row in candidates}) > 1:
        conflicts.append('salary')
    old_resolution = old_attrs.get('source_resolution') or {}
    merged_route_id = merged_route_id or old_resolution.get('merged_route_id')
    normalized = winner['normalized']

    def exact_destination(item):
        return (item['provider'] == normalized['attributes']['provider']
                and item['tenant'] == normalized['attributes']['tenant']
                and item['requisition'] == normalized['requisition']
                and item['url'] == winner['application_url'])

    # Approved merges own a durable, read-only route set. Keep its reviewed
    # representative, or fall back to an exact destination if it was removed.
    merged = bool(merged_route_id)
    if merged:
        routes = connection.execute(select(m.routes).where(m.routes.c.job_id == job_id)
            .order_by(m.routes.c.id).with_for_update()).mappings().all()
        route = next((item for item in routes if item['id'] == merged_route_id), None)
        if route is None:
            route = next((item for item in routes if exact_destination(item)), None)
        if route is None and routes:
            route = routes[0]
        collector_owned_route = False
    else:
        # Only the canonical route created by these collectors may be updated.
        route = connection.execute(select(m.routes).where(m.routes.c.id == job_id,
            m.routes.c.job_id == job_id).with_for_update()).mappings().one_or_none()
        collector_owned_route = route is not None
    if not merged and winner['authority'] == 'VERIFIED_ATS' and (route is None or route['url'] != winner['application_url']):
        # A different enrolled board can win the job-value comparison without
        # retargeting the canonical route. Accept only its exact saved route.
        # A missing, ambiguous, or changed native destination still needs review.
        native_routes = connection.execute(select(m.routes).where(
            m.routes.c.job_id == job_id,
            m.routes.c.company_id == job['company_id'],
            m.routes.c.provider == normalized['attributes']['provider'],
            m.routes.c.tenant == normalized['attributes']['tenant'],
            m.routes.c.requisition == normalized['requisition'],
        ).limit(2).with_for_update()).mappings().all()
        if len(native_routes) == 1 and native_routes[0]['url'] == winner['application_url']:
            route = native_routes[0]
            collector_owned_route = False
    if route is None:
        # Imported/manual route IDs need not equal the canonical job ID. Preserve
        # an unambiguous existing route without granting the collector write ownership.
        routes = connection.execute(select(m.routes).where(m.routes.c.job_id == job_id)
            .with_for_update()).mappings().all()
        if len(routes) > 1 and winner['authority'] == 'VERIFIED_ATS' and winner['application_url']:
            # A reviewed redirect can leave the aggregator route alongside the
            # collector's exact posting route. Use the winner's identity for
            # attribution, while keeping every route read-only in this branch.
            routes = [item for item in routes if exact_destination(item)]
        if len(routes) != 1:
            raise ValueError('SOURCE_VALUE_ROUTE_REVIEW_REQUIRED')
        route = routes[0]
    in_use = not collector_owned_route or connection.execute(select(m.applications.c.id).where(m.applications.c.route_id == route['id']).limit(1)).first()
    if not in_use:
        in_use = connection.execute(select(m.application_route_choices.c.id).where(
            m.application_route_choices.c.route_id == route['id']).limit(1)).first()
    same_route_identity = (route['provider'] == winner['normalized']['attributes']['provider']
        and route['tenant'] == winner['normalized']['attributes']['tenant']
        and route['requisition'] == winner['normalized']['requisition'])
    if not in_use and same_route_identity:
        connection.execute(update(m.routes).where(m.routes.c.id == route['id']).values(url=winner['application_url']))
    mismatch = bool((in_use or not same_route_identity) and route['url'] != winner['application_url'])
    attrs['source_resolution'] = dict(
        selected_candidate_id=winner['id'], selected_posting_id=winner['posting_id'],
        field_provenance_schema_version=1,
        field_provenance=_candidate_field_provenance(winner),
        authority=winner['authority'], authority_evidence=winner['authority_evidence'],
        freshness_metrics_version=1,
        quality=winner['quality'], effective_quality=winner['effective_quality'], evaluated_at=at,
        candidate_count=len(candidates), conflicts=conflicts,
        selected_application_url=winner['application_url'], route_review_required=mismatch,
        preserved_route_id=route['id'] if mismatch else None, preserved_route_url=route['url'] if mismatch else None,
        candidates=[dict(id=row['id'], posting_id=row['posting_id'], company_source_id=row['company_source_id'],
            authority=row['authority'], quality=row['quality'], observed_at=row['observed_at']) for row in sorted(candidates, key=lambda row:row['id'])])
    if merged:
        attrs['source_resolution']['merged_route_id'] = route['id']
    values = {key: deepcopy(winner['normalized'][key]) for key in BUNDLE_FIELDS if key != 'attributes'}
    values['attributes'] = attrs
    connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(**values))
    job.update(values)
    _refresh_match(connection, job, profile)
    if profile is not None:
        # The append-only event shares the import transaction and retains its
        # stable profile/job identity; the helper gates it on current version.
        from services.audit_history import record_job_discovered
        record_job_discovered(connection, profile['id'], job_id,
                              profile_version=profile['version'])
    capture_revision(connection, job, recorded_at=at, candidate_id=winner['id'], observed_at=winner['observed_at'])
    resolve_lifecycle(connection, job_id)
    return job


def require_route_review(connection, job_id, route_mode, route_id, *, profile_id=None):
    job = connection.execute(select(m.jobs.c.attributes, m.jobs.c.company_id).where(
        m.jobs.c.id == job_id)).mappings().one()
    resolution = (job['attributes'] or {}).get('source_resolution') or {}
    if not resolution.get('route_review_required'):
        return
    if str(route_mode).upper() == 'THIS_ROUTE':
        if route_id == resolution.get('preserved_route_id'):
            return
        replayed_at = resolution.get('replayed_route_review_at')
        if (profile_id and route_id and isinstance(replayed_at, str)
                and resolution.get('selected_application_url') == resolution.get('preserved_route_url')):
            from services.dedupe.merge import _preferred_route_choices
            preserved, requested = (connection.execute(select(m.routes).where(
                m.routes.c.job_id == job_id, m.routes.c.id == item,
            )).mappings().one_or_none() for item in (resolution.get('preserved_route_id'), route_id))
            if (preserved and requested
                    and requested['url'] != preserved['url']
                    and (requested['provider'], requested['tenant']) !=
                        (preserved['provider'], preserved['tenant'])):
                choice = _preferred_route_choices(connection, job['company_id'], profile_id).get(
                    (profile_id, (requested['provider'], requested['tenant'])))
                if choice and choice['preferred'] and choice['timestamp'] > replayed_at:
                    return
    raise ValueError('APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED')
