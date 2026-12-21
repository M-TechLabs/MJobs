"""Read-only, bounded evidence for one public collection's same-employer chain.

This captures prerequisites, never dispatches work or grants numbered acceptance.
The public browser and authoritative journey verifier must separately validate a
whole employer group. Controlled transport remains explicitly NOT_RUN for live
acceptance even when all component joins succeed.
"""
from copy import deepcopy
from datetime import datetime, timezone
import json
import re
from urllib.parse import parse_qs, quote, urlsplit

from cli.acceptance_public_source import (
    FINGERPRINT_FIELDS, SAFE_ID, _digest, _require, validate_child_source_cleanup,
    _observe_domain_proofs, _timestamp,
)
from packages.domain.employer_verification import verification_policy_snapshot
from services.company_discovery.aggregator_bootstrap import source_policy_projection
from services.discovery.source_collection_receipts import MAX_BYTES, MAX_ENTRIES, CAPACITY_REASON

MAX_DETAIL_READS = 16
RANKED_SOURCE_JOB_LIMIT = 500
MAX_SOURCE_ROWS = 10_000
SOURCE_FIELDS = ('id', 'company_id', 'company_name', 'profile_id', 'profile_company_associated',
    'official_domain', 'career_url', 'provider', 'tenant', 'collection_strategy', 'enabled',
    'origin', 'discovered_automatically')
MANIFEST_FIELDS = {'canonical_job_id', 'posting_id', 'source_job_id', 'snapshot_id',
                   'snapshot_sha256', 'candidate_id'}
INVENTORY_FIELDS = {'schema_version', 'company_source_id', 'company_id', 'collector_source_id',
    'provider', 'tenant', 'endpoint', 'source_policy_sha256', 'child_operation_id',
    'child_operation_attempt', 'operation_params_sha256', 'discovery_request_id', 'request_revision',
    'parent_operation_id', 'parent_operation_attempt', 'parent_request_id', 'profile_id',
    'profile_version', 'pending_sha256', 'bootstrap_receipt_sha256', 'collection_started_at',
    'quality_observation_id', 'provider_complete_inventory', 'enumerated_count', 'accepted_count',
    'rejected_count', 'status', 'reason', 'manifest', 'manifest_sha256', 'duplicate_count',
    'inventory_complete', 'receipt_sha256', 'audit_id', 'audit_sha256', 'sha256'}


def _sealed(value):
    return {**value, 'sha256': _digest(value)}


def _check_seal(value, code='EMPLOYER_EVIDENCE_CHANGED'):
    _require(isinstance(value, dict) and value.get('sha256') ==
        _digest({k: v for k, v in value.items() if k != 'sha256'}), code)


def _id(value):
    _require(isinstance(value, str) and SAFE_ID.fullmatch(value), 'EMPLOYER_ID_INVALID')
    return value


def _sources(read, profile_id):
    value = read('GET', '/company-sources/view', params={'profile_id': profile_id})
    _require(isinstance(value, dict) and isinstance(value.get('company_sources'), list),
        'EMPLOYER_SOURCE_VIEW_INVALID')
    rows = value['company_sources']
    _require(len(rows) <= MAX_SOURCE_ROWS and all(isinstance(row, dict) for row in rows)
        and len({_id(row.get('id')) for row in rows}) == len(rows), 'EMPLOYER_SOURCE_VIEW_INVALID')
    return rows


MAX_BASELINE_JOBS = 1_000
BASELINE_PAGE_SIZE = 200
BASELINE_SCOPE = 'ALL_PERSISTED_JOBS'


