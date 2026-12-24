"""Pure, bounded saved-search candidate snapshots for explicit advisory work."""
from dataclasses import asdict

from sqlalchemy import select

from packages.persistence import models as m
from services.ai.consumer import AIJobInput
from services.ai.cost_controls import CandidateScore
from services.ai.usage_receipt import project_usage_receipts
from services.discovery.jobs_query_policy import resolve_jobs_query
from services.discovery.matching import build_explanation
from services.matching.selected_search_scoring import compose_selected_search_match
from services.matching.user_match_feedback import list_feedback_preferences


def build_inputs(store, profile_id, policy, configuration, search_profile_id=None):
    # Imported locally to keep the existing durable exception contract in one place.
    from services.ai.durable_evaluation import DurableEvaluationError, EVALUATOR_VERSION, _digest
    profile = store.profile(profile_id)
    feedback_preferences = list_feedback_preferences(store, profile_id)["items"]
    scope, criteria, evidence = None, None, {}
    options = {}
    minimum = 0
    if search_profile_id is not None:
        with store.engine.connect() as connection:
            search = connection.execute(select(m.search_profiles).where(
                m.search_profiles.c.id == search_profile_id,
                m.search_profiles.c.profile_id == profile_id)).mappings().one_or_none()
        if search is None:
            raise DurableEvaluationError('AI_SEARCH_NOT_FOUND')
        # enabled governs discovery scheduling; disabled saved Jobs filters are
        # still valid for an explicitly requested local evaluation.
        criteria = search['criteria']
        scope = {'search_profile_id': search['id'], 'name': search['name'],
                 'criteria_digest': _digest(criteria), 'updated_at': search['updated_at']}
        options, minimum = resolve_jobs_query(store, profile_id, criteria, advisory=True)
        minimum = minimum or 0
    rows = store.jobs(profile_id=profile_id, limit=policy.max_input_candidates + 1, **options)
    if len(rows) > policy.max_input_candidates:
        raise DurableEvaluationError('AI_FUNNEL_INPUT_LIMIT')
    candidates = {}
    fingerprints = {}
    unscored = 0
    from services.ai.input_freshness import job_fingerprint
    for row in rows:
        baseline = build_explanation(row, profile)
        components = baseline['components']
        coverage = components['skill_evidence_coverage']
        if coverage['possible_weight'] <= 0 or baseline['score'] is None:
            unscored += 1
            continue
        if criteria is None:
            score = baseline['score']
            evidence[row['id']] = {
                'basis': 'APPROVED_SKILL_COVERAGE', 'base_score': score, 'score': score,
                'scoring_profile': {'selection': 'APPROVED_SKILL_COVERAGE',
                                    'profile_version': profile['version']},
                'skill_evidence': components['requirements'],
                'coverage': coverage, 'limitation': components['limitation'],
                'scoring_contributions': [{
                    'dimension': item['skill'],
                    'raw_score': 100 if item['profile_evidence'] == 'APPROVED' else 0,
                    'weighted_contribution': round(100 * item['covered_weight'] / coverage['possible_weight'], 2),
                    'explanation': item['explanation'],
                } for item in components['requirements']],
            }
        else:
            composed = compose_selected_search_match(
                row, {'score': baseline['score']}, criteria,
                candidate_profile=profile,
                feedback_preferences=feedback_preferences,
            )
            score = composed['score']
            evidence[row['id']] = {'base_score': baseline['score'], **composed}
        if score is None or score < minimum:
            continue
        candidates[row['id']] = AIJobInput(row['id'], int(float(score)), row['title'],
                                          row['company'], row['description'][:8000])
        fingerprints[row['id']] = job_fingerprint(row)
    plan = policy.plan(CandidateScore(item.job_id, item.deterministic_score) for item in candidates.values())
    from services.ai.provider_credentials import snapshot_binding
    snapshot = {'evaluator_version': EVALUATOR_VERSION, 'profile_version': profile['version'],
                'policy': asdict(policy), 'configuration': configuration.to_dict(),
                'provider_binding': snapshot_binding(store, profile_id, configuration.for_task('job_scoring').provider),
                'scoring_basis': ('CURRENT_APPROVED_SKILL_COVERAGE_V1' if criteria is None
                                  else 'SELECTED_SEARCH_V1'),
                'unscored_job_count': unscored,
                'candidate_evidence': {key: evidence[key] for key in plan.ai_candidate_ids},
                'job_fingerprints': {job_id: fingerprints[job_id] for job_id in plan.ai_candidate_ids},
                'candidates': [asdict(candidates[job_id]) for job_id in plan.ai_candidate_ids]}
    if scope is not None:
        snapshot.update(search_scope=scope)
    return snapshot, plan, len(rows)


def public_preview(snapshot, plan, scanned):
    from services.ai.durable_evaluation import _digest
    from services.ai.provider_credentials import public_access
    return {'policy': snapshot['policy'], 'fingerprint': _digest(snapshot),
            'provider_access': public_access(snapshot.get('provider_binding')),
            'search_scope': snapshot.get('search_scope'),
            'scoring_basis': snapshot.get('scoring_basis'),
            'plan': {'scanned_job_count': scanned, 'scored_candidate_count': plan.received_count,
                     'unscored_job_count': snapshot.get('unscored_job_count', 0),
                     'unique_count': plan.unique_count, 'eligible_count': plan.eligible_count,
                     'ai_candidate_count': len(plan.ai_candidate_ids),
                     'document_candidate_count': len(plan.document_candidate_ids)},
            'candidates': [{'job_id': row['job_id'], 'title': row['title'], 'company': row['company'],
                            'deterministic_score': row['deterministic_score'],
                            'score_evidence': snapshot.get('candidate_evidence', {}).get(row['job_id'])}
                           for row in snapshot['candidates']], 'no_model_calls': True}


def evaluation_history(store, profile_id, limit=20, *, run_id=None):
    """Expose provenance from the already durable private snapshot, owner scoped.

    Legacy runs without a batch/scope remain readable as profile-wide results.
    Usage receipts describe only completed candidate attempts persisted with a
    completed evaluation run. Failed or interrupted CALL_STARTED operations
    remain visible through operation status, are excluded from this history,
    and may have unknown provider spend; no estimate is synthesized for them.
    No criteria or candidate text leaks through generic operation metadata.
    """
    from services.ai.provider_credentials import public_access
    from services.ai.consumer import public_job_evidence
    runs = store.ai_evaluation_history(profile_id, limit, run_id=run_id)
    if not runs:
        return runs
    with store.engine.connect() as connection:
        batches = {row['id']: row for row in connection.execute(
            select(m.ai_evaluation_batches.c.id, m.ai_evaluation_batches.c.snapshot,
                   m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.profile_id == profile_id,
                m.ai_evaluation_batches.c.id.in_([run['run_id'] for run in runs]))).mappings()}
    for run in runs:
        batch = batches.get(run['run_id'], {})
        snapshot = batch.get('snapshot', {})
        candidates = {row['job_id']: row for row in snapshot.get('candidates', [])}
        run['provider_access'] = public_access(snapshot.get('provider_binding'))
        # Always attached: zero recorded attempts is not the same as no call.
        run['usage'] = project_usage_receipts(batch.get('candidate_states'))
        run['search_scope'] = snapshot.get('search_scope')
        run['scoring_basis'] = snapshot.get('scoring_basis')
        for item in run['evaluations']:
            item['score_evidence'] = snapshot.get('candidate_evidence', {}).get(item['job_id'])
            item['job_evidence'] = public_job_evidence(candidates.get(item['job_id']),
                batch.get('candidate_states', {}).get(item['job_id']), item)
    return runs
