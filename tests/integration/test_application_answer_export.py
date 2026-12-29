"""Question-aware reusable answers and immutable, manually reviewed exports."""
import hashlib
from pathlib import Path
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from sqlalchemy import select, update
from tests.answer_approval_fixtures import review_saved_answer
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class ApplicationAnswerExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.store.save_profile(PROFILE)
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
        job = self.store.jobs()[0]
        self.application_id = prepare(self.store, job['id'], 'fixture', self.root)
        self.export_url = f'/profiles/fixture/applications/{self.application_id}/answers/export'
        self.client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root))

    def review(self, question, answer_id):
        """The user reviews this saved answer for this question and application."""
        review_saved_answer(self.store, 'fixture', self.application_id, question, answer_id)

    def put_profile(self, profile):
        payload = dict(profile)
        current = next((row for row in self.store.profiles() if row['id'] == payload['id']), None)
        if current and 'expected_version' not in payload:
            payload['expected_version'] = current['version']
        return self.client.put('/profiles', json=payload)

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_answer_confidence_thresholds_are_profile_scoped_and_survive_reopen(self):
        self.store.save_profile(dict(PROFILE, id='other', name='Other fixture',
                                     email='other@example.test'))
        endpoint = '/profiles/fixture/application-answer-confidence-thresholds'
        other_endpoint = '/profiles/other/application-answer-confidence-thresholds'
        defaults = self.client.get(endpoint)
        self.assertEqual(defaults.status_code, 200, defaults.text)
        self.assertEqual(defaults.json()['policy'], {
            'minimum_saved_answer_confidence': 80,
            'minimum_question_match_confidence': 0.75,
            'tier_thresholds': {
                'EXACT_APPROVED': 1.0, 'NORMALIZED_APPROVED': 0.99,
                'STRONG_SEMANTIC': 0.95, 'FUZZY_APPROVED': 0.75,
                'GENERATED_FACTUAL': 0.85, 'UNKNOWN': 0.3,
            },
        })

        saved = self.client.put(endpoint, json={
            'minimum_saved_answer_confidence': 90,
            'minimum_question_match_confidence': 0.9,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.client.get(other_endpoint).json()['policy'], {
            'minimum_saved_answer_confidence': 80,
            'minimum_question_match_confidence': 0.75,
            'tier_thresholds': {
                'EXACT_APPROVED': 1.0, 'NORMALIZED_APPROVED': 0.99,
                'STRONG_SEMANTIC': 0.95, 'FUZZY_APPROVED': 0.75,
                'GENERATED_FACTUAL': 0.85, 'UNKNOWN': 0.3,
            },
        })
        self.assertEqual(self.client.get(
            '/profiles/missing/application-answer-confidence-thresholds').status_code, 404)

        self.store.engine.dispose()
        from packages.persistence.store import Store
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.client.close()
        self.client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root))
        self.assertEqual(self.client.get(endpoint).json()['policy'], {
            'minimum_saved_answer_confidence': 90,
            'minimum_question_match_confidence': 0.9,
            'tier_thresholds': {
                'EXACT_APPROVED': 1.0, 'NORMALIZED_APPROVED': 0.99,
                'STRONG_SEMANTIC': 0.95, 'FUZZY_APPROVED': 0.75,
                'GENERATED_FACTUAL': 0.85, 'UNKNOWN': 0.3,
            },
        })

    def test_invalid_answer_confidence_thresholds_are_rejected(self):
        endpoint = '/profiles/fixture/application-answer-confidence-thresholds'
        for policy in (
            {'minimum_saved_answer_confidence': -1, 'minimum_question_match_confidence': 0.75},
            {'minimum_saved_answer_confidence': 101, 'minimum_question_match_confidence': 0.75},
            {'minimum_saved_answer_confidence': 80, 'minimum_question_match_confidence': 1.1},
        ):
            response = self.client.put(endpoint, json=policy)
            self.assertEqual(response.status_code, 422, response.text)

    def test_current_answer_threshold_is_rechecked_by_export(self):
        profile = dict(PROFILE, answers=[{
            'id': 'years-experience', 'question': 'How many years of experience?',
            'text': 'Five years', 'source': 'User review', 'verified': True,
            'user_approved': True, 'confidence': 85,
        }])
        self.assertEqual(self.put_profile(profile).status_code, 200)
        self.review('How many years of experience?', 'years-experience')
        policy_url = '/profiles/fixture/application-answer-confidence-thresholds'
        self.assertEqual(self.client.put(policy_url, json={
            'minimum_saved_answer_confidence': 90,
            'minimum_question_match_confidence': 0.75,
        }).status_code, 200)
        item = {'question': 'How many years of experience?', 'answer_id': 'years-experience',
                'text': 'Five years', 'reviewed': True}
        denied = self.client.post(self.export_url,
                                  json={'profile_id': 'fixture', 'items': [item]})
        self.assertEqual(denied.status_code, 422, denied.text)

        self.assertEqual(self.client.put(policy_url, json={
            'minimum_saved_answer_confidence': 80,
            'minimum_question_match_confidence': 0.75,
        }).status_code, 200)
        accepted = self.client.post(self.export_url,
                                    json={'profile_id': 'fixture', 'items': [item]})
        self.assertEqual(accepted.status_code, 201, accepted.text)

    def test_confidence_boundaries_manual_answers_and_external_submission_control(self):
        profile = dict(PROFILE, answers=[{
            'id': 'years-experience',
            'question': 'How many years of professional experience have you had, please?',
            'text': 'Five synthetic years', 'source': 'Synthetic user review',
            'verified': True, 'user_approved': True, 'confidence': 85,
        }])
        self.assertEqual(self.put_profile(profile).status_code, 200)
        policy_url = '/profiles/fixture/application-answer-confidence-thresholds'
        item = {
            'question': 'How many years of professional experience have you had?',
            'answer_id': 'years-experience', 'text': 'Five synthetic years', 'reviewed': True,
        }
        self.review(item['question'], 'years-experience')
        self.assertEqual(self.client.put(policy_url, json={
            'minimum_saved_answer_confidence': 85,
            'minimum_question_match_confidence': 0.9,
        }).status_code, 200)
        accepted = self.client.post(self.export_url,
                                    json={'profile_id': 'fixture', 'items': [item]})
        self.assertEqual(accepted.status_code, 201, accepted.text)
        self.assertEqual(accepted.json()['external_submission'], 'OFF')

        self.assertEqual(self.client.put(policy_url, json={
            'minimum_saved_answer_confidence': 86,
            'minimum_question_match_confidence': 0.9,
        }).status_code, 200)
        self.assertEqual(self.client.post(
            self.export_url, json={'profile_id': 'fixture', 'items': [item]}).status_code, 422)
        self.assertEqual(self.client.put(policy_url, json={
            'minimum_saved_answer_confidence': 85,
            'minimum_question_match_confidence': 0.901,
        }).status_code, 200)
        self.assertEqual(self.client.post(
            self.export_url, json={'profile_id': 'fixture', 'items': [item]}).status_code, 422)

        self.assertEqual(self.client.put(policy_url, json={
            'minimum_saved_answer_confidence': 100,
            'minimum_question_match_confidence': 1.0,
        }).status_code, 200)
        manual = self.client.post(self.export_url, json={'profile_id': 'fixture', 'items': [{
            'question': 'What did you learn from a synthetic project?',
            'text': 'I learned to test carefully.', 'reviewed': True,
        }]})
        self.assertEqual(manual.status_code, 201, manual.text)
        self.assertEqual(manual.json()['external_submission'], 'OFF')

    def test_substantive_answer_edit_resets_approval_and_survives_reload(self):
        profile = dict(PROFILE, answers=[{
            'id': 'years-experience', 'question': 'How many years of experience?',
            'text': 'Five years', 'source': 'User review', 'verified': True,
            'user_approved': True, 'confidence': 95,
        }])
        first = self.put_profile(profile)
        self.assertEqual(first.status_code, 200, first.text)
        old_version = first.json()['version']

        profile['answers'][0]['text'] = 'About six years'
        second = self.put_profile(profile)
        self.assertEqual(second.status_code, 200, second.text)
        saved = self.client.get('/profiles/fixture').json()['answers'][0]
        self.assertEqual(saved['text'], 'About six years')
        self.assertFalse(saved['verified'])
        self.assertFalse(saved['user_approved'])
        self.assertEqual(self.store.profile('fixture', old_version)['answers'][0]['text'], 'Five years')
        profile['answers'][0].update(verified=False, user_approved=False)
        stable = self.put_profile(profile)
        self.assertEqual(stable.status_code, 200, stable.text)
        self.assertEqual(stable.json()['version'], second.json()['version'])

    def test_answer_and_contact_edits_rebind_unchanged_match_snapshot(self):
        previous = self.client.get('/profiles/fixture').json()
        old_version = previous['version']
        with self.store.engine.connect() as connection:
            prior = connection.execute(select(m.matches).where(
                m.matches.c.profile_id == 'fixture',
                m.matches.c.profile_version == old_version).order_by(m.matches.c.job_id)).mappings().all()
        self.assertTrue(prior, 'fixture discovery must create a match snapshot')

        profile = dict(PROFILE, contact=dict(previous['contact']), answers=[{
            'id': 'new-question', 'question': 'How do you approach teamwork?',
            'text': 'I work collaboratively.', 'source': 'Synthetic test',
            'verified': False, 'user_approved': False, 'confidence': 100,
        }])
        profile['contact']['city'] = 'Synthetic City'
        saved = self.put_profile(profile)
        self.assertEqual(saved.status_code, 200, saved.text)
        new_version = saved.json()['version']
        self.assertNotEqual(old_version, new_version)

        with self.store.engine.connect() as connection:
            rebound = connection.execute(select(m.matches).where(
                m.matches.c.profile_id == 'fixture',
                m.matches.c.profile_version == new_version).order_by(m.matches.c.job_id)).mappings().all()
        self.assertEqual([
            (row['job_id'], row['score'], row['missing'], row['components']) for row in rebound
        ], [
            (row['job_id'], row['score'], row['missing'], row['components']) for row in prior
        ])

    def test_export_requires_explicit_review_and_exact_approved_answer(self):
        profile = dict(PROFILE, answers=[{
            'id': 'years-experience', 'question': 'How many years of experience?',
            'text': 'Five years', 'source': 'User review', 'verified': True,
            'user_approved': True, 'confidence': 95,
        }])
        self.assertEqual(self.put_profile(profile).status_code, 200)

        bank = self.client.get(f'/profiles/fixture/applications/{self.application_id}/answers')
        self.assertEqual(bank.status_code, 200)
        self.assertEqual(bank.json()['answers'][0]['question'], profile['answers'][0]['question'])
        self.assertEqual(self.client.get(f'/profiles/other/applications/{self.application_id}/answers').status_code, 404)

        base = {'question': 'How many years of experience?', 'answer_id': 'years-experience',
                'text': 'Five years'}
        self.assertEqual(self.client.post(self.export_url,
                         json={'profile_id':'fixture','items': [dict(base, reviewed=False)]}).status_code, 422)
        self.assertEqual(self.client.post(self.export_url,
                         json={'profile_id':'fixture','items': [dict(base, question='What is your favorite color?', reviewed=True)]}).status_code, 422)
        self.assertEqual(self.client.post(self.export_url,
                         json={'profile_id':'fixture','items': [dict(base, question='Are you authorized to work in the US?', reviewed=True)]}).status_code, 422)
        self.assertEqual(self.client.post(self.export_url,
                         json={'profile_id':'fixture','items': [dict(base, question='What are your salary expectations?', reviewed=True)]}).status_code, 422)
        self.assertEqual(self.client.post('/profiles/other/applications/'+self.application_id+'/answers/export',
                         json={'profile_id':'other','items': [dict(base, reviewed=True)]}).status_code, 404)
        self.assertEqual(self.client.post(self.export_url, json={'profile_id':'fixture','items':[
            {'question':'What do you want?', 'text':'', 'reviewed':True}]}).status_code, 422)

        reused = {'profile_id': 'fixture', 'items': [
            dict(base, question='HOW MANY YEARS OF EXPERIENCE?', reviewed=True)]}
        # A profile-approved answer is not reused until reviewed for this application.
        unreviewed = self.client.post(self.export_url, json=reused)
        self.assertEqual(unreviewed.status_code, 422, unreviewed.text)
        self.assertIn('require review for this application', unreviewed.json()['detail'])
        self.review('HOW MANY YEARS OF EXPERIENCE?', 'years-experience')
        response = self.client.post(self.export_url, json=reused)
        self.assertEqual(response.status_code, 201, response.text)
        document_id = response.json()['document_id']
        exported = self.client.get(f'/profiles/fixture/documents/{document_id}/txt')
        self.assertEqual(exported.status_code, 200)
        self.assertIn('Five years', exported.text)
        self.assertEqual(self.client.get(f'/profiles/other/documents/{document_id}/txt').status_code, 404)
        self.assertEqual(self.client.get(f'/documents/{document_id}/txt').status_code, 404)
        self.assertEqual(self.client.get(
            f'/profiles/other/applications/{self.application_id}/documents').status_code, 404)
        self.assertEqual(self.client.get(
            f'/applications/{self.application_id}/documents').status_code, 404)
        documents = self.client.get(
            f'/profiles/fixture/applications/{self.application_id}/documents').json()['documents']
        row = next(item for item in documents if item['id'] == document_id)
        self.assertEqual(row['kind'], 'application-answer-export')
        self.assertEqual(row['sha256']['txt'], hashlib.sha256(exported.content).hexdigest())
        self.assertEqual(row['generation_context']['items'][0]['answer_id'], 'years-experience')
        self.assertEqual(row['generation_context']['items'][0]['saved_question'],
                         'How many years of experience?')
        self.assertEqual(row['generation_context']['items'][0]['match_method'],
                         'EXACT_NORMALIZATION')
        # The asked wording differs from the saved question only by case.
        self.assertEqual(row['generation_context']['items'][0]['match_score'], 0.99)
        self.assertEqual(row['profile_version'], self.client.get('/profiles/fixture').json()['version'])
        before = [e for e in self.client.get('/profiles/fixture/audit-history').json()['events']
                  if e['type'] == 'APPLICATION_ANSWERS_EXPORTED']
        self.assertEqual(len(before), 1)
        with self.store.engine.begin() as connection:
            audit = connection.execute(select(m.audit).where(
                m.audit.c.action == 'APPLICATION_ANSWERS_EXPORTED')).mappings().one()
            self.assertEqual(audit['payload']['subject_snapshot'],
                             {'subject': before[0]['subject'], 'company': before[0]['company']})
            self.assertEqual(audit['payload']['application_context']['profile_id'], 'fixture')
            connection.execute(update(m.jobs).values(title='Later answer-export title'))
            connection.execute(update(m.companies).values(name='Later answer-export employer'))
        after = [e for e in self.client.get('/profiles/fixture/audit-history').json()['events']
                 if e['type'] == 'APPLICATION_ANSWERS_EXPORTED']
        self.assertEqual(after, before)

    def test_export_rejects_reusable_answer_for_opposite_polarity_without_creating_document(self):
        profile = dict(PROFILE, answers=[{
            'id': 'production-systems',
            'question': 'Have you supported production systems?',
            'text': 'I have supported synthetic production systems.',
            'source': 'Synthetic profile', 'verified': True,
            'user_approved': True, 'confidence': 95,
        }])
        self.assertEqual(self.put_profile(profile).status_code, 200)
        before_count = self.store.count('documents')

        response = self.client.post(self.export_url, json={
            'profile_id': 'fixture',
            'items': [{
                'question': 'Have you not supported production systems?',
                'answer_id': 'production-systems',
                'text': 'I have supported synthetic production systems.',
                'reviewed': True,
            }],
        })

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.store.count('documents'), before_count)
        documents = self.client.get(
            f'/profiles/fixture/applications/{self.application_id}/documents'
        ).json()['documents']
        self.assertFalse(any(row['kind'] == 'application-answer-export' for row in documents))

    def test_fuzzy_and_curated_semantic_matches_export_with_recomputed_provenance(self):
        profile = dict(PROFILE, answers=[
            {
                'id': 'experience-years',
                'question': 'How many years of professional experience have you had, please?',
                'text': 'Seven synthetic years', 'source': 'Synthetic profile record',
                'verified': True, 'user_approved': True, 'confidence': 94,
            },
            {
                'id': 'programming-languages',
                'question': 'Which programming languages have you used?',
                'text': 'Python and TypeScript in synthetic projects',
                'source': 'Synthetic project inventory',
                'verified': True, 'user_approved': True, 'confidence': 91,
            },
            {
                'id': 'cloud-platforms',
                'question': 'Which cloud platforms have you worked with?',
                'text': 'Synthetic experience with two cloud platforms',
                'source': 'Synthetic infrastructure inventory',
                'verified': True, 'user_approved': True, 'confidence': 92,
            },
            {
                'id': 'itsm-tools',
                'question': 'Which IT service management tools have you used?',
                'text': 'Synthetic experience with a sample service desk platform',
                'source': 'Synthetic IT operations inventory',
                'verified': True, 'user_approved': True, 'confidence': 93,
            },
        ])
        saved = self.put_profile(profile)
        self.assertEqual(saved.status_code, 200, saved.text)
        for question, answer_id in (
            ('How many years of professional experience have you had?', 'experience-years'),
            ('What coding languages have you worked with?', 'programming-languages'),
            ('What cloud providers have you used?', 'cloud-platforms'),
            ('Which ITSM tools have you used?', 'itsm-tools'),
        ):
            self.review(question, answer_id)

        response = self.client.post(self.export_url, json={
            'profile_id': 'fixture',
            'items': [
                {
                    'question': 'How many years of professional experience have you had?',
                    'answer_id': 'experience-years', 'text': 'Seven synthetic years',
                    'reviewed': True,
                },
                {
                    'question': 'What coding languages have you worked with?',
                    'answer_id': 'programming-languages',
                    'text': 'Python and TypeScript in synthetic projects',
                    'reviewed': True,
                },
                {
                    'question': 'What cloud providers have you used?',
                    'answer_id': 'cloud-platforms',
                    'text': 'Synthetic experience with two cloud platforms',
                    'reviewed': True,
                },
                {
                    'question': 'Which ITSM tools have you used?',
                    'answer_id': 'itsm-tools',
                    'text': 'Synthetic experience with a sample service desk platform',
                    'reviewed': True,
                },
            ],
        })
        self.assertEqual(response.status_code, 201, response.text)

        document_id = response.json()['document_id']
        documents = self.client.get(
            f'/profiles/fixture/applications/{self.application_id}/documents'
        ).json()['documents']
        row = next(item for item in documents if item['id'] == document_id)
        entries = row['generation_context']['items']
        self.assertEqual(entries[0]['answer_id'], 'experience-years')
        self.assertEqual(entries[0]['match_method'], 'FUZZY')
        self.assertGreaterEqual(entries[0]['match_score'], 0.75)
        self.assertEqual(entries[0]['saved_question'],
                         'How many years of professional experience have you had, please?')
        self.assertEqual(entries[0]['source'], 'Synthetic profile record')
        self.assertEqual(entries[0]['confidence'], 94)
        self.assertEqual(entries[1]['answer_id'], 'programming-languages')
        self.assertEqual(entries[1]['match_method'], 'CURATED_SEMANTIC')
        self.assertEqual(entries[1]['match_score'], 0.95)
        self.assertEqual(entries[1]['saved_question'],
                         'Which programming languages have you used?')
        self.assertEqual(entries[1]['source'], 'Synthetic project inventory')
        self.assertEqual(entries[1]['confidence'], 91)
        self.assertEqual(entries[2]['answer_id'], 'cloud-platforms')
        self.assertEqual(entries[2]['match_method'], 'CURATED_SEMANTIC')
        self.assertEqual(entries[2]['match_score'], 0.95)
        self.assertEqual(entries[2]['saved_question'],
                         'Which cloud platforms have you worked with?')
        self.assertEqual(entries[3]['answer_id'], 'itsm-tools')
        self.assertEqual(entries[3]['match_method'], 'CURATED_SEMANTIC')
        self.assertEqual(entries[3]['match_score'], 0.95)
        self.assertEqual(entries[3]['saved_question'],
                         'Which IT service management tools have you used?')
        self.assertEqual(entries[3]['source'], 'Synthetic IT operations inventory')
        self.assertEqual(entries[3]['confidence'], 93)
        exported = self.client.get(f'/profiles/fixture/documents/{document_id}/txt')
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(row['sha256']['txt'], hashlib.sha256(exported.content).hexdigest())
        self.assertEqual(row['profile_version'], saved.json()['version'])
        self.assertEqual(self.client.get(
            f'/profiles/other/documents/{document_id}/txt').status_code, 404)

        profile['answers'][0]['source'] = 'Changed source requires new review'
        updated = self.put_profile(profile)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertFalse(self.client.get('/profiles/fixture').json()['answers'][0]['user_approved'])
        stale_export = self.client.post(self.export_url, json={
            'profile_id': 'fixture',
            'items': [{
                'question': 'How many years of professional experience have you had?',
                'answer_id': 'experience-years', 'text': 'Seven synthetic years',
                'reviewed': True,
            }],
        })
        self.assertEqual(stale_export.status_code, 422, stale_export.text)
        still_historical = self.client.get(f'/profiles/fixture/documents/{document_id}/txt')
        self.assertEqual(hashlib.sha256(still_historical.content).hexdigest(), row['sha256']['txt'])

    def test_weekend_answer_export_persists_reviewed_semantic_match_provenance(self):
        profile = dict(PROFILE, answers=[{
            'id': 'synthetic-weekend-availability',
            'question': 'Can you work on weekends?',
            'text': 'Synthetic fixture answer: weekend shifts are possible.',
            'source': 'Synthetic profile fixture',
            'verified': True, 'user_approved': True, 'confidence': 96,
        }])
        saved = self.put_profile(profile)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.review('Are you available to work weekends?', 'synthetic-weekend-availability')

        response = self.client.post(self.export_url, json={
            'profile_id': 'fixture',
            'items': [{
                'question': 'Are you available to work weekends?',
                'answer_id': 'synthetic-weekend-availability',
                'text': profile['answers'][0]['text'],
                'reviewed': True,
            }],
        })
        self.assertEqual(response.status_code, 201, response.text)
        document_id = response.json()['document_id']
        self.assertEqual(response.json()['external_submission'], 'OFF')

        documents = self.client.get(
            f'/profiles/fixture/applications/{self.application_id}/documents'
        ).json()['documents']
        row = next(item for item in documents if item['id'] == document_id)
        item = row['generation_context']['items'][0]
        self.assertEqual(row['kind'], 'application-answer-export')
        self.assertEqual(row['profile_version'], saved.json()['version'])
        self.assertEqual(item['answer_mode'], 'REVIEWED_REUSE')
        self.assertEqual(item['answer_id'], 'synthetic-weekend-availability')
        self.assertEqual(item['saved_question'], 'Can you work on weekends?')
        self.assertEqual(item['match_method'], 'CURATED_SEMANTIC')
        self.assertEqual(item['match_score'], 0.95)
        self.assertEqual(item['source'], 'Synthetic profile fixture')
        self.assertEqual(item['confidence'], 96)
        self.assertEqual(item['minimum_question_match_confidence'], 0.75)

        exported = self.client.get(f'/profiles/fixture/documents/{document_id}/txt')
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(row['sha256']['txt'], hashlib.sha256(exported.content).hexdigest())
        self.assertIn('Synthetic fixture answer:', exported.text)

        restarted = Store(self.store.url)
        try:
            with restarted.engine.connect() as connection:
                persisted = connection.execute(select(m.documents).where(
                    m.documents.c.id == document_id)).mappings().one()
            self.assertEqual(persisted['generation_context']['items'][0], item)
            self.assertEqual(persisted['sha256']['txt'], row['sha256']['txt'])
        finally:
            restarted.engine.dispose()

    def test_api_recomputes_weekend_match_threshold_before_any_export_write(self):
        profile = dict(PROFILE, answers=[{
            'id': 'synthetic-weekend-availability',
            'question': 'Can you work on weekends?',
            'text': 'Synthetic fixture answer: weekend shifts are possible.',
            'source': 'Synthetic profile fixture',
            'verified': True, 'user_approved': True, 'confidence': 96,
        }])
        self.assertEqual(self.put_profile(profile).status_code, 200)
        policy_url = '/profiles/fixture/application-answer-confidence-thresholds'
        policy = self.client.put(policy_url, json={
            'minimum_saved_answer_confidence': 80,
            'minimum_question_match_confidence': 0.96,
        })
        self.assertEqual(policy.status_code, 200, policy.text)
        before_count = self.store.count('documents')

        rejected = self.client.post(self.export_url, json={
            'profile_id': 'fixture',
            'items': [{
                'question': 'Are you available to work weekends?',
                'answer_id': 'synthetic-weekend-availability',
                'text': profile['answers'][0]['text'],
                'reviewed': True,
            }],
        })

        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(self.store.count('documents'), before_count)
        documents = self.client.get(
            f'/profiles/fixture/applications/{self.application_id}/documents'
        ).json()['documents']
        self.assertFalse(any(row['kind'] == 'application-answer-export' for row in documents))
        answers_root = self.root / self.application_id / 'answers'
        self.assertFalse(answers_root.exists() and any(path.is_file() for path in answers_root.rglob('*')))

    def test_avoid_list_blocks_reviewed_answer_before_export_and_does_not_leak_other_answers(self):
        profile = dict(PROFILE, preferences={'avoid_terms': ['North Star']}, answers=[{
            'id': 'years-experience', 'question': 'How many years of experience?',
            'text': 'Five years supporting North Star systems.', 'source': 'Synthetic review',
            'verified': True, 'user_approved': True, 'confidence': 95,
        }])
        saved = self.put_profile(profile)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.review('How many years of experience?', 'years-experience')
        response = self.client.post(self.export_url, json={'profile_id': 'fixture', 'items': [{
            'question': 'How many years of experience?',
            'answer_id': 'years-experience',
            'text': profile['answers'][0]['text'], 'reviewed': True,
        }]})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()['detail']['code'], 'AVOID_LIST_BLOCKED')
        self.assertIn('application answer 1', response.json()['detail']['message'])
        self.assertIn('North Star', response.json()['detail']['message'])
        self.assertNotIn('Five years supporting', response.json()['detail']['message'])
        self.assertEqual(self.store.count('documents'), 2)

    def test_current_avoid_list_disables_download_of_an_older_answer_export(self):
        profile = dict(PROFILE, answers=[{
            'id': 'years-experience', 'question': 'How many years of experience?',
            'text': 'Five years of user-confirmed experience.', 'source': 'Synthetic review',
            'verified': True, 'user_approved': True, 'confidence': 95,
        }])
        self.assertEqual(self.put_profile(profile).status_code, 200)
        self.review('How many years of experience?', 'years-experience')
        payload = {'profile_id': 'fixture', 'items': [{
            'question': 'How many years of experience?', 'answer_id': 'years-experience',
            'text': profile['answers'][0]['text'], 'reviewed': True,
        }]}
        exported = self.client.post(self.export_url, json=payload)
        self.assertEqual(exported.status_code, 201, exported.text)
        document_id = exported.json()['document_id']
        profile['preferences'] = {'avoid_terms': ['user-confirmed']}
        self.assertEqual(self.put_profile(profile).status_code, 200)
        blocked = self.client.get(f'/profiles/fixture/documents/{document_id}/txt')
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(blocked.json()['detail']['code'], 'AVOID_LIST_BLOCKED')
        history = self.client.get(
            f'/profiles/fixture/applications/{self.application_id}/documents').json()['documents']
        row = next(item for item in history if item['id'] == document_id)
        self.assertIn('user-confirmed', row['avoid_list_error'])

    def test_avoid_list_edits_rebind_existing_matches_without_rescoring(self):
        old_profile = self.client.get('/profiles/fixture').json()
        with self.store.engine.connect() as connection:
            old_matches = connection.execute(select(m.matches).where(
                m.matches.c.profile_id == 'fixture',
                m.matches.c.profile_version == old_profile['version']).order_by(m.matches.c.job_id)
            ).mappings().all()
        self.assertTrue(old_matches)
        profile = dict(PROFILE, preferences={'avoid_terms': ['Python']})
        saved = self.put_profile(profile)
        self.assertEqual(saved.status_code, 200, saved.text)
        new_version = saved.json()['version']
        with self.store.engine.connect() as connection:
            new_matches = connection.execute(select(m.matches).where(
                m.matches.c.profile_id == 'fixture',
                m.matches.c.profile_version == new_version).order_by(m.matches.c.job_id)
            ).mappings().all()
        self.assertEqual([(row['job_id'], row['score']) for row in new_matches],
                         [(row['job_id'], row['score']) for row in old_matches])

    def test_unapproved_answer_cannot_be_reused(self):
        profile = dict(PROFILE, answers=[{
            'id': 'years-experience', 'question': 'How many years of experience?',
            'text': 'Five years', 'source': 'Manual entry', 'verified': False,
            'user_approved': False, 'confidence': 95,
        }])
        self.assertEqual(self.put_profile(profile).status_code, 200)
        response = self.client.post(self.export_url, json={'profile_id':'fixture','items':[{
            'question':'How many years of experience?', 'answer_id':'years-experience',
            'text':'Five years', 'reviewed':True,
        }]})
        self.assertEqual(response.status_code, 422)

    def test_sensitive_answer_variants_cannot_reuse_the_approved_bank(self):
        questions = [
            'What is your ethnic origin?',
            'What is your religious affiliation?',
            'Do you have disabilities?',
            'Have you ever been convicted of a crime?',
            'What are your conflicts of interest?',
            'Are you authorized to work in the United States?',
            'Are you eligible to work in the United States?',
            'What is your salary expectation?',
        ]
        profile = dict(PROFILE, answers=[{
            'id': f'sensitive-{index}', 'question': question,
            'text': 'Fictional approved response', 'source': 'Synthetic test',
            'verified': True, 'user_approved': True, 'confidence': 100,
        } for index, question in enumerate(questions)])
        self.assertEqual(self.put_profile(profile).status_code, 200)

        for index, question in enumerate(questions):
            with self.subTest(question=question):
                response = self.client.post(self.export_url, json={
                    'profile_id': 'fixture', 'items': [{
                        'question': question, 'text': 'Fictional approved response',
                        'answer_id': f'sensitive-{index}', 'reviewed': True,
                    }],
                })
                self.assertEqual(response.status_code, 422, response.text)

    def test_document_generation_off_refuses_answer_export_before_writes(self):
        state = self.client.get('/profiles/fixture/automation-switches').json()
        switches = dict(state['switches'], document_generation_enabled=False)
        saved = self.client.put('/profiles/fixture/automation-switches', json={
            'expected_version': state['version'], 'switches': switches})
        self.assertEqual(saved.status_code, 200, saved.text)
        with self.store.engine.connect() as connection:
            before = connection.execute(select(m.documents.c.id).where(
                m.documents.c.application_id == self.application_id)).all()
        response = self.client.post(self.export_url, json={
            'profile_id': 'fixture',
            'items': [{'question': 'Why this role?', 'text': 'Relevant work.', 'reviewed': True}],
        })
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['code'],
                         'AUTOMATION_DOCUMENT_GENERATION_DISABLED')
        with self.store.engine.connect() as connection:
            after = connection.execute(select(m.documents.c.id).where(
                m.documents.c.application_id == self.application_id)).all()
        self.assertEqual(after, before)

    def test_profile_edit_cannot_overtake_an_answer_export_snapshot(self):
        question = 'How many years of experience?'
        profile = dict(PROFILE, answers=[{
            'id': 'years-experience', 'question': question,
            'text': 'Five years', 'source': 'Synthetic test',
            'verified': True, 'user_approved': True, 'confidence': 95,
        }])
        expected = self.store.profile('fixture')['version']
        profile['expected_version'] = expected
        saved = self.put_profile(profile)
        self.assertEqual(saved.status_code, 200)
        prior_version = saved.json()['version']
        self.review(question, 'years-experience')
        export_payload = {'profile_id': 'fixture', 'items': [{
            'question': question, 'answer_id': 'years-experience',
            'text': 'Five years', 'reviewed': True,
        }]}
        edited = dict(PROFILE, expected_version=prior_version,
                      answers=[dict(profile['answers'][0], text='About six years')])

        original_profile = self.store.profile
        snapshot_loaded, continue_export = Event(), Event()

        def pause_after_snapshot(profile_id, version=None, connection=None):
            result = original_profile(profile_id, version, connection)
            if profile_id == 'fixture' and not snapshot_loaded.is_set():
                snapshot_loaded.set()
                if not continue_export.wait(10):
                    raise TimeoutError('Test did not release paused answer export')
            return result

        self.store.profile = pause_after_snapshot
        export_client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root))
        update_client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root))
        update_started, update_finished = Event(), Event()
        results = {}

        def export_once():
            results['export'] = export_client.post(self.export_url, json=export_payload)

        def update_once():
            update_started.set()
            try:
                results['update'] = update_client.put('/profiles', json=edited)
            finally:
                update_finished.set()

        export_thread = ThreadPoolExecutor(max_workers=1)
        update_thread = ThreadPoolExecutor(max_workers=1)
        try:
            exporting = export_thread.submit(export_once)
            self.assertTrue(snapshot_loaded.wait(5), 'Export did not read the approved answer')
            updating = update_thread.submit(update_once)
            self.assertTrue(update_started.wait(5), 'Profile update did not start')
            # With a profile-row lock held until the document commit, this update
            # cannot commit between the approval read and the export version write.
            self.assertFalse(update_finished.wait(0.5), 'Profile edit overtook the locked export snapshot')
            continue_export.set()
            exporting.result(timeout=10)
            updating.result(timeout=10)
        finally:
            continue_export.set()
            export_thread.shutdown(wait=True)
            update_thread.shutdown(wait=True)
            export_client.close()
            update_client.close()
            self.store.profile = original_profile

        self.assertEqual(results['export'].status_code, 201, results['export'].text)
        self.assertEqual(results['update'].status_code, 200, results['update'].text)
        current = self.store.profile('fixture')
        self.assertFalse(current['answers'][0]['verified'])
        self.assertFalse(current['answers'][0]['user_approved'])
        document_id = results['export'].json()['document_id']
        exported = self.client.get(
            f'/profiles/fixture/applications/{self.application_id}/documents').json()['documents']
        row = next(document for document in exported if document['id'] == document_id)
        self.assertEqual(row['profile_version'], prior_version)

    def test_stale_profile_save_cannot_restore_previously_approved_answer(self):
        approved = dict(PROFILE, answers=[{
            'id': 'years-experience', 'question': 'How many years of experience?',
            'text': 'Five years', 'source': 'Synthetic test',
            'verified': True, 'user_approved': True, 'confidence': 95,
        }])
        approved['expected_version'] = self.store.profile('fixture')['version']
        saved = self.put_profile(approved)
        self.assertEqual(saved.status_code, 200)
        stale_payload = dict(approved, expected_version=saved.json()['version'])
        changed = dict(approved, expected_version=saved.json()['version'],
                       answers=[dict(approved['answers'][0], text='About six years')])

        original_profile = self.store.profile
        stale_snapshot_read, continue_stale_save = Event(), Event()

        def pause_after_stale_snapshot(profile_id, version=None, connection=None):
            result = original_profile(profile_id, version, connection)
            if profile_id == 'fixture' and not stale_snapshot_read.is_set():
                stale_snapshot_read.set()
                if not continue_stale_save.wait(10):
                    raise TimeoutError('Test did not release paused stale profile save')
            return result

        self.store.profile = pause_after_stale_snapshot
        stale_client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root))
        fresh_client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root))
        results = {}
        stale_executor = ThreadPoolExecutor(max_workers=1)
        try:
            stale = stale_executor.submit(lambda: stale_client.put('/profiles', json=stale_payload))
            self.assertTrue(stale_snapshot_read.wait(5), 'Stale save did not read its original approved snapshot')
            fresh = fresh_client.put('/profiles', json=changed)
            self.assertEqual(fresh.status_code, 200, fresh.text)
            continue_stale_save.set()
            results['stale'] = stale.result(timeout=10)
        finally:
            continue_stale_save.set()
            stale_executor.shutdown(wait=True)
            stale_client.close()
            fresh_client.close()
            self.store.profile = original_profile

        self.assertEqual(results['stale'].status_code, 409, results['stale'].text)
        current = self.store.profile('fixture')
        self.assertEqual(current['answers'][0]['text'], 'About six years')
        self.assertFalse(current['answers'][0]['verified'])
        self.assertFalse(current['answers'][0]['user_approved'])

    def test_api_rejects_profile_save_with_stale_expected_version(self):
        expected = self.store.profile('fixture')['version']
        newer = dict(PROFILE, name='Freshly edited fixture', expected_version=expected)
        self.assertEqual(self.put_profile(newer).status_code, 200)
        stale = dict(PROFILE, name='Old editor copy', expected_version=expected)
        response = self.client.put('/profiles', json=stale)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.client.get('/profiles/fixture').json()['name'], 'Freshly edited fixture')

    def test_existing_profile_update_requires_a_version_to_preserve_revoked_approval(self):
        approved = dict(PROFILE, expected_version=self.store.profile('fixture')['version'], answers=[{
            'id': 'years-experience', 'question': 'How many years of experience?',
            'text': 'Five years', 'source': 'Synthetic test',
            'verified': True, 'user_approved': True, 'confidence': 95,
        }])
        self.assertEqual(self.put_profile(approved).status_code, 200)
        revoked = dict(approved, expected_version=self.store.profile('fixture')['version'], answers=[
            dict(approved['answers'][0], verified=False, user_approved=False),
        ])
        self.assertEqual(self.put_profile(revoked).status_code, 200)

        stale_without_version = dict(approved)
        stale_without_version.pop('expected_version')
        response = self.client.put('/profiles', json=stale_without_version)
        self.assertEqual(response.status_code, 409, response.text)
        current = self.client.get('/profiles/fixture').json()['answers'][0]
        self.assertFalse(current['verified'])
        self.assertFalse(current['user_approved'])

    def test_concurrent_answer_exports_receive_distinct_immutable_versions(self):
        count = 4
        ready = Barrier(count)
        payload = {'profile_id': 'fixture', 'items': [{
            'question': 'What would you like us to know?',
            'text': 'I would like to discuss my systems experience.',
            'reviewed': True,
        }]}

        def export_once():
            client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root))
            try:
                ready.wait(timeout=10)
                return client.post(self.export_url, json=payload)
            finally:
                client.close()

        with ThreadPoolExecutor(max_workers=count) as pool:
            responses = list(pool.map(lambda _: export_once(), range(count)))

        self.assertTrue(all(response.status_code == 201 for response in responses),
                        [response.text for response in responses])
        self.assertEqual(len({response.json()['document_id'] for response in responses}), count)
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == 'application-answer-export').order_by(m.documents.c.version)).mappings().all()
        self.assertEqual([row['version'] for row in rows], list(range(1, count + 1)))

    def test_manual_answer_export_is_versioned_and_restart_readable(self):
        payload = {'items': [{'question': 'What would you like us to know?',
                              'text': 'I would like to discuss my systems experience.',
                              'reviewed': True}]}
        payload['profile_id'] = 'fixture'
        first = self.client.post(self.export_url, json=payload)
        second = self.client.post(self.export_url, json=payload)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(second.status_code, 201, second.text)
        self.assertNotEqual(first.json()['document_id'], second.json()['document_id'])
        restarted = Store(self.store.url)
        try:
            with restarted.engine.connect() as connection:
                rows = connection.execute(select(m.documents).where(
                    m.documents.c.application_id == self.application_id,
                    m.documents.c.kind == 'application-answer-export').order_by(m.documents.c.version)).mappings().all()
            self.assertEqual([row['version'] for row in rows], [1, 2])
            self.assertNotEqual(rows[0]['sha256'], {})
        finally:
            restarted.engine.dispose()

    def test_interrupted_export_file_does_not_block_a_safe_retry(self):
        question = 'What would you like us to know?'
        answer = 'I would like to discuss my systems experience.'
        content = f'Question: {question}\nAnswer: {answer}\n'.encode('utf-8')
        document_id = identity(self.application_id, 'application-answer-export', 1)
        stale_path = self.root / self.application_id / 'answers' / '1' / f'{document_id}.txt'
        digest = hashlib.sha256(content).hexdigest()
        interrupted_after_promote = self.root / self.application_id / 'answers' / '1' / f'{document_id}-{digest}.txt'
        stale_path.parent.mkdir(parents=True, exist_ok=True)
        stale_path.write_bytes(b'partial file left by an interrupted uncommitted export')
        # Simulate a process exit after atomic promotion but before the DB commit.
        interrupted_after_promote.write_bytes(content)

        response = self.client.post(self.export_url, json={
            'profile_id': 'fixture', 'items': [{
                'question': question, 'text': answer, 'reviewed': True,
            }],
        })
        self.assertEqual(response.status_code, 201, response.text)
        document = next(row for row in self.client.get(
            f'/profiles/fixture/applications/{self.application_id}/documents').json()['documents']
            if row['id'] == document_id)
        exported = self.client.get(f'/profiles/fixture/documents/{document_id}/txt')
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.content, content)
        self.assertEqual(document['sha256']['txt'], hashlib.sha256(content).hexdigest())
        self.assertEqual(Path(self.root / self.application_id / document['files']['txt']), interrupted_after_promote)
        self.assertEqual(stale_path.read_bytes(), b'partial file left by an interrupted uncommitted export')