def _original_inventory(read, profile_id, profile_version):
    """Freeze the complete original persisted job/source-copy view before discovery.

    The canonical inventory API supplies a stable snapshot hash and cursor. A
    saturated, changed or over-budget inventory cannot prove that an employer
    opening was absent originally; fail closed instead of sampling page one.
    Only stable IDs and hashes are retained, never raw postings or profile facts.
    """
    from cli.acceptance_public_source import ENDPOINTS
    from packages.persistence.job_inventory import digest as inventory_digest
    path = '/profiles/' + quote(profile_id, safe='') + '/job-inventory'
    expected = {'schema_version', 'scope', 'profile_id', 'profile_version', 'total',
                'source_copy_count', 'snapshot_sha256', 'after', 'jobs',
                'complete', 'next_cursor'}
    ids, aggregator_ids = [], set()
    observed_copies = 0
    after = cursor = snapshot = total = copies = None
    for _ in range(MAX_BASELINE_JOBS // BASELINE_PAGE_SIZE + 1):
        params = {'limit': BASELINE_PAGE_SIZE}
        if cursor is not None:
            params.update(cursor=cursor, snapshot_sha256=snapshot)
        page = read('GET', path, params=params)
        _require(isinstance(page, dict) and set(page) == expected
                 and type(page['schema_version']) is int and page['schema_version'] == 4
                 and page['scope'] == BASELINE_SCOPE
                 and page['profile_id'] == profile_id
                 and page['profile_version'] == profile_version
                 and type(page['total']) is int and page['total'] >= 0
                 and type(page['source_copy_count']) is int and page['source_copy_count'] >= 0
                 and isinstance(page['snapshot_sha256'], str)
                 and re.fullmatch(r'[a-f0-9]{64}', page['snapshot_sha256'])
                 and page['after'] == after
                 and isinstance(page['jobs'], list)
                 and (after is None or bool(page['jobs']))
                 and len(page['jobs']) <= BASELINE_PAGE_SIZE
                 and type(page['complete']) is bool,
                 'EMPLOYER_BASELINE_INVENTORY_INVALID')
        if page['total'] > MAX_BASELINE_JOBS:
            _require(False, 'EMPLOYER_BASELINE_INVENTORY_BUDGET_EXCEEDED')
        if snapshot is None:
            snapshot, total, copies = (page['snapshot_sha256'],
                                       page['total'], page['source_copy_count'])
        _require(page['snapshot_sha256'] == snapshot and page['total'] == total
                 and page['source_copy_count'] == copies,
                 'EMPLOYER_BASELINE_INVENTORY_CHANGED')
        page_ids = []
        for row in page['jobs']:
            _require(isinstance(row, dict)
                     and set(row) == {'job_id', 'canonical_sha256', 'route_count',
                                      'source_copy_count', 'source_copies',
                                      'source_copies_sha256'}
                     and type(row['route_count']) is int and row['route_count'] >= 0
                     and type(row['source_copy_count']) is int
                     and isinstance(row['source_copies'], list)
                     and row['source_copy_count'] == len(row['source_copies'])
                     and row['source_copies_sha256'] == inventory_digest(row['source_copies'])
                     and isinstance(row['canonical_sha256'], str)
                     and re.fullmatch(r'[a-f0-9]{64}', row['canonical_sha256']),
                     'EMPLOYER_BASELINE_INVENTORY_INVALID')
            identifier = _id(row['job_id'])
            page_ids.append(identifier)
            observed_copies += row['source_copy_count']
            for posting in row['source_copies']:
                _require(isinstance(posting, dict) and set(posting) ==
                         {'posting_id', 'source', 'source_job_id', 'source_url', 'sha256'}
                         and isinstance(posting['source'], str)
                         and isinstance(posting['sha256'], str)
                         and re.fullmatch(r'[a-f0-9]{64}', posting['sha256']),
                         'EMPLOYER_BASELINE_INVENTORY_INVALID')
                if posting['source'] in ENDPOINTS.values():
                    aggregator_ids.add(identifier)
        _require(page_ids == sorted(set(page_ids))
                 and (not ids or not page_ids or ids[-1] < page_ids[0])
                 and len(ids) + len(page_ids) <= total,
                 'EMPLOYER_BASELINE_INVENTORY_CHANGED')
        ids.extend(page_ids)
        if page['complete']:
            _require(page['next_cursor'] is None and len(ids) == total
                     and observed_copies == copies,
                     'EMPLOYER_BASELINE_INVENTORY_INCOMPLETE')
            return {'scope': BASELINE_SCOPE, 'total': total,
                    'snapshot_sha256': snapshot, 'job_ids': ids,
                    'aggregator_job_ids': sorted(aggregator_ids)}
        _require(len(page_ids) == BASELINE_PAGE_SIZE
                 and isinstance(page['next_cursor'], str)
                 and 0 < len(page['next_cursor']) <= 1024,
                 'EMPLOYER_BASELINE_INVENTORY_INCOMPLETE')
        after, cursor = ids[-1], page['next_cursor']
    _require(False, 'EMPLOYER_BASELINE_INVENTORY_BUDGET_EXCEEDED')


def begin(read, profile_id, profile_version, *, utc_now=lambda: datetime.now(timezone.utc)):
    """Capture the complete source view before dispatch; no job-page approximation.

    Absence covers persisted company sources, not orphan company records. A
    caller requesting live observation must also validate its saved UI witness.
    """
    _id(profile_id)
    profile = read('GET', '/profiles/' + quote(profile_id, safe=''))
    policy = verification_policy_snapshot(profile)
    _require(profile.get('id') == profile_id and profile.get('version') == profile_version
        and policy is not None, 'EMPLOYER_PROFILE_CONSENT_CHANGED')
    rows = _sources(read, profile_id)
    baseline_jobs = _original_inventory(read, profile_id, profile_version)
    minimum_score = (profile.get('preferences') or {}).get('company_discovery', {}).get('minimum_match_for_discovery', 60)
    _require(type(minimum_score) in (int, float) and 0 <= minimum_score <= 100,
        'EMPLOYER_RELEVANCE_POLICY_INVALID')
    return _sealed(dict(schema_version=1, profile_id=profile_id, profile_version=profile_version,
        captured_at=utc_now().isoformat(),
        scope='COMPLETE_PERSISTED_COMPANY_SOURCE_VIEW', policy_sha256=_digest(policy),
        minimum_match_score=minimum_score,
        company_ids=sorted({_id(row.get('company_id')) for row in rows}),
        source_ids=sorted(row['id'] for row in rows), source_view_sha256=_digest(rows),
        baseline_job_scope=baseline_jobs['scope'],
        baseline_job_snapshot_sha256=baseline_jobs['snapshot_sha256'],
        baseline_job_total=baseline_jobs['total'],
        baseline_job_ids=baseline_jobs['job_ids'],
        baseline_aggregator_job_ids=baseline_jobs['aggregator_job_ids']))


def _inventory(response, evidence, source):
    children = evidence['child_discovery']
    _check_seal(response)
    fields = {'schema_version', 'profile_id', 'profile_version', 'source_id', 'parent_operation_id',
        'parent_operation_attempt', 'parent_request_id', 'complete', 'limit',
        'collection_lineage_sha256', 'collection_readback_sha256', 'observations', 'sha256'}
    _require(set(response) == fields and type(response['schema_version']) is int
        and response['schema_version'] == 1 and response['complete'] is True
        and type(response['limit']) is int and response['limit'] == 2, 'EMPLOYER_INVENTORY_INVALID')
    for key in ('profile_id', 'profile_version', 'source_id', 'parent_operation_id', 'parent_operation_attempt'):
        _require(type(response[key]) is type(children[key]) and response[key] == children[key],
            'EMPLOYER_INVENTORY_LINEAGE_CHANGED')
    _require(response['source_id'] == source['id']
        and response['parent_request_id'] == evidence['collection_request_id']
        and response['collection_lineage_sha256'] == children['lineage_sha256']
        and response['collection_readback_sha256'] == children['readback_sha256']
        and isinstance(response['observations'], list)
        and len(response['observations']) == len(children['children']) <= 2,
        'EMPLOYER_INVENTORY_LINEAGE_CHANGED')
    for row, child in zip(response['observations'], children['children']):
        _require(isinstance(row, dict) and set(row) == {'child', 'status', 'reason', 'proof'}
            and row['child'] == child, 'EMPLOYER_INVENTORY_LINEAGE_CHANGED')
        proof = row['proof']
        if proof is None:
            _require(row['status'] == 'UNAVAILABLE' and row['reason'] in {
                'NATIVE_INVENTORY_NOT_PERSISTED', 'CHILD_NOT_COMPLETED', 'NATIVE_SOURCE_NOT_ENROLLED',
                'DISCOVERY_OPERATION_UNAVAILABLE', 'DOMAIN_CORROBORATION_UNAVAILABLE',
                'BOOTSTRAP_RECEIPT_NOT_PERSISTED', 'OFFICIAL_DOMAIN_NOT_ACQUIRED',
                'DOMAIN_ACQUISITION_AUDIT_UNAVAILABLE'}, 'EMPLOYER_INVENTORY_INVALID')
            continue
        _check_seal(proof)
        _require(set(proof) == INVENTORY_FIELDS and type(proof['schema_version']) is int
            and proof['schema_version'] == 1 and child['state'] == 'COMPLETED', 'EMPLOYER_INVENTORY_INVALID')
        raw = {k: v for k, v in proof.items() if k not in {'audit_id', 'audit_sha256', 'receipt_sha256', 'sha256'}}
        _require(proof['receipt_sha256'] == _digest(raw), 'EMPLOYER_INVENTORY_INVALID')
        bindings = dict(company_id=child['company_id'], discovery_request_id=child['request_id'],
            request_revision=child['revision'], child_operation_id=child['operation_id'],
            child_operation_attempt=child['operation_attempt'], profile_id=child['profile_id'],
            profile_version=child['profile_version'], parent_operation_id=child['parent_operation_id'],
            parent_operation_attempt=child['parent_operation_attempt'],
            parent_request_id=evidence['collection_request_id'], pending_sha256=child['pending_sha256'])
        _require(all(type(proof[k]) is type(v) and proof[k] == v for k, v in bindings.items()),
            'EMPLOYER_INVENTORY_LINEAGE_CHANGED')
        enrolled = [item for item in children['enrolled_sources'] if item['request_id'] == child['request_id']]
        _require(len(enrolled) == 1, 'EMPLOYER_INVENTORY_LINEAGE_CHANGED')
        native = enrolled[0]
        _require(proof['collector_source_id'] == native['source_id']
            and proof['company_source_id'] == native['company_source_id']
            and proof['bootstrap_receipt_sha256'] == native['receipt_sha256']
            and proof['provider'] == native['policy']['provider'] == 'greenhouse'
            and proof['tenant'] == native['policy']['tenant']
            and proof['source_policy_sha256'] == _digest(source_policy_projection(native['policy']))
            and proof['endpoint'] == 'https://boards-api.greenhouse.io/v1/boards/' + proof['tenant'] + '/jobs',
            'EMPLOYER_INVENTORY_LINEAGE_CHANGED')
        _timestamp(proof['collection_started_at'])
        for key in ('enumerated_count', 'accepted_count', 'rejected_count'):
            _require(type(proof[key]) is int and proof[key] >= 0, 'EMPLOYER_INVENTORY_INVALID')
        _require(type(proof['provider_complete_inventory']) is bool
            and type(proof['inventory_complete']) is bool
            and proof['enumerated_count'] == proof['accepted_count'] + proof['rejected_count']
            and row['status'] == proof['status'] and row['reason'] == proof['reason'], 'EMPLOYER_INVENTORY_INVALID')
        if proof['status'] == 'UNAVAILABLE':
            _require(proof['reason'] == CAPACITY_REASON and proof['manifest'] is None
                and proof['manifest_sha256'] is None and proof['duplicate_count'] is None
                and proof['inventory_complete'] is False, 'EMPLOYER_INVENTORY_INVALID')
            continue
        manifest = proof['manifest']
        _require(proof['status'] == 'AVAILABLE' and proof['reason'] is None
            and isinstance(manifest, list) and len(manifest) <= MAX_ENTRIES
            and len(json.dumps(raw, sort_keys=True).encode()) <= MAX_BYTES
            and proof['manifest_sha256'] == _digest(manifest)
            and all(isinstance(item, dict) and set(item) == MANIFEST_FIELDS for item in manifest),
            'EMPLOYER_INVENTORY_INVALID')
        for item in manifest:
            for key in MANIFEST_FIELDS:
                _id(item[key])
        _require(len({item['posting_id'] for item in manifest}) == len(manifest)
            and len({item['candidate_id'] for item in manifest}) == len(manifest)
            and manifest == sorted(manifest, key=lambda item: item['posting_id'])
            and type(proof['duplicate_count']) is int
            and proof['duplicate_count'] == proof['accepted_count'] - len(manifest) >= 0
            and proof['inventory_complete'] == (proof['provider_complete_inventory']
                and proof['rejected_count'] == 0 and proof['duplicate_count'] == 0), 'EMPLOYER_INVENTORY_INVALID')


def _job_projection(job):
    # Do not retain profile facts, explanations, contact details, or provider HTML.
    postings = []
    for posting in job['postings']:
        snapshots = []
        for snapshot in posting.get('snapshots', []):
            snapshots.append({k: snapshot[k] for k in ('id', 'sha256')})
        postings.append({**{k: posting[k] for k in ('id', 'job_id', 'source', 'source_job_id')},
                         'raw_sha256': _digest(posting['raw']), 'snapshots': snapshots})
    return {**{k: job[k] for k in ('id', 'company_id', 'company', 'title')},
        'fictional': (job.get('attributes') or {}).get('fictional'),
        'match': {k: (job.get('match') or {}).get(k) for k in ('profile_id', 'profile_version', 'score')},
        'postings': postings}


def _posting(job, posting_id, snapshot_id, snapshot_sha256, endpoint, native_id=None):
    rows = [row for row in job['postings'] if row['id'] == posting_id]
    return (len(rows) == 1 and rows[0]['job_id'] == job['id'] and rows[0]['source'] == endpoint
        and rows[0]['raw_sha256'] == snapshot_sha256
        and (native_id is None or rows[0]['source_job_id'] == native_id)
        and sum(snapshot['id'] == snapshot_id and snapshot['sha256'] == snapshot_sha256
                for snapshot in rows[0]['snapshots']) == 1)


def _choose(initial, evidence, inventory, sources, jobs):
    if not inventory['observations']:
        return None
    domains = evidence['domain_proof_readback']['response']['observations']
    for row, domain_row in zip(inventory['observations'], domains):
        child, proof, domain = row['child'], row['proof'], domain_row['proof']
        if (not proof or not proof['inventory_complete'] or not domain
                or domain['verification_policy_sha256'] != initial['policy_sha256']):
            continue
        _require(domain_row['child'] == child, 'EMPLOYER_DOMAIN_LINEAGE_CHANGED')
        _require(_timestamp(initial['captured_at']) <= _timestamp(proof['collection_started_at']),
            'EMPLOYER_BASELINE_CHRONOLOGY_CHANGED')
        source_rows = [source for source in sources if source['id'] == proof['company_source_id']]
        _require(len(source_rows) == 1, 'EMPLOYER_NATIVE_SOURCE_CHANGED')
        source = source_rows[0]
        _require(source['company_id'] == child['company_id'] and source['profile_id'] == child['profile_id']
            and source['profile_company_associated'] is True and source['enabled'] is True
            and source['discovered_automatically'] is True and source['origin'] == 'AUTO_DISCOVERED'
            and source['provider'] == domain['native']['provider'] == proof['provider']
            and source['tenant'] == domain['native']['tenant'] == proof['tenant']
            and source['official_domain'] == domain['domain'], 'EMPLOYER_NATIVE_SOURCE_CHANGED')
        career = urlsplit(source['career_url'] or '')
        _require(career.scheme == 'https' and career.hostname == domain['domain']
            and career.username is None and career.password is None and career.port is None
            and not career.fragment, 'EMPLOYER_CAREER_URL_CHANGED')
        if source['company_id'] in initial['company_ids'] or source['id'] in initial['source_ids']:
            continue
        trigger = jobs.get(child['trigger_job_id'])
        if trigger is None:
            continue
        _require(trigger['fictional'] is False and trigger['company_id'] == child['company_id'] and _posting(trigger, child['posting_id'],
            child['snapshot_id'], child['snapshot_sha256'], evidence['endpoint']), 'EMPLOYER_TRIGGER_CHANGED')
        duplicate = [item for item in proof['manifest'] if item['canonical_job_id'] == trigger['id']
                     and item['source_job_id'] == domain['native']['job_id']]
        if len(duplicate) != 1:
            continue
        item = duplicate[0]
        _require(_posting(trigger, item['posting_id'], item['snapshot_id'], item['snapshot_sha256'],
            proof['endpoint'], item['source_job_id']), 'EMPLOYER_NATIVE_POSTING_CHANGED')
        for item in proof['manifest']:
            detail = jobs.get(item['canonical_job_id'])
            if (detail is None or detail['id'] == trigger['id']
                    or detail['id'] in initial['baseline_job_ids']):
                continue
            _require(detail['fictional'] is False and detail['company_id'] == child['company_id'] and _posting(detail, item['posting_id'],
                item['snapshot_id'], item['snapshot_sha256'], proof['endpoint'], item['source_job_id']),
                'EMPLOYER_NATIVE_POSTING_CHANGED')
            match = detail['match']
            _require(match['profile_id'] == child['profile_id'] and match['profile_version'] == child['profile_version'],
                'EMPLOYER_MATCH_PROFILE_CHANGED')
            if (type(match['score']) in (int, float) and 0 < match['score'] <= 100
                    and match['score'] >= initial['minimum_match_score']
                    and all(posting['source'] == proof['endpoint'] for posting in detail['postings'])):
                return dict(child=deepcopy(child), domain=deepcopy(domain), inventory=deepcopy(proof),
                    source=deepcopy(source), trigger_job=deepcopy(trigger), native_only_job=deepcopy(detail))
    return None


def _detail_read_shortlist(initial, evidence, inventory, read):
    """Choose bounded detail reads from exact manifests and same-profile rankings.

    Small manifests retain the original deterministic order. Large native
    inventories query the existing read-only source-scoped, score-ranked jobs
    list; only IDs present in the verified manifest can enter the detail set.
    Trigger jobs stay first so their exact postings can be verified.
    """
    triggers = []
    candidate_ids = {}
    for row in inventory['observations']:
        proof = row['proof']
        if not proof or not proof['inventory_complete']:
            continue
        trigger_id = row['child']['trigger_job_id']
        source_id = proof['collector_source_id']
        if trigger_id not in triggers:
            triggers.append(trigger_id)
        source_candidates = candidate_ids.setdefault(source_id, set())
        for item in proof['manifest']:
            identifier = item['canonical_job_id']
            if identifier != trigger_id and identifier not in initial['baseline_job_ids']:
                source_candidates.add(identifier)

    capacity = max(0, MAX_DETAIL_READS - len(triggers))
    if sum(len(values) for values in candidate_ids.values()) <= capacity:
        ordered = []
        for row in inventory['observations']:
            proof = row['proof']
            if not proof or not proof['inventory_complete']:
                continue
            ordered.append(row['child']['trigger_job_id'])
            ordered.extend(item['canonical_job_id'] for item in proof['manifest'])
        ordered = list(dict.fromkeys(ordered))
        # Preserve the legacy small-manifest read set exactly. On a larger
        # board, remove baseline duplicates before applying the detail cap so
        # old jobs cannot crowd out the only newly admitted native opening.
        if len(ordered) <= MAX_DETAIL_READS:
            return ordered
        eligible = []
        for row in inventory['observations']:
            proof = row['proof']
            if not proof or not proof['inventory_complete']:
                continue
            trigger_id = row['child']['trigger_job_id']
            eligible.append(trigger_id)
            eligible.extend(item['canonical_job_id'] for item in proof['manifest']
                if item['canonical_job_id'] != trigger_id
                and item['canonical_job_id'] not in initial['baseline_job_ids'])
        return list(dict.fromkeys(eligible))[:MAX_DETAIL_READS]

    # The list endpoint applies the profile's persisted match ranking and exact
    # collector-source scope. It is only a shortlist: `_choose` later rereads
    # each candidate detail and validates its profile/version/score and manifest
    # posting before any result can be selected.
    _require(len(candidate_ids) <= 2, 'EMPLOYER_NATIVE_SOURCE_CHANGED')
    ranked_scores = {}
    for source_id, source_candidate_ids in candidate_ids.items():
        response = read('GET', '/jobs', params={
            'profile_id': evidence['profile_id'],
            'job_source_id': source_id,
            'sort': 'score', 'limit': RANKED_SOURCE_JOB_LIMIT,
        })
        rows = response.get('jobs') if isinstance(response, dict) else None
        _require(isinstance(rows, list) and len(rows) <= RANKED_SOURCE_JOB_LIMIT
            and all(isinstance(row, dict) for row in rows), 'EMPLOYER_RANKED_SOURCE_LIST_INVALID')
        seen = set()
        for row in rows:
            identifier = _id(row.get('id'))
            _require(identifier not in seen, 'EMPLOYER_RANKED_SOURCE_LIST_INVALID')
            seen.add(identifier)
            score = row.get('match_score')
            if (identifier in source_candidate_ids and type(score) in (int, float)
                    and 0 < score <= 100):
                ranked_scores[identifier] = max(score, ranked_scores.get(identifier, 0))
    ranked_ids = sorted(ranked_scores, key=lambda identifier: (-ranked_scores[identifier], identifier))
    return list(dict.fromkeys(triggers + ranked_ids[:capacity]))[:MAX_DETAIL_READS]


def capture(read, evidence, source, initial):
    """Capture under the caller's containment lease, before source cleanup."""
    _check_seal(initial)
    profile = read('GET', '/profiles/' + quote(initial['profile_id'], safe=''))
    policy = verification_policy_snapshot(profile)
    _require(profile['version'] == initial['profile_version'] and policy is not None
        and _digest(policy) == initial['policy_sha256'], 'EMPLOYER_PROFILE_CONSENT_CHANGED')
    prefix = '/profiles/' + quote(evidence['profile_id'], safe='') + '/sources/' + quote(source['id'], safe='')
    prefix += '/collections/' + quote(evidence['collection_operation_id'], safe='')
    inventory = read('GET', prefix + '/inventory-proofs', params={'attempt': evidence['collection_operation_attempt']})
    _inventory(inventory, evidence, source)
    sources = [{key: row[key] for key in SOURCE_FIELDS} for row in _sources(read, evidence['profile_id'])]
    ids = _detail_read_shortlist(initial, evidence, inventory, read)
    jobs = {}
    for identifier in ids:
        detail = read('GET', '/jobs/' + quote(identifier, safe=''), params={'profile_id': evidence['profile_id']})
        _require(detail.get('id') == identifier, 'EMPLOYER_JOB_CHANGED')
        jobs[identifier] = _job_projection(detail)
    selected = _choose(initial, evidence, inventory, sources, jobs)
    result = _sealed(dict(schema_version=1, status='COMPLETE' if selected else 'PARTIAL',
        reason=None if selected else 'SAME_EMPLOYER_EXAMPLES_NOT_OBSERVED', public_acceptance='NOT_RUN',
        execution_scope=evidence['execution_scope'], initial=deepcopy(initial),
        source_policy={key: source[key] for key in FINGERPRINT_FIELDS},
        inventory_response=inventory, source_rows=sources, jobs=jobs,
        detail_read_limit=MAX_DETAIL_READS, detail_reads=len(jobs), selected=selected))
    validate(result, evidence)
    return result


def validate(result, evidence):
    """Reconstruct joins during artifact replay; caller hashes still bind transport."""
    _check_seal(result)
    expected = {'schema_version', 'status', 'reason', 'public_acceptance', 'execution_scope', 'initial',
        'source_policy', 'inventory_response', 'source_rows', 'jobs', 'detail_read_limit', 'detail_reads', 'selected', 'sha256'}
    _require(set(result) == expected and type(result['schema_version']) is int and result['schema_version'] == 1
        and result['public_acceptance'] == 'NOT_RUN' and result['execution_scope'] == evidence['execution_scope']
        and result['execution_scope'] in {'CONTROLLED_TRANSPORT', 'LIVE_PUBLIC_READ_ONLY'}, 'EMPLOYER_EVIDENCE_CHANGED')
    initial = result['initial']
    _check_seal(initial)
    _require(set(initial) == {'schema_version', 'profile_id', 'profile_version', 'captured_at', 'scope',
        'policy_sha256', 'minimum_match_score', 'company_ids', 'source_ids',
        'source_view_sha256', 'baseline_job_scope', 'baseline_job_snapshot_sha256',
        'baseline_job_total', 'baseline_job_ids', 'baseline_aggregator_job_ids', 'sha256'}
        and type(initial['schema_version']) is int and initial['schema_version'] == 1
        and type(initial['minimum_match_score']) in (int, float) and 0 <= initial['minimum_match_score'] <= 100
        and initial['scope'] == 'COMPLETE_PERSISTED_COMPANY_SOURCE_VIEW'
        and initial['profile_id'] == evidence['profile_id'] and initial['profile_version'] == evidence['profile_version'],
        'EMPLOYER_BASELINE_CHANGED')
    for key in ('company_ids', 'source_ids'):
        ids = initial[key]
        _require(isinstance(ids, list) and len(ids) <= MAX_SOURCE_ROWS
            and ids == sorted({_id(value) for value in ids}), 'EMPLOYER_BASELINE_CHANGED')
    _require(initial['baseline_job_scope'] == BASELINE_SCOPE
        and isinstance(initial['baseline_job_snapshot_sha256'], str)
        and re.fullmatch(r'[a-f0-9]{64}', initial['baseline_job_snapshot_sha256'])
        and type(initial['baseline_job_total']) is int
        and 0 <= initial['baseline_job_total'] <= MAX_BASELINE_JOBS
        and isinstance(initial['baseline_job_ids'], list)
        and len(initial['baseline_job_ids']) == initial['baseline_job_total']
        and initial['baseline_job_ids'] == sorted({_id(value) for value in initial['baseline_job_ids']})
        and isinstance(initial['baseline_aggregator_job_ids'], list)
        and initial['baseline_aggregator_job_ids'] ==
            sorted({_id(value) for value in initial['baseline_aggregator_job_ids']})
        and set(initial['baseline_aggregator_job_ids']).issubset(initial['baseline_job_ids']),
        'EMPLOYER_BASELINE_INVENTORY_CHANGED')
    _timestamp(initial['captured_at'])
    _require(_timestamp(initial['captured_at']) <= _timestamp(evidence['collection_started_at']),
        'EMPLOYER_BASELINE_CHRONOLOGY_CHANGED')
    source = result['source_policy']
    _require(set(source) == set(FINGERPRINT_FIELDS)
        and _digest(source) == evidence['source_policy_sha256'], 'EMPLOYER_SOURCE_POLICY_CHANGED')
    domain_evidence = deepcopy(evidence)
    saved = evidence['domain_proof_readback']
    if evidence['child_discovery']['children']:
        _require(saved['status'] == 'CAPTURED' and saved['response_sha256'] == saved['response']['sha256'],
            'EMPLOYER_DOMAIN_PROOF_MISSING')
        _observe_domain_proofs(lambda *args, **kwargs: deepcopy(saved['response']), domain_evidence, source)
    _inventory(result['inventory_response'], evidence, source)
    _require(type(result['detail_read_limit']) is int and result['detail_read_limit'] == MAX_DETAIL_READS
        and type(result['detail_reads']) is int and result['detail_reads'] == len(result['jobs']) <= MAX_DETAIL_READS,
        'EMPLOYER_DETAIL_BOUND_CHANGED')
    _require(isinstance(result['source_rows'], list) and len(result['source_rows']) <= MAX_SOURCE_ROWS
        and all(isinstance(row, dict) and set(row) == set(SOURCE_FIELDS) for row in result['source_rows'])
        and len({row['id'] for row in result['source_rows']}) == len(result['source_rows']), 'EMPLOYER_SOURCE_VIEW_INVALID')
    for identifier, job in result['jobs'].items():
        _require(set(job) == {'id', 'company_id', 'company', 'title', 'fictional', 'match', 'postings'}
            and job['id'] == identifier and set(job['match']) == {'profile_id', 'profile_version', 'score'}
            and isinstance(job['postings'], list) and len(job['postings']) <= 64, 'EMPLOYER_JOB_CHANGED')
        for posting in job['postings']:
            _require(set(posting) == {'id', 'job_id', 'source', 'source_job_id', 'raw_sha256', 'snapshots'}
                and posting['job_id'] == identifier and isinstance(posting['snapshots'], list)
                and len(posting['snapshots']) <= 128
                and all(set(row) == {'id', 'sha256'} for row in posting['snapshots']), 'EMPLOYER_SNAPSHOT_CHANGED')
    selected = _choose(initial, evidence, result['inventory_response'], result['source_rows'], result['jobs'])
    _require(result['selected'] == selected and result['status'] == ('COMPLETE' if selected else 'PARTIAL')
        and result['reason'] == (None if selected else 'SAME_EMPLOYER_EXAMPLES_NOT_OBSERVED'), 'EMPLOYER_CHAIN_CHANGED')


def browser_projection(result, public=None):
    """Expected assertions after the caller validates the complete source capture."""
    from cli.acceptance_employer import REQUIRED_CHECKS_BY_STEP
    selected = result['selected']
    _require(result['status'] == 'COMPLETE' and selected is not None, 'EMPLOYER_CHAIN_INCOMPLETE')
    projection = dict(schema_version=1, capture_sha256=result['sha256'],
        company_source_id=selected['source']['id'],
        source_view_sha256=_digest(selected['source']),
        job_readbacks_sha256=_digest([selected['trigger_job'], selected['native_only_job']]),
        job_ids=sorted([selected['trigger_job']['id'], selected['native_only_job']['id']]),
        checks={next(iter(names)): True for names in REQUIRED_CHECKS_BY_STEP.values()})
    if public is not None:
        cleanup = public.get('child_source_cleanup')
        if cleanup is not None:
            native = _enrolled_native_for_selected(result, public)
            company_disabled = selected['source']['id'] in cleanup['company_sources_disabled']
            native_disabled = native['source_id'] in cleanup['global_sources_disabled']
            _require(company_disabled == native_disabled, 'CHILD_SOURCE_CLEANUP_EVIDENCE_CHANGED')
            projection.update(child_source_cleanup_sha256=_digest(cleanup),
                company_source_enabled=not company_disabled, native_source_enabled=not native_disabled)
    return _sealed(projection)


def _enrolled_native_for_selected(result, evidence):
    """Return the captured enrollment paired with the selected native proof."""
    proof = result['selected']['inventory']
    enrolled = [item for item in evidence['child_discovery']['enrolled_sources']
        if item['source_id'] == proof['collector_source_id']
        and item['company_source_id'] == proof['company_source_id']]
    _require(len(enrolled) == 1
        and _digest(source_policy_projection(enrolled[0]['policy'])) == proof['source_policy_sha256'],
        'EMPLOYER_INVENTORY_LINEAGE_CHANGED')
    return enrolled[0]


def _source_after_cleanup(current, captured, enabled):
    """Allow only the exact enabled-to-disabled transition, preserving all fields."""
    expected = dict(captured)
    expected['enabled'] = enabled
    _require(current == expected, 'EMPLOYER_NATIVE_SOURCE_CHANGED')


def _native_policy_after_cleanup(current, enrolled, disabled):
    """Compare the full native policy to enrollment with only enabled toggled."""
    expected = {key: enrolled['policy'][key] for key in FINGERPRINT_FIELDS}
    _require(expected['enabled'] is True, 'EMPLOYER_NATIVE_POLICY_CHANGED')
    expected['enabled'] = not disabled
    observed = {key: current[key] for key in FINGERPRINT_FIELDS if key in current}
    _require(observed == expected, 'EMPLOYER_NATIVE_POLICY_CHANGED')


def _job_source_scope(selected, evidence, expected):
    """Bind each browser card lookup to its exact observed collection source."""
    identifier = _id(expected.get('id'))
    if identifier == selected['trigger_job']['id']:
        return _id(evidence['source_id'])
    if identifier == selected['native_only_job']['id']:
        return _id(selected['inventory']['collector_source_id'])
    _require(False, 'EMPLOYER_SELECTED_JOB_NOT_IN_CAPTURE')


def _verify_job_list_scope(read, profile_id, source_id, expected):
    """Require the exact job in the bounded same-profile/source list readback."""
    response = read('GET', '/jobs', params={
        'profile_id': profile_id, 'job_source_id': source_id,
        'q': '', 'title': expected['title'], 'company': expected['company'],
        'sort': 'score', 'limit': RANKED_SOURCE_JOB_LIMIT,
    })
    rows = response.get('jobs') if isinstance(response, dict) else None
    _require(isinstance(rows, list) and len(rows) <= RANKED_SOURCE_JOB_LIMIT
        and all(isinstance(row, dict) for row in rows), 'EMPLOYER_JOB_SCOPE_INVALID')
    identifiers = [_id(row.get('id')) for row in rows]
    _require(len(identifiers) == len(set(identifiers)), 'EMPLOYER_JOB_SCOPE_INVALID')
    matches = [row for row in rows if row['id'] == expected['id']]
    _require(len(matches) == 1, 'EMPLOYER_SELECTED_JOB_NOT_SOURCE_SCOPED')
    row = matches[0]
    expected_score = expected['match']['score']
    score_matches = (row.get('match_score') is None if expected_score is None else
        type(row.get('match_score')) in (int, float) and row['match_score'] == expected_score)
    _require(row.get('title') == expected['title'] and row.get('company') == expected['company']
        and score_matches, 'EMPLOYER_SELECTED_JOB_NOT_SOURCE_SCOPED')


def observe_browser(page, read, result, evidence):
    """Exercise actual source and job views in the caller's GET/HEAD-only context.

    No provider links are followed. The enclosing browser observer owns egress
    denial, selected-application before/after equality and runtime bindings.
    """
    from playwright.sync_api import expect
    validate(result, evidence)
    cleanup = validate_child_source_cleanup(evidence)
    selected = result['selected']
    _require(selected is not None, 'EMPLOYER_CHAIN_INCOMPLETE')
    profile_id = evidence['profile_id']
    profile = read('GET', '/profiles/' + quote(profile_id, safe=''))
    policy = verification_policy_snapshot(profile)
    _require(policy is not None and _digest(policy) == result['initial']['policy_sha256'],
        'EMPLOYER_PROFILE_CONSENT_CHANGED')
    source = selected['source']
    native_enrollment = _enrolled_native_for_selected(result, evidence)
    company_disabled = cleanup is not None and source['id'] in cleanup['company_sources_disabled']
    native_disabled = cleanup is not None and native_enrollment['source_id'] in cleanup['global_sources_disabled']
    _require(company_disabled == native_disabled, 'CHILD_SOURCE_CLEANUP_EVIDENCE_CHANGED')
    current = [row for row in _sources(read, profile_id) if row['id'] == source['id']]
    _require(len(current) == 1, 'EMPLOYER_NATIVE_SOURCE_CHANGED')
    _source_after_cleanup({key: current[0][key] for key in SOURCE_FIELDS}, source,
        False if company_disabled else source['enabled'])
    native = [row for row in read('GET', '/sources')['sources']
              if row['id'] == selected['inventory']['collector_source_id']]
    _require(len(native) == 1, 'EMPLOYER_NATIVE_POLICY_CHANGED')
    _native_policy_after_cleanup(native[0], native_enrollment, native_disabled)
    expect(page.get_by_label('Active profile', exact=True)).to_have_value(profile_id)
    page.get_by_role('navigation').get_by_role('button', name=re.compile(r'^Sources\b')).click()
    card = page.locator('.company-source-card[data-source-id="' + source['id'] + '"]')
    expect(card).to_be_visible()
    expect(card.get_by_role('heading', name=source['company_name'], exact=True)).to_be_visible()
    def fact(label):
        return card.locator('dt').filter(has_text=re.compile('^' + re.escape(label) + '$')).locator('..').locator('dd')
    expect(fact('Domain')).to_have_text(source['official_domain'])
    expect(fact('Career Site').get_by_role('link')).to_have_attribute('href', source['career_url'])
    expect(fact('ATS')).to_have_text(source['provider'] + ' / ' + source['tenant'])
    expect(fact('Source Type')).to_contain_text(source['collection_strategy'])
    expect(fact('Source Type')).to_contain_text('AUTO_DISCOVERED')
    if company_disabled:
        expect(fact('Status')).to_have_text('DISABLED')
    else:
        expect(fact('Status')).to_have_text('ENABLED')
    expect(fact('Jobs Found')).to_have_text(str(len({item['canonical_job_id'] for item in selected['inventory']['manifest']})))
    page.get_by_role('navigation').get_by_role('button', name=re.compile(r'^Jobs\b')).click()
    page.get_by_label('Saved search profile', exact=True).select_option('')
    page.get_by_label('Search jobs', exact=True).fill('')
    origin = urlsplit(page.url).netloc
    for expected in (selected['trigger_job'], selected['native_only_job']):
        path = '/jobs/' + quote(expected['id'], safe='')
        current_job = read('GET', path, params={'profile_id': profile_id})
        _require(_job_projection(current_job) == expected, 'EMPLOYER_JOB_CHANGED')
        source_id = _job_source_scope(selected, evidence, expected)
        _verify_job_list_scope(read, profile_id, source_id, expected)
        page.get_by_label('Job source', exact=True).select_option(source_id)
        page.get_by_label('Job title', exact=True).fill(expected['title'])
        page.get_by_label('Company', exact=True).fill(expected['company'])
        job_card = page.locator('.job-card[data-job-id="' + expected['id'] + '"]')
        expect(job_card).to_have_count(1)
        expect(job_card).to_be_visible()
        expect(job_card.locator('.job-card-title')).to_have_text(expected['title'])
        expect(job_card.locator('.job-card-company')).to_have_text(expected['company'])
        def response_matches(response):
            url = urlsplit(response.url)
            return (response.request.method == 'GET' and url.netloc == origin and url.path == path
                and parse_qs(url.query).get('profile_id') == [profile_id])
        with page.expect_response(response_matches) as selected_response:
            job_card.click()
        response = selected_response.value
        _require(response.status == 200 and _job_projection(response.json()) == expected,
            'EMPLOYER_SELECTED_JOB_CHANGED')
        detail = page.locator('section.job-detail')
        expect(detail.locator('h2').first).to_have_text(expected['title'])
        expect(detail.locator('.job-detail-company').first).to_have_text(expected['company'])
        for posting in expected['postings']:
            provenance = detail.locator('.provenance').filter(has_text=posting['source'])
            expect(provenance.first).to_be_visible()
            expect(provenance.first).to_contain_text('SHA256 ' + posting['raw_sha256'])
    return browser_projection(result, public=evidence)
