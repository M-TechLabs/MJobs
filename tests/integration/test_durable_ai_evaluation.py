"""Durable advisory scoring must survive API loss without duplicate provider calls."""
import copy
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.consumer import AIJobEvaluation
from services.discovery.matching import recalculate
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.operations import claim, recover_expired
from workers.tasks import execute_operation


def assert_value_free_ai_operation_error(case, store, client, operation_id, result, detailed_code):
    case.assertEqual(result['status'], 'BLOCKED')
    case.assertEqual(result['error_category'], 'AI_ERROR')
    with store.engine.connect() as connection:
        operation = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one())
        audit = list(connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == operation_id,
            m.audit.c.action == 'OPERATION_ATTEMPT_FINISHED')).scalars())
    case.assertEqual(operation['error'], 'AI_ERROR')
    case.assertEqual(audit, [{'state': 'BLOCKED', 'error': 'AI_ERROR', 'attempt_count': 1,
                             'error_category': 'AI_ERROR'}])
    public = client.get('/operations/' + operation_id)
    case.assertEqual(public.status_code, 200, public.text)
    case.assertEqual(public.json()['error'], 'AI_ERROR')
    evaluation = client.get('/profiles/fixture/ai-cost-plan/operations/' + operation_id)
    case.assertEqual(evaluation.status_code, 200, evaluation.text)
    case.assertEqual(evaluation.json()['error'], 'AI_ERROR')
    observable = json.dumps({
        'result': result,
        'operation': operation,
        'audit': audit,
        'public': public.json(),
        'evaluation': evaluation.json(),
    })
    case.assertNotIn(detailed_code, observable)


class DurableAIEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mjobs-durable-ai-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = 'sqlite:///' + (self.root / 'test.db').as_posix()
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        # AI Processing defaults OFF (MJ-REQ-152); these tests exercise the enabled path.
        ai_enabled = copy.deepcopy(PROFILE)
        ai_enabled['preferences'] = {
            **(ai_enabled.get('preferences') or {}),
            'automation_switches': {
                'discovery_enabled': True, 'company_discovery_enabled': True,
                'ai_processing_enabled': True, 'document_generation_enabled': True,
                'application_prep_enabled': True, 'auto_submit_enabled': False,
            },
        }
        self.store.save_profile(ai_enabled)
        self.store.save_profile(dict(ai_enabled, id='other', email='other@example.test'))
        self.client = self.new_client()
        response = self.client.post('/jobs/manual', json={
            'request_id': 'durable-ai-synthetic-job', 'title': 'Infrastructure engineer',
            'company': 'Synthetic Company', 'description': 'Python SQL synthetic private sentinel.',
            'reference_url': 'https://jobs.example.test/durable-ai',
            'application_url': 'https://apply.example.test/durable-ai', 'source_details': {},
        })
        self.assertEqual(response.status_code, 201, response.text)
        recalculate(self.store, 'fixture')
        with self.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(m.matches.c.profile_id == 'fixture').values(score=99))
        self.store.save_ai_task_settings('fixture', {'job_scoring': {'provider': 'ollama', 'model': 'fixture'}})
        self.calls = []
        calls = self.calls
        class Router:
            def __init__(self, configuration):
                pass
            def generate_structured(self, **kwargs):
                calls.append(kwargs)
                return AIJobEvaluation(category='STRONG', rationale='Synthetic advisory result.')
        self.router = Router

    def new_client(self):
        client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root,
                                      operation_mode='PERSONAL'))
        self.addCleanup(client.close)
        return client

    def queue(self):
        return self.client.post('/profiles/fixture/ai-cost-plan/evaluate/queued',
                                json={'request_id': 'durable-ai-intent-0001'})

    def run_worker(self, operation_id):
        with patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OPERATION_MODE': 'PERSONAL'}), \
                patch('services.ai.durable_evaluation.AITaskRouter', self.router):
            return execute_operation(operation_id)

    def change_job(self):
        job_id = self.store.jobs(profile_id='fixture')[0]['id']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(
                description='Changed posting: this is a different synthetic role.'))
        return job_id

    def test_changed_job_before_worker_blocks_without_provider_call(self):
        operation = self.queue().json()['operation_id']
        self.change_job()
        result = self.run_worker(operation)
        self.assertEqual(result['status'], 'BLOCKED')
        self.assertEqual(result['error_category'], 'AI_ERROR')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_job_change_during_admission_rolls_back_operation(self):
        from services.ai.selected_search_candidates import build_inputs
        def changed_inputs(*args, **kwargs):
            result = build_inputs(*args, **kwargs)
            self.change_job()
            return result
        with patch('services.ai.selected_search_candidates.build_inputs', side_effect=changed_inputs):
            response = self.queue()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['code'], 'AI_EVALUATION_JOB_CHANGED')
        self.assertEqual(self.client.get('/profiles/fixture/ai-cost-plan/operations').json()['operations'], [])
        self.assertEqual(self.calls, [])

    def test_job_change_after_staging_is_fenced_at_publication(self):
        from services.ai.durable_evaluation import evaluate_for_operation
        operation = self.queue().json()['operation_id']
        def changed_result(*args, **kwargs):
            result = evaluate_for_operation(*args, **kwargs)
            self.change_job()
            return result
        with patch('workers.tasks.evaluate_for_operation', side_effect=changed_result):
            result = self.run_worker(operation)
        assert_value_free_ai_operation_error(
            self, self.store, self.client, operation, result, 'AI_EVALUATION_JOB_CHANGED')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_profile_change_after_staging_is_value_free_at_final_commit(self):
        from services.ai.durable_evaluation import evaluate_for_operation
        operation = self.queue().json()['operation_id']

        def changed_result(*args, **kwargs):
            result = evaluate_for_operation(*args, **kwargs)
            updated = copy.deepcopy(PROFILE)
            updated['name'] = 'Changed after valid staging'
            self.store.save_profile(updated)
            return result

        with patch('workers.tasks.evaluate_for_operation', side_effect=changed_result):
            worker_result = self.run_worker(operation)
        assert_value_free_ai_operation_error(
            self, self.store, self.client, operation, worker_result,
            'AI_EVALUATION_PROFILE_CHANGED')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_recovered_staged_response_is_not_reused_for_changed_job(self):
        operation = self.queue().json()['operation_id']
        with patch('workers.tasks.complete_evaluation', side_effect=RuntimeError('synthetic crash')):
            with self.assertRaisesRegex(RuntimeError, 'synthetic crash'):
                self.run_worker(operation)
        self.change_job()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation).values(
                lease_expires_at='2000-01-01T00:00:00+00:00'))
        self.store.engine.dispose()
        recover_expired(self.store)
        result = self.run_worker(operation)
        self.assertEqual(result['status'], 'BLOCKED')
        self.assertEqual(result['error_category'], 'AI_ERROR')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_legacy_evaluation_is_readable_but_cannot_authorize_documents(self):
        operation = self.queue().json()['operation_id']
        self.assertEqual(self.run_worker(operation)['status'], 'COMPLETED')
        job_id = self.store.jobs(profile_id='fixture')[0]['id']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.ai_job_evaluations).where(
                m.ai_job_evaluations.c.run_id == operation).values(job_fingerprint=None))
        result = self.client.get('/profiles/fixture/ai-cost-plan/operations/' + operation).json()['result']
        self.assertEqual(result['evaluations'][0]['input_status'], 'UNKNOWN')
        response = self.client.post('/profiles/fixture/ai-cost-plan/evaluations/' + operation + '/review-documents',
                                    json={'job_ids': [job_id]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['code'], 'AI_EVALUATION_INPUT_UNKNOWN')
        self.assertEqual(self.store.count('ai_document_reviews'), 0)

    def test_polling_timestamp_does_not_invalidate_evaluation(self):
        operation = self.queue().json()['operation_id']
        self.assertEqual(self.run_worker(operation)['status'], 'COMPLETED')
        job = self.store.jobs(profile_id='fixture')[0]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                attributes={**job['attributes'], 'last_seen_at': '2030-01-01T00:00:00Z'}))
        response = self.client.post('/profiles/fixture/ai-cost-plan/evaluations/' + operation + '/review-documents',
                                    json={'job_ids': [job['id']]})
        self.assertEqual(response.status_code, 200, response.text)

    def test_current_review_generates_documents_once_through_worker(self):
        job_id = self.store.jobs(profile_id='fixture')[0]['id']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(
                description='Responsibilities:\n- Build Python SQL services for this synthetic employer.',
                skills=['Python', 'SQL']))
        verify_job_company(self.store, self.store.job(job_id))
        operation = self.queue().json()['operation_id']
        self.assertEqual(self.run_worker(operation)['status'], 'COMPLETED')
        reviewed = self.client.post('/profiles/fixture/ai-cost-plan/evaluations/' + operation + '/review-documents',
                                    json={'job_ids': [job_id]})
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        response = self.client.post('/applications', json={
            'profile_id': 'fixture', 'job_id': job_id, 'ai_evaluation_run_id': operation,
            'request_id': 'reviewed-current-preparation'})
        self.assertEqual(response.status_code, 202, response.text)
        with patch.dict(os.environ, MJOBS_OUTPUT_DIR=str(self.root)):
            result = self.run_worker(response.json()['operation_id'])
            self.assertEqual(result['status'], 'COMPLETED', result)
            self.run_worker(response.json()['operation_id'])
        self.assertEqual(self.store.count('documents'), 2)
        self.assertEqual(self.store.applications('fixture')[0]['state'], 'PREPARED')
        self.assertEqual(len(self.calls), 1)

    def test_change_after_provider_text_cap_still_invalidates_input(self):
        job_id = self.store.jobs(profile_id='fixture')[0]['id']
        prefix = 'Windows Server. ' * 600
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(description=prefix + 'original'))
        operation = self.queue().json()['operation_id']
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(description=prefix + 'changed'))
        result = self.run_worker(operation)
        self.assertEqual(result['error_category'], 'AI_ERROR')
        self.assertEqual(self.calls, [])

    def test_changed_job_during_provider_call_never_publishes_result(self):
        operation = self.queue().json()['operation_id']
        change_job = self.change_job
        class EditingRouter(self.router):
            def generate_structured(self, **kwargs):
                change_job()
                return super().generate_structured(**kwargs)
        self.router = EditingRouter
        result = self.run_worker(operation)
        self.assertEqual(result['status'], 'BLOCKED')
        self.assertEqual(result['error_category'], 'AI_ERROR')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_changed_job_history_is_stale_and_review_is_rejected(self):
        operation = self.queue().json()['operation_id']
        self.assertEqual(self.run_worker(operation)['status'], 'COMPLETED')
        history_url = '/profiles/fixture/ai-cost-plan/evaluations'
        before = self.client.get(history_url).json()['runs'][0]
        self.assertEqual(before['evaluations'][0]['input_status'], 'CURRENT')
        job_id = self.change_job()
        self.store.engine.dispose()
        self.client = self.new_client()
        after = self.client.get(history_url).json()['runs'][0]
        self.assertEqual(after['evaluations'][0]['input_status'], 'STALE')
        self.assertEqual(after['evaluations'][0]['rationale'], before['evaluations'][0]['rationale'])
        response = self.client.post(history_url + '/' + operation + '/review-documents',
                                    json={'job_ids': [job_id]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['code'], 'AI_EVALUATION_JOB_CHANGED')
        self.assertEqual(self.store.count('ai_document_reviews'), 0)
        self.assertEqual(self.client.get(history_url.replace('/fixture/', '/other/')).json()['runs'], [])

    def test_reviewed_ai_preparation_rechecks_job_in_worker(self):
        operation = self.queue().json()['operation_id']
        self.assertEqual(self.run_worker(operation)['status'], 'COMPLETED')
        job_id = self.store.jobs(profile_id='fixture')[0]['id']
        reviewed = self.client.post('/profiles/fixture/ai-cost-plan/evaluations/' + operation + '/review-documents',
                                    json={'job_ids': [job_id]})
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        prepared = self.client.post('/applications', json={
            'profile_id': 'fixture', 'job_id': job_id, 'ai_evaluation_run_id': operation})
        self.assertEqual(prepared.status_code, 202, prepared.text)
        self.change_job()
        with patch.dict(os.environ, MJOBS_OUTPUT_DIR=str(self.root)):
            result = self.run_worker(prepared.json()['operation_id'])
        self.assertNotEqual(result['status'], 'COMPLETED')
        self.assertEqual(result['error_category'], 'AI_EVALUATION_JOB_CHANGED')
        self.assertEqual(self.store.count('documents'), 0)

    def test_admission_reload_replay_worker_and_history(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        admitted = response.json()
        self.assertEqual(admitted['state'], 'QUEUED')
        self.assertEqual(self.calls, [])
        self.client.close()
        self.client = self.new_client()
        replay = self.queue()
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()['operation_id'], admitted['operation_id'])
        self.assertTrue(replay.json()['replayed'])
        status_url = '/profiles/fixture/ai-cost-plan/operations/' + admitted['operation_id']
        self.assertEqual(self.client.get(status_url).json()['state'], 'QUEUED')
        self.assertEqual(self.client.get(status_url.replace('/fixture/', '/other/')).status_code, 404)
        listed = self.client.get('/profiles/fixture/ai-cost-plan/operations')
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()['operations'][0]['operation_id'], admitted['operation_id'])
        self.assertNotIn('private sentinel', listed.text)
        self.assertEqual(self.client.get('/profiles/other/ai-cost-plan/operations').json()['operations'], [])
        with self.store.engine.connect() as connection:
            params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == admitted['operation_id'])).scalar_one()
        self.assertNotIn('private sentinel', str(params))
        self.assertEqual(self.run_worker(admitted['operation_id'])['status'], 'COMPLETED')
        result = self.client.get(status_url).json()
        self.assertEqual(result['state'], 'COMPLETED')
        self.assertEqual(result['result']['evaluations'][0]['category'], 'STRONG')
        self.assertEqual(len(self.calls), 1)
        self.run_worker(admitted['operation_id'])
        self.assertEqual(len(self.calls), 1)
        history = self.client.get('/profiles/fixture/ai-cost-plan/evaluations').json()['runs']
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['run_id'], admitted['operation_id'])

    def test_actual_router_transport_parses_typed_output_and_rejects_invalid_output(self):
        """Exercise opt-in admission through the real worker, router and Ollama boundary."""
        import httpx
        from services.ai.providers import OllamaProvider
        from services.ai.tasks import AITaskConfiguration, AITaskRouter

        job_id = self.store.jobs(profile_id='fixture')[0]['id']
        with self.store.engine.connect() as connection:
            original_score = connection.execute(select(m.matches.c.score).where(
                m.matches.c.profile_id == 'fixture', m.matches.c.job_id == job_id)).scalar_one()

        invalid_rationale = 'Synthetic untyped result.'
        invalid_extra = 'must be rejected'
        malformed_raw = json.dumps({'category': 'STRONG', 'rationale': invalid_rationale,
                                     'unexpected': invalid_extra})
        responses = iter((
            json.dumps({'category': 'STRONG', 'rationale': 'Synthetic typed result.'}),
            malformed_raw,
        ))
        requests = []

        def transport(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                'response': next(responses), 'done': True,
            })

        provider = OllamaProvider(
            base_url='http://127.0.0.1:1',
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(transport), **kwargs),
        )
        self.router = lambda configuration: AITaskRouter(
            AITaskConfiguration.from_mapping({
                'job_scoring': {'provider': 'ollama', 'model': 'synthetic'},
            }), provider_factory=lambda _name: provider)

        for request_id, expected_status in (
                ('durable-ai-typed-output', 'COMPLETED'),
                ('durable-ai-untyped-output', 'BLOCKED')):
            with self.subTest(expected_status=expected_status):
                prior_history = len(self.store.ai_evaluation_history('fixture'))
                admitted = self.client.post('/profiles/fixture/ai-cost-plan/evaluate/queued',
                                            json={'request_id': request_id})
                self.assertEqual(admitted.status_code, 202, admitted.text)
                operation_id = admitted.json()['operation_id']
                self.assertEqual(admitted.json()['state'], 'QUEUED')
                reopened = Store(self.url)
                self.addCleanup(reopened.engine.dispose)
                with reopened.engine.connect() as connection:
                    batch = connection.execute(select(m.ai_evaluation_batches).where(
                        m.ai_evaluation_batches.c.id == operation_id)).mappings().one()
                    operation = connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id)).mappings().one()
                self.assertEqual(batch['profile_id'], 'fixture')
                self.assertEqual(operation['state'], 'QUEUED')

                result = self.run_worker(operation_id)
                self.assertEqual(result['status'], expected_status)
                with reopened.engine.connect() as connection:
                    persisted = connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id)).mappings().one()
                    persisted_batch = connection.execute(select(m.ai_evaluation_batches).where(
                        m.ai_evaluation_batches.c.id == operation_id)).mappings().one()
                self.assertEqual(persisted['state'], expected_status)
                self.assertEqual(persisted['entity_id'], 'fixture')
                self.assertEqual(persisted_batch['profile_id'], 'fixture')
                self.assertEqual(requests[-1]['format']['additionalProperties'], False)
                self.assertEqual(requests[-1]['format']['title'], 'AIJobEvaluation')
                self.assertEqual(
                    requests[-1]['format']['$defs']['JobEvidenceQuote']['additionalProperties'],
                    False)

                if expected_status == 'COMPLETED':
                    history = reopened.ai_evaluation_history('fixture', run_id=operation_id)
                    self.assertEqual(len(history), 1)
                    self.assertEqual(history[0]['run_id'], operation_id)
                    self.assertEqual(history[0]['evaluations'][0]['job_id'], job_id)
                    self.assertEqual(history[0]['evaluations'][0]['category'], 'STRONG')
                    self.assertEqual(history[0]['evaluations'][0]['rationale'],
                                     'Synthetic typed result.')
                    self.assertEqual(len(reopened.ai_evaluation_history('fixture')),
                                     prior_history + 1)
                else:
                    self.assertEqual(result['error_category'], 'AI_ERROR')
                    self.assertEqual(len(reopened.ai_evaluation_history('fixture')), prior_history)
                    history = reopened.ai_evaluation_history('fixture', run_id=operation_id)
                    self.assertEqual(history, [])
                    with reopened.engine.connect() as connection:
                        audit = list(connection.execute(select(m.audit.c.payload).where(
                            m.audit.c.entity_id == operation_id)).scalars())
                    evidence = json.dumps({
                        'result': result, 'operation': dict(persisted),
                        'batch': dict(persisted_batch),
                        'history': history, 'audit': audit,
                    }, sort_keys=True)
                    self.assertNotIn(invalid_rationale, evidence)
                    self.assertNotIn(invalid_extra, evidence)
                    self.assertNotIn(malformed_raw, evidence)
                    self.assertNotIn(json.dumps(malformed_raw)[1:-1], evidence)
                with reopened.engine.connect() as connection:
                    score = connection.execute(select(m.matches.c.score).where(
                        m.matches.c.profile_id == 'fixture', m.matches.c.job_id == job_id)).scalar_one()
                    documents = connection.execute(select(m.documents.c.id)).all()
                self.assertEqual(score, original_score)
                self.assertEqual(documents, [])

    def test_original_intent_conflicts_after_policy_change(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        self.store.save_ai_cost_policy('fixture', {'minimum_score': 90, 'max_input_candidates': 5000,
                                                  'max_ai_candidates': 75, 'max_document_candidates': 20})
        self.assertEqual(self.queue().status_code, 409)

    def test_saved_policy_selects_only_highest_candidate_and_leaves_deterministic_scores_unchanged(self):
        self.assertEqual(self.client.post('/jobs/manual', json={
            'request_id': 'durable-ai-second-job', 'title': 'Second synthetic role',
            'company': 'Synthetic Company', 'description': 'Windows Server.',
            'reference_url': 'https://jobs.example.test/second-ai',
            'application_url': 'https://apply.example.test/second-ai', 'source_details': {},
        }).status_code, 201)
        recalculate(self.store, 'fixture')
        with self.store.engine.begin() as connection:
            ids = sorted(connection.execute(select(m.matches.c.job_id).where(
                m.matches.c.profile_id == 'fixture')).scalars())
            for job_id, score in zip(ids, (99, 90)):
                connection.execute(update(m.matches).where(m.matches.c.profile_id == 'fixture',
                    m.matches.c.job_id == job_id).values(score=score))
                connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(
                    skills=['Python'] if score == 99 else ['Python', 'SQL', 'Kubernetes'],
                    attributes={'required_skills': ['Python', 'SQL'],
                                'nice_to_have_skills': ['Kubernetes']}))
        self.store.save_ai_cost_policy('fixture', {'minimum_score': 75, 'max_input_candidates': 20,
                                                  'max_ai_candidates': 1, 'max_document_candidates': 1})
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(self.run_worker(response.json()['operation_id'])['status'], 'COMPLETED')
        run = self.store.ai_evaluation_history('fixture')[0]
        self.assertEqual([row['job_id'] for row in run['evaluations']], [ids[0]])
        self.assertEqual(run['policy']['max_ai_candidates'], 1)
        self.assertEqual(len(self.calls), 1)
        with self.store.engine.connect() as connection:
            scores = dict(connection.execute(select(m.matches.c.job_id, m.matches.c.score).where(
                m.matches.c.profile_id == 'fixture')).all())
            self.assertEqual(scores, {ids[0]: 99, ids[1]: 90})
            self.assertEqual(connection.execute(select(m.documents.c.id)).all(), [])

    def test_disabled_provider_and_invalid_request_never_admit_work(self):
        invalid = self.client.post('/profiles/fixture/ai-cost-plan/evaluate/queued',
                                   json={'request_id': 'invalid'})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.store.save_ai_task_settings('fixture', {'job_scoring': {'provider': 'disabled', 'model': None}})
        disabled = self.queue()
        self.assertEqual(disabled.status_code, 409, disabled.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == 'AI_EVALUATE_QUEUED')).all(), [])

    def test_original_evaluate_and_cancel_interfaces_use_durable_admission(self):
        with patch('apps.api.main.AITaskRouter', self.router):
            response = self.client.post('/profiles/fixture/ai-cost-plan/evaluate',
                                        json={'request_id': 'original-api-ai-intent'})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(self.calls, [], 'The old interface must not retain a request-bound provider path')
        wrong = self.new_client().post('/profiles/other/ai-cost-plan/evaluations/original-api-ai-intent/cancel')
        self.assertFalse(wrong.json()['cancelled'])
        cancelled = self.new_client().post('/profiles/fixture/ai-cost-plan/evaluations/original-api-ai-intent/cancel')
        self.assertTrue(cancelled.json()['cancelled'])
        self.assertEqual(self.client.get('/profiles/fixture/ai-cost-plan/operations/' +
                         response.json()['operation_id']).json()['state'], 'CANCELLED')

    def test_stale_worker_cannot_publish_after_recovery_blocks_uncertain_call(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()['operation_id']
        store = self.store
        class StaleRouter(self.router):
            def generate_structured(self, **kwargs):
                with store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                        lease_expires_at='2000-01-01T00:00:00+00:00'))
                recover_expired(store)
                return super().generate_structured(**kwargs)
        self.router = StaleRouter
        self.assertEqual(self.run_worker(operation_id)['status'], 'OWNERSHIP_EXPIRED')
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])
        self.assertEqual(self.client.get('/profiles/fixture/ai-cost-plan/operations/' + operation_id).json()['error'],
                         'AI_PROVIDER_OUTCOME_UNKNOWN')

    def test_cross_instance_queued_cancellation_persists(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        other_client = self.new_client()
        cancelled = other_client.post('/profiles/fixture/ai-cost-plan/operations/' +
                                      response.json()['operation_id'] + '/cancel')
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual(cancelled.json()['state'], 'CANCELLED')
        self.run_worker(response.json()['operation_id'])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_expired_started_provider_call_is_never_replayed(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()['operation_id']
        claim(self.store, operation_id)
        with self.store.engine.begin() as connection:
            batch = connection.execute(select(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id)).mappings().one()
            states = dict(batch['candidate_states'])
            states[next(iter(states))] = {'state': 'CALL_STARTED'}
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id).values(candidate_states=states))
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                lease_expires_at='2000-01-01T00:00:00+00:00'))
        recover_expired(self.store)
        self.run_worker(operation_id)
        status = self.client.get('/profiles/fixture/ai-cost-plan/operations/' + operation_id).json()
        self.assertEqual(status['state'], 'BLOCKED')
        self.assertEqual(status['error'], 'AI_PROVIDER_OUTCOME_UNKNOWN')
        self.assertEqual(self.calls, [])

    def test_expired_persisted_eligible_not_sent_proof_schedules_once(self):
        response = self.queue()
        operation_id = response.json()['operation_id']
        claim(self.store, operation_id)
        with self.store.engine.begin() as connection:
            batch = connection.execute(select(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id)).mappings().one()
            states = dict(batch['candidate_states'])
            states[next(iter(states))] = {
                'state': 'NOT_SENT', 'attempt': 1,
                'error_code': 'AI_PROVIDER_CONCURRENCY_LIMIT',
            }
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id).values(candidate_states=states))
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                lease_expires_at='2000-01-01T00:00:00+00:00'))
        recover_expired(self.store)
        status = self.client.get('/profiles/fixture/ai-cost-plan/operations/' + operation_id).json()
        self.assertEqual((status['state'], status['retry_count']), ('QUEUED', 1))
        self.assertEqual(self.calls, [])

    def test_expired_persisted_second_not_sent_proof_stays_terminal(self):
        """Attempt-2 typed unsent proof is not eligible for another retry."""
        response = self.queue()
        operation_id = response.json()['operation_id']
        claim(self.store, operation_id)
        with self.store.engine.begin() as connection:
            batch = connection.execute(select(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id)).mappings().one()
            states = dict(batch['candidate_states'])
            states[next(iter(states))] = {
                'state': 'NOT_SENT', 'attempt': 2,
                'error_code': 'AI_PROVIDER_CONCURRENCY_LIMIT',
            }
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id).values(candidate_states=states))
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                lease_expires_at='2000-01-01T00:00:00+00:00'))
        recover_expired(self.store)
        status = self.client.get('/profiles/fixture/ai-cost-plan/operations/' + operation_id).json()
        self.assertEqual((status['state'], status['error']), ('BLOCKED', 'AI_PROVIDER_NOT_SENT'))
        self.assertEqual(self.calls, [])

    def test_result_publication_failure_rolls_back_completion_and_reuses_staged_response(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()['operation_id']
        with patch('workers.tasks.complete_evaluation', side_effect=RuntimeError('synthetic crash')):
            with self.assertRaisesRegex(RuntimeError, 'synthetic crash'):
                self.run_worker(operation_id)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.operations).where(m.operations.c.id == operation_id)).mappings().one()
            self.assertEqual(row['state'], 'RUNNING')
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                lease_expires_at='2000-01-01T00:00:00+00:00'))
        recover_expired(self.store)
        self.assertEqual(self.run_worker(operation_id)['status'], 'COMPLETED')
        self.assertEqual(len(self.calls), 1, 'A staged response must never cause a second provider call')
        self.assertEqual(len(self.store.ai_evaluation_history('fixture')), 1)

    def test_cancel_during_provider_call_never_publishes_partial_history(self):
        from workers.operations import request_cancel
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()['operation_id']
        store = self.store
        class CancellingRouter(self.router):
            def generate_structured(self, **kwargs):
                request_cancel(store, operation_id)
                return super().generate_structured(**kwargs)
        self.router = CancellingRouter
        self.assertEqual(self.run_worker(operation_id)['status'], 'CANCELLED')
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])
        self.assertEqual(len(self.calls), 1)

    def test_profile_edit_during_provider_call_fences_whole_batch(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        store = self.store
        class EditingRouter(self.router):
            def generate_structured(self, **kwargs):
                updated = copy.deepcopy(PROFILE)
                updated['name'] = 'Changed synthetic name'
                store.save_profile(updated)
                return super().generate_structured(**kwargs)
        self.router = EditingRouter
        operation = response.json()['operation_id']
        result = self.run_worker(operation)
        assert_value_free_ai_operation_error(
            self, self.store, self.client, operation, result,
            'AI_EVALUATION_PROFILE_CHANGED')
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_expired_before_provider_call_resumes_safely(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()['operation_id']
        claim(self.store, operation_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                lease_expires_at='2000-01-01T00:00:00+00:00'))
        recover_expired(self.store)
        self.assertEqual(self.run_worker(operation_id)['status'], 'COMPLETED')
        self.assertEqual(len(self.calls), 1)

    def test_provider_errors_are_durable_sanitized_and_never_publish_history(self):
        from services.ai.providers import AIProviderError, AIProviderNotSentError
        from services.ai.structured_output import StructuredOutputError
        for error in (AIProviderError('AI_PROVIDER_TIMEOUT'),
                      StructuredOutputError('AI_STRUCTURED_PROVIDER_FAILED')):
            with self.subTest(code=error.code):
                response = self.client.post('/profiles/fixture/ai-cost-plan/evaluate/queued',
                    json={'request_id': 'provider-error-' + error.code})
                self.assertEqual(response.status_code, 202, response.text)
                class FailingRouter(self.router):
                    def generate_structured(self, **kwargs):
                        raise error
                with patch('services.ai.durable_evaluation.AITaskRouter', FailingRouter), \
                        patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OPERATION_MODE': 'PERSONAL'}):
                    result = execute_operation(response.json()['operation_id'])
                self.assertEqual(result['status'], 'BLOCKED')
                self.assertEqual(result['error_category'], 'AI_ERROR')
                self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_provider_not_sent_checkpoint_is_durable_and_retry_scheduled(self):
        from services.ai.providers import AIProviderNotSentError

        response = self.client.post('/profiles/fixture/ai-cost-plan/evaluate/queued',
            json={'request_id': 'provider-not-sent-checkpoint'})
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()['operation_id']
        class DeniedRouter(self.router):
            def generate_structured(self, **kwargs):
                raise AIProviderNotSentError('AI_PROVIDER_CONCURRENCY_LIMIT')
        with patch('services.ai.durable_evaluation.AITaskRouter', DeniedRouter), \
                patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OPERATION_MODE': 'PERSONAL'}):
            result = execute_operation(operation_id)
        self.assertEqual(result['status'], 'QUEUED')
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])
        with self.store.engine.connect() as connection:
            state = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id)).scalar_one()
        checkpoint = next(iter(state.values()))
        self.assertEqual(checkpoint, {
            'state': 'NOT_SENT', 'attempt': 1,
            'error_code': 'AI_PROVIDER_CONCURRENCY_LIMIT',
        })
        reopened = Store(self.url)
        with reopened.engine.connect() as connection:
            persisted = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id)).scalar_one()
        reopened.engine.dispose()
        self.assertEqual(persisted, state)

    def test_known_unsent_retries_once_after_reopen_and_preserves_completed_peer(self):
        """Only attempt-1 typed concurrency proof is eligible, for the exact run/candidate."""
        from services.ai.providers import AIProviderNotSentError

        response = self.queue()
        operation_id = response.json()['operation_id']
        with self.store.engine.begin() as connection:
            batch = connection.execute(select(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id)).mappings().one()
            states = dict(batch['candidate_states'])
            first = next(iter(states))
            peer = 'completed-peer-synthetic'
            states[peer] = {'state': 'COMPLETED', 'result': AIJobEvaluation(
                category='STRONG', rationale='Previously completed synthetic peer.').model_dump(),
                'usage_receipt': []}
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id).values(candidate_states=states))

        attempts = []
        class RetryRouter(self.router):
            def generate_structured(self, **kwargs):
                attempts.append(kwargs)
                if len(attempts) == 1:
                    raise AIProviderNotSentError('AI_PROVIDER_CONCURRENCY_LIMIT')
                return AIJobEvaluation(category='REVIEW', rationale='Synthetic retry result.')

        with patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OPERATION_MODE': 'PERSONAL'}), \
                patch('services.ai.durable_evaluation.AITaskRouter', RetryRouter):
            first_result = execute_operation(operation_id)
        self.assertEqual(first_result['status'], 'QUEUED')
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            self.assertEqual((row['retry_count'], row['attempt_count']), (1, 1))
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                next_attempt_at='2000-01-01T00:00:00+00:00'))
        reopened = Store(self.url)
        reopened.engine.dispose()
        with patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OPERATION_MODE': 'PERSONAL'}), \
                patch('services.ai.durable_evaluation.AITaskRouter', RetryRouter):
            second_result = execute_operation(operation_id)
        self.assertEqual(second_result['status'], 'COMPLETED')
        self.assertEqual(len(attempts), 2)
        with self.store.engine.connect() as connection:
            final_states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id)).scalar_one()
        self.assertEqual(final_states[first]['state'], 'COMPLETED')
        self.assertEqual(final_states[peer]['state'], 'COMPLETED')

    def test_second_typed_admission_denial_is_terminal(self):
        """The replacement denial is terminal even with another typed unsent proof."""
        from services.ai.providers import AIProviderNotSentError

        response = self.queue()
        operation_id = response.json()['operation_id']
        calls = []
        class AlwaysDeniedRouter(self.router):
            def generate_structured(self, **kwargs):
                calls.append(kwargs)
                raise AIProviderNotSentError('AI_PROVIDER_CONCURRENCY_LIMIT')

        with patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OPERATION_MODE': 'PERSONAL'}), \
                patch('services.ai.durable_evaluation.AITaskRouter', AlwaysDeniedRouter):
            result = execute_operation(operation_id)
        self.assertEqual(result['status'], 'QUEUED')
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                next_attempt_at='2000-01-01T00:00:00+00:00'))
        with patch.dict(os.environ, {'MJOBS_DATABASE_URL': self.url, 'MJOBS_OPERATION_MODE': 'PERSONAL'}), \
                patch('services.ai.durable_evaluation.AITaskRouter', AlwaysDeniedRouter):
            result = execute_operation(operation_id)
        self.assertEqual(result['status'], 'BLOCKED')
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])
        with self.store.engine.connect() as connection:
            states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id)).scalar_one()
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
        denial = next(value for value in states.values() if value.get('state') == 'NOT_SENT')
        self.assertEqual((denial['attempt'], denial['error_code']),
                         (2, 'AI_PROVIDER_CONCURRENCY_LIMIT'))
        self.assertEqual((operation['state'], operation['retry_count']), ('BLOCKED', 1))

    def test_task_router_preserves_typed_pre_send_proof(self):
        from services.ai.providers import AIProviderNotSentError, ProviderCapabilities
        from services.ai.tasks import AITaskConfiguration, AITaskRouter

        class RejectedProvider:
            capabilities = ProviderCapabilities(structured_output=True)
            def generate(self, **_kwargs):
                raise AIProviderNotSentError('AI_PROVIDER_CONCURRENCY_LIMIT')

        router = AITaskRouter(AITaskConfiguration.from_mapping({
            'job_scoring': {'provider': 'ollama', 'model': 'synthetic'},
        }), provider_factory=lambda _provider: RejectedProvider())
        with self.assertRaises(AIProviderNotSentError):
            router.generate_structured(task='job_scoring', prompt='synthetic',
                timeout_seconds=1, result_model=AIJobEvaluation)

    def test_provider_admission_rejection_carries_typed_not_sent_proof(self):
        from services.ai.providers import AIProviderNotSentError, OllamaProvider
        from services.ai.telemetry import LLMTelemetryEngine

        engine = LLMTelemetryEngine(global_concurrency_limit=1, budget_ceiling_usd=None)
        provider = OllamaProvider(client_factory=lambda **_kwargs: self.fail(
            'transport client must not be created before admission'))
        with patch('services.ai.providers.ollama.get_default_telemetry_engine', return_value=engine):
            with engine.acquire_slot('ollama'):
                with self.assertRaises(AIProviderNotSentError) as proof:
                    provider.generate(task='scoring', model='synthetic', prompt='synthetic',
                                      timeout_seconds=0.01)
        self.assertFalse(proof.exception.request_sent)
        self.assertEqual(proof.exception.code, 'AI_PROVIDER_CONCURRENCY_LIMIT')

    def test_provider_deadline_before_dispatch_retries_once(self):
        from types import SimpleNamespace

        import httpx

        from services.ai.providers import OllamaProvider
        from services.ai.tasks import AITaskRouter
        from services.ai.telemetry import LLMTelemetryEngine

        requests = []
        answer = AIJobEvaluation(category='REVIEW', rationale='Synthetic retry result.')

        def respond(request):
            requests.append(request.method)
            return httpx.Response(200, json={'response': answer.model_dump_json(), 'done': True})

        transport = httpx.MockTransport(respond)
        provider = OllamaProvider(
            base_url='http://127.0.0.1:1',
            client_factory=lambda **kwargs: httpx.Client(transport=transport, **kwargs),
        )
        self.router = lambda configuration: AITaskRouter(
            configuration, provider_factory=lambda _name: provider)
        admitted = self.queue()
        self.assertEqual(admitted.status_code, 202, admitted.text)
        operation_id = admitted.json()['operation_id']
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        ticks = iter((0.0, 0.0, 31.0, 31.0))
        clock = SimpleNamespace(monotonic=lambda: next(ticks))

        with patch('services.ai.providers.ollama.get_default_telemetry_engine', return_value=engine):
            with patch('services.ai.providers.ollama.time', clock):
                first = self.run_worker(operation_id)
            self.assertEqual(first['status'], 'QUEUED')
            self.assertEqual(requests, [])
            self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

            reopened = Store(self.url)
            self.addCleanup(reopened.engine.dispose)
            with reopened.engine.begin() as connection:
                states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                    m.ai_evaluation_batches.c.id == operation_id)).scalar_one()
                proof, = states.values()
                self.assertEqual((proof['state'], proof['attempt'], proof['error_code']),
                                 ('NOT_SENT', 1, 'AI_PROVIDER_TIMEOUT'))
                connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                    next_attempt_at='2000-01-01T00:00:00+00:00'))
            second = self.run_worker(operation_id)

        self.assertEqual(second['status'], 'COMPLETED')
        self.assertEqual(requests, ['POST'])
        self.assertEqual(len(reopened.ai_evaluation_history('fixture')), 1)

    def test_batch_deadline_discards_late_response_without_partial_publication(self):
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        ticks = [100.0]
        class LateRouter(self.router):
            def generate_structured(self, **kwargs):
                self_timeout = kwargs['timeout_seconds']
                self_assert = 0 < self_timeout <= 30
                if not self_assert:
                    raise AssertionError('Provider call lost its bounded timeout')
                result = super().generate_structured(**kwargs)
                ticks[0] += 121
                return result
        self.router = LateRouter
        fake_time = SimpleNamespace(monotonic=lambda: ticks[0], sleep=lambda _seconds: None)
        with patch('services.ai.durable_evaluation.time', fake_time):
            result = self.run_worker(response.json()['operation_id'])
        self.assertNotEqual(result['status'], 'COMPLETED')
        self.assertEqual(self.store.ai_evaluation_history('fixture'), [])

    def test_worker_concurrency_is_shared_and_does_not_reject_durable_admission(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        self.store.save_ai_task_settings('other', {'job_scoring': {'provider': 'ollama', 'model': 'fixture'}})
        recalculate(self.store, 'other')
        with self.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(m.matches.c.profile_id == 'other').values(score=99))
        first = self.queue()
        self.assertEqual(first.status_code, 202, first.text)
        second = self.client.post('/profiles/other/ai-cost-plan/evaluate/queued',
                                  json={'request_id': 'other-profile-ai-intent'})
        self.assertEqual(second.status_code, 202, second.text)
        started, release = threading.Event(), threading.Event()
        class BlockingRouter(self.router):
            def generate_structured(self, **kwargs):
                started.set()
                if not release.wait(5):
                    raise AssertionError('Synthetic provider not released')
                return super().generate_structured(**kwargs)
        self.router = BlockingRouter
        with ThreadPoolExecutor(max_workers=1) as executor:
            work = executor.submit(self.run_worker, first.json()['operation_id'])
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(self.run_worker(second.json()['operation_id'])['status'], 'ALREADY_CLAIMED_OR_CAPACITY')
                self.assertEqual(self.calls, [])
            finally:
                release.set()
            self.assertEqual(work.result(timeout=5)['status'], 'COMPLETED')
        self.assertEqual(self.run_worker(second.json()['operation_id'])['status'], 'COMPLETED')
        self.assertEqual(len(self.calls), 2)

    def test_real_api_connection_close_does_not_cancel_admitted_evaluation(self):
        import http.client
        import threading
        import time
        import uvicorn
        from fixtures.browser_ports import bound_browser_socket
        sock = bound_browser_socket()
        server = uvicorn.Server(uvicorn.Config(create_app(self.store, 'http://127.0.0.1:1', self.root,
                                                        operation_mode='PERSONAL'), log_level='error'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail('Synthetic API did not start')
                time.sleep(.02)
            connection = http.client.HTTPConnection('127.0.0.1', sock.getsockname()[1], timeout=3)
            connection.request('POST', '/profiles/fixture/ai-cost-plan/evaluate/queued',
                               body='{"request_id":"closed-http-ai-intent"}',
                               headers={'Content-Type': 'application/json'})
            response = connection.getresponse()
            self.assertEqual(response.status, 202)
            # Close without consuming the response body, then stop the API.
            connection.close()
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            sock.close()
            self.assertFalse(thread.is_alive())
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.kind == 'AI_EVALUATE_QUEUED')).mappings().one()
        self.assertEqual(operation['state'], 'QUEUED')
        self.assertFalse(operation['cancel_requested'])
        self.assertEqual(self.run_worker(operation['id'])['status'], 'COMPLETED')
        self.assertEqual(len(self.calls), 1)

    def test_cancel_closes_actual_controlled_ollama_transport(self):
        from services.ai.providers import OllamaProvider
        self._assert_cancel_closes_transport(OllamaProvider)

    def test_slow_provider_deadline_is_durable_without_partial_evaluation(self):
        import gc
        import httpx
        import json
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from services.ai.providers import (AIProviderError, OllamaProvider,
            OpenAICompatibleProvider, OpenAIProvider, AzureOpenAIProvider, LocalEndpointProvider)
        from services.ai.tasks import AITaskRouter
        from services.ai.providers import transport as provider_transport

        for provider_type in (OllamaProvider, OpenAICompatibleProvider, OpenAIProvider,
                              AzureOpenAIProvider, LocalEndpointProvider):
            with self.subTest(provider=provider_type.name):
                finish = threading.Event()
                calls = []
                phase_origin = time.monotonic()
                phase_lock = threading.Lock()
                phase_times = {}
                provider_error = [None]
                gc_setup_collected = [None]
                original_watch = provider_transport._RequestGuard.watch

                def record_phase(name):
                    # Fixed call-site labels only: no request, prompt, URL or exception text.
                    with phase_lock:
                        phase_times.setdefault(name, round(time.monotonic() - phase_origin, 6))

                def diagnostic():
                    with phase_lock:
                        snapshot = dict(phase_times)
                    return json.dumps({
                        'provider': provider_type.name, 'clock': 'monotonic',
                        'phase_seconds': snapshot, 'provider_error': provider_error[0],
                        'completed_request_count': len(calls),
                        'server_thread_alive': thread.is_alive(),
                        'gc_setup_collected': gc_setup_collected[0],
                    }, sort_keys=True)

                def watch_with_phase(guard):
                    # Entry only: do not add a cancellation read or reset the deadline.
                    record_phase('watcher_enter')
                    return original_watch(guard)

                class ObservedBody(httpx.SyncByteStream):
                    def __init__(self, stream):
                        self.stream = stream
                        self.observed = False

                    def __iter__(self):
                        for chunk in self.stream:
                            if chunk and not self.observed:
                                self.observed = True
                                record_phase('response_body_read')
                            yield chunk

                    def close(self):
                        return self.stream.close()

                def observe_response(response):
                    record_phase('httpx_response_headers')
                    # Preserve the actual stream, bytes, exceptions and owned close.
                    response.stream = ObservedBody(response.stream)

                answer = AIJobEvaluation(category='REVIEW', rationale='Synthetic').model_dump_json()
                body = json.dumps({'response': answer, 'done': True} if provider_type is OllamaProvider
                    else {'choices': [{'message': {'content': answer}}]}).encode()

                class Handler(BaseHTTPRequestHandler):
                    def do_POST(self):
                        record_phase('handler_enter')
                        self.rfile.read(int(self.headers['Content-Length']))
                        calls.append('synthetic request')
                        record_phase('request_body_read')
                        self.send_response(200)
                        self.send_header('Content-Length', str(len(body)))
                        self.end_headers()
                        record_phase('response_headers_sent')
                        try:
                            for value in body:
                                self.wfile.write(bytes([value]))
                                self.wfile.flush()
                                if finish.wait(.02):
                                    return
                        except (BrokenPipeError, ConnectionResetError):
                            pass

                    def log_message(self, *_args):
                        pass

                server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
                server.daemon_threads = True
                thread = threading.Thread(target=server.serve_forever,
                    kwargs={'poll_interval': .01}, daemon=True)
                thread.start()
                record_phase('server_thread_started')
                # This integration oracle needs to reach the response body.
                # A 150 ms whole-request budget can correctly expire during
                # loopback admission on a busy CI runner, before any POST.
                # The trickled body takes several seconds; keep its timeout
                # and exact one-request/persisted-failure assertions intact.
                request_budget = 1.0
                transport = httpx.Client(trust_env=False, timeout=request_budget,
                    event_hooks={
                        'request': [lambda _request: record_phase('httpx_request')],
                        'response': [observe_response],
                    })

                def client_factory(**_kwargs):
                    record_phase('client_factory')
                    return transport

                provider = provider_type(base_url=f'http://127.0.0.1:{server.server_port}',
                                         client_factory=client_factory)

                class ShortBudgetProvider:
                    capabilities = provider.capabilities

                    def generate(self, **kwargs):
                        kwargs['timeout_seconds'] = request_budget
                        record_phase('provider_generate_enter')
                        try:
                            result = provider.generate(**kwargs)
                        except AIProviderError as error:
                            provider_error[0] = error.code if error.code in {
                                'AI_PROVIDER_CONFIGURATION_INVALID', 'AI_PROVIDER_CANCELLED',
                                'AI_PROVIDER_REQUEST_INVALID', 'AI_PROVIDER_RESPONSE_INVALID',
                                'AI_PROVIDER_RESPONSE_TOO_LARGE', 'AI_PROVIDER_TIMEOUT',
                                'AI_PROVIDER_UNAVAILABLE', 'AI_PROVIDER_HTTP_ERROR',
                            } else 'UNRECOGNIZED_PROVIDER_ERROR'
                            record_phase('provider_error')
                            raise
                        except Exception:
                            provider_error[0] = 'UNEXPECTED_ERROR'
                            record_phase('provider_error')
                            raise
                        record_phase('provider_generate_return')
                        return result

                self.router = lambda configuration: AITaskRouter(configuration,
                    provider_factory=lambda _name: ShortBudgetProvider())
                try:
                    record_phase('queue_enter')
                    admitted = self.client.post('/profiles/fixture/ai-cost-plan/evaluate/queued',
                        json={'request_id': 'slow-provider-' + provider_type.name})
                    self.assertEqual(admitted.status_code, 202, admitted.text)
                    operation_id = admitted.json()['operation_id']
                    # Match the adjacent fixture's setup hygiene. Automatic GC
                    # remains enabled during the unchanged whole-request budget.
                    record_phase('gc_setup_enter')
                    gc_setup_collected[0] = gc.collect()
                    record_phase('gc_setup_return')
                    with patch.object(provider_transport._RequestGuard, 'watch', watch_with_phase):
                        record_phase('worker_enter')
                        result = self.run_worker(operation_id)
                        record_phase('worker_return')
                    self.assertEqual(result['status'], 'BLOCKED', diagnostic())
                    self.assertEqual(result['error_category'], 'AI_ERROR', diagnostic())
                    self.assertEqual(calls, ['synthetic request'], diagnostic())
                    self.assertEqual(provider_error[0], 'AI_PROVIDER_TIMEOUT', diagnostic())
                    with phase_lock:
                        observed_phases = set(phase_times)
                    for boundary in ('request_body_read', 'httpx_response_headers', 'response_body_read'):
                        self.assertIn(boundary, observed_phases, diagnostic())
                    self.assertEqual(self.store.ai_evaluation_history('fixture'), [])
                    reopened = Store(self.url)
                    self.addCleanup(reopened.engine.dispose)
                    with reopened.engine.connect() as connection:
                        state = connection.execute(select(m.operations.c.state).where(
                            m.operations.c.id == operation_id)).scalar_one()
                        self.assertEqual(state, 'BLOCKED')
                    readback = self.new_client().get(
                        '/profiles/fixture/ai-cost-plan/operations/' + operation_id)
                    self.assertEqual(readback.status_code, 200, readback.text)
                    self.assertEqual(readback.json()['state'], 'BLOCKED')
                    self.assertEqual(readback.json()['error'], 'AI_ERROR')
                finally:
                    transport.close()
                    finish.set()
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)

    def test_pre_header_timeout_and_cancellation_are_durable_without_partial_evaluation(self):
        from concurrent.futures import ThreadPoolExecutor
        import gc
        import threading
        import time
        import httpx
        from services.ai.providers import transport as provider_transport
        from services.ai.tasks import AITaskRouter
        from tests.unit.test_ai_header_deadline import HeaderServer, PROVIDERS

        class TimedEvent(threading.Event):
            def __init__(self):
                super().__init__()
                self.observed_at = None
                self._timestamp_lock = threading.Lock()

            def set(self):
                with self._timestamp_lock:
                    if self.observed_at is None:
                        self.observed_at = time.monotonic()
                    super().set()

        for provider_type in PROVIDERS:
            for cancel in (False, True):
                with self.subTest(provider=provider_type.name, cancel=cancel), HeaderServer(provider_type) as server:
                    # Record the boundary at the server actor, not after the
                    # observer thread is eventually scheduled by the runner.
                    server.started = TimedEvent()
                    server.closed = TimedEvent()
                    interrupt_requested = TimedEvent()
                    provider_finished = TimedEvent()
                    watcher_ready = threading.Event()
                    original_watch = provider_transport._RequestGuard.watch
                    original_interrupt = provider_transport._RequestGuard.interrupt

                    def interrupt_with_timestamp(guard, *args, **kwargs):
                        interrupt_requested.set()
                        return original_interrupt(guard, *args, **kwargs)

                    def run_to_terminal():
                        result = self.run_worker(operation_id)
                        # execute_operation returns after the durable terminal
                        # commit. Capture completion in that same worker thread.
                        return result, time.monotonic()

                    def watch_with_readiness(guard):
                        # The partial-header fixture can run before a newly spawned
                        # deadline thread is scheduled on a loaded shard. Prove the
                        # request-owned watcher has entered and checked its guard
                        # before starting the strict provider-boundary timer.
                        guard.check(close_resources=False)
                        watcher_ready.set()
                        return original_watch(guard)

                    budget = 30 if cancel else 2
                    server.client.timeout = httpx.Timeout(budget)
                    class BoundedProvider:
                        capabilities = server.provider.capabilities

                        def generate(self, **kwargs):
                            kwargs['timeout_seconds'] = budget
                            try:
                                return server.provider.generate(**kwargs)
                            finally:
                                provider_finished.set()

                    self.router = lambda configuration: AITaskRouter(configuration,
                        provider_factory=lambda _name: BoundedProvider())
                    admitted = self.client.post('/profiles/fixture/ai-cost-plan/evaluate/queued',
                        json={'request_id': f'headers-{provider_type.name}-{cancel}'})
                    self.assertEqual(admitted.status_code, 202, admitted.text)
                    operation_id = admitted.json()['operation_id']
                    path = '/profiles/fixture/ai-cost-plan/operations/' + operation_id
                    with patch.object(provider_transport._RequestGuard, 'watch',
                                      watch_with_readiness), patch.object(
                            provider_transport._RequestGuard, 'interrupt',
                            interrupt_with_timestamp), ThreadPoolExecutor(max_workers=1) as pool:
                        # Hundreds of earlier API fixtures can leave cyclic
                        # application/route graphs for a process-wide collection.
                        # Drain prior fixture debris during setup; automatic GC
                        # stays enabled throughout the unchanged timed contract.
                        gc_started = time.monotonic()
                        collected = gc.collect()
                        gc_setup_seconds = time.monotonic() - gc_started
                        work = pool.submit(run_to_terminal)
                        self.assertTrue(watcher_ready.wait(3),
                            'Request deadline watcher did not enter its guard')
                        self.assertTrue(server.started.wait(3), 'Pre-header provider boundary not reached')
                        # Timeout starts at the actor-owned POST boundary;
                        # cancellation starts immediately before the cancel API call.
                        start = time.monotonic() if cancel else server.started.observed_at
                        acknowledged_at = None
                        if cancel:
                            acknowledged = self.client.post(path + '/cancel')
                            acknowledged_at = time.monotonic()
                            self.assertEqual(acknowledged.status_code, 200, acknowledged.text)
                        result, terminal_at = work.result(timeout=15)
                        observed_at = time.monotonic()
                        response_closed = server.closed.wait(10)
                        response_closed_at = server.closed.observed_at
                        elapsed = terminal_at - start
                        ack_phase = ('n/a' if acknowledged_at is None else
                                     f'{(acknowledged_at - start) * 1000:.1f}ms')
                        close_phase = ('not observed' if response_closed_at is None else
                                       f'{(response_closed_at - start) * 1000:.1f}ms')
                        interrupt_phase = ('not observed' if interrupt_requested.observed_at is None else
                                           f'{(interrupt_requested.observed_at - start) * 1000:.1f}ms')
                        provider_phase = ('not observed' if provider_finished.observed_at is None else
                                          f'{(provider_finished.observed_at - start) * 1000:.1f}ms')
                        print(f'durable-ai-timing provider={provider_type.name} cancel={cancel}; '
                              f'ack={ack_phase}; interrupt_requested={interrupt_phase}; '
                              f'provider_return={provider_phase}; observed_peer_close={close_phase}; '
                              f'worker_terminal={elapsed * 1000:.1f}ms; '
                              f'observation_lag={(observed_at - terminal_at) * 1000:.1f}ms; '
                              f'fixture_gc={gc_setup_seconds * 1000:.1f}ms/{collected} objects')
                        self.assertLess(elapsed, 10,
                            f'provider={provider_type.name} cancel={cancel}; '
                            f'ack={ack_phase}; interrupt_requested={interrupt_phase}; '
                            f'provider_return={provider_phase}; observed_peer_close={close_phase}; '
                            f'worker_terminal={elapsed * 1000:.1f}ms; '
                            f'fixture_gc={gc_setup_seconds * 1000:.1f}ms/{collected} objects')
                    expected = 'CANCELLED' if cancel else 'BLOCKED'
                    self.assertEqual(result['status'], expected, result)
                    if not cancel:
                        self.assertEqual(result['error_category'], 'AI_ERROR')
                    self.assertTrue(response_closed)
                    self.assertEqual(server.calls, 1)
                    self.assertEqual(self.store.ai_evaluation_history('fixture'), [])
                    reopened = Store(self.url)
                    try:
                        with reopened.engine.connect() as connection:
                            state = connection.execute(select(m.operations.c.state).where(
                                m.operations.c.id == operation_id)).scalar_one()
                            self.assertEqual(state, expected)
                    finally:
                        reopened.engine.dispose()
                    readback = self.new_client().get(path)
                    self.assertEqual(readback.status_code, 200, readback.text)
                    self.assertEqual(readback.json()['state'], expected)
                    if not cancel:
                        self.assertEqual(readback.json()['error'], 'AI_ERROR')

    def test_cancel_closes_actual_controlled_openai_transport(self):
        from services.ai.providers import OpenAIProvider
        self._assert_cancel_closes_transport(OpenAIProvider)

    def test_cancel_closes_actual_controlled_compatible_transport(self):
        from services.ai.providers import OpenAICompatibleProvider
        self._assert_cancel_closes_transport(OpenAICompatibleProvider)

    def test_cancel_closes_actual_controlled_azure_transport(self):
        from services.ai.providers import AzureOpenAIProvider
        self._assert_cancel_closes_transport(AzureOpenAIProvider)

    def test_cancel_closes_actual_controlled_local_transport(self):
        from services.ai.providers import LocalEndpointProvider
        self._assert_cancel_closes_transport(LocalEndpointProvider)

    def _assert_cancel_closes_transport(self, provider_type):
        import socket
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from services.ai.tasks import AITaskRouter
        started, closed, finish = threading.Event(), threading.Event(), threading.Event()
        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200)
                self.send_header('Content-Length', '1000')
                self.end_headers()
                self.wfile.write(b'{')
                self.wfile.flush()
                started.set()
                self.connection.settimeout(40)
                try:
                    if self.connection.recv(1) == b'':
                        closed.set()
                except (ConnectionResetError, BrokenPipeError):
                    closed.set()
                except socket.timeout:
                    pass
                finish.wait(40)
            def log_message(self, *_args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        response = self.queue()
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()['operation_id']
        provider = provider_type(base_url=f'http://127.0.0.1:{server.server_port}')
        self.router = lambda configuration: AITaskRouter(configuration, provider_factory=lambda _name: provider)
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                work = executor.submit(self.run_worker, operation_id)
                try:
                    self.assertTrue(started.wait(3), 'Controlled provider call did not start')
                    acknowledged = self.new_client().post('/profiles/fixture/ai-cost-plan/operations/' + operation_id + '/cancel')
                    self.assertEqual(acknowledged.status_code, 200, acknowledged.text)
                    self.assertTrue(closed.wait(10), 'Cancellation did not close controlled transport promptly')
                finally:
                    finish.set()
                self.assertEqual(work.result(timeout=15)['status'], 'CANCELLED')
            self.assertEqual(self.store.ai_evaluation_history('fixture'), [])
            reopened = Store(self.url)
            self.addCleanup(reopened.engine.dispose)
            with reopened.engine.connect() as connection:
                persisted = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one()
                self.assertEqual(persisted['state'], 'CANCELLED')
            readback = self.new_client().get('/profiles/fixture/ai-cost-plan/operations/' + operation_id)
            self.assertEqual(readback.status_code, 200, readback.text)
            self.assertEqual(readback.json()['state'], 'CANCELLED')
        finally:
            finish.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
