"""Resume-led profiles retain review boundaries and immutable source versions."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.documents.generate import prepare, PreparationError
from services.documents.uploads import save_resume
from fixtures.mock_server import fixture_server
from services.discovery.pipeline import discover
from tests.integration.test_spine import PROFILE


class ProfileImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode('PERSONAL')
        self.client = TestClient(create_app(self.store, 'http://127.0.0.1:1', self.root))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def upload(self, profile='fixture', content=b'Example Applicant\nSkills\nPython, SQL', **headers):
        return self.client.post(f'/profiles/{profile}/resumes', content=content,
                                headers={'X-Filename': 'base.txt', 'Content-Type': 'text/plain', **headers})

    def extract(self, endpoint):
        from workers.tasks import execute_operation
        admitted = self.client.post(endpoint)
        self.assertEqual(admitted.status_code, 202, admitted.text)
        with patch.dict('os.environ', MJOBS_DATABASE_URL=self.store.url,
                        MJOBS_OUTPUT_DIR=str(self.root), MJOBS_OPERATION_MODE='PERSONAL'):
            self.assertEqual(execute_operation(admitted.json()['operation_id'])['status'], 'COMPLETED')
        readback = self.client.get(endpoint + '/queued/' + admitted.json()['operation_id'])
        self.assertEqual(readback.json()['state'], 'COMPLETED')
        return readback.json()['result']

    def put_profile(self, profile):
        payload = dict(profile)
        current = next((row for row in self.store.profiles() if row['id'] == payload['id']), None)
        if current and 'expected_version' not in payload:
            payload['expected_version'] = current['version']
        return self.client.put('/profiles', json=payload)

    def test_initial_profile_can_be_saved_without_inventing_a_fact(self):
        response = self.put_profile(dict(PROFILE, facts=[]))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.store.profile('fixture')['facts'], [])
        self.assertEqual(self.upload().status_code, 201)

    def test_contact_and_preferences_survive_updates_in_immutable_snapshots(self):
        profile = dict(PROFILE, contact={'phones':['+1 202 555 0142'], 'address_line1':'10 Example Lane',
                                        'linkedin':'https://www.linkedin.com/in/example'},
                       preferences={'employment_types':['PART_TIME','PER_DIEM'], 'work_arrangements':['HYBRID'],
                                    'max_commute_miles':25, 'max_commute_minutes':40, 'shifts':['DAY']})
        first = self.put_profile(profile)
        self.assertEqual(first.status_code, 200, first.text)
        previous = first.json()['version']
        profile['contact']['phones'] = ['+1 202 555 0199']
        self.assertEqual(self.put_profile(profile).status_code, 200)
        old = self.store.profile('fixture', previous)
        self.assertEqual(old['contact']['phones'], ['+1 202 555 0142'])
        self.assertEqual(old['preferences']['max_commute_miles'], 25)
        self.assertEqual(self.store.profile('fixture')['contact']['phones'], ['+1 202 555 0199'])

    def test_invalid_preferences_and_unsafe_links_are_rejected(self):
        for change in ({'contact':{'linkedin':'javascript:alert(1)'}},
                       {'preferences':{'max_commute_miles':-1}},
                       {'preferences':{'work_arrangements':['UNKNOWN']}}):
            self.assertEqual(self.put_profile(dict(PROFILE, **change)).status_code, 422)

    def test_rejected_profile_validation_redacts_contact_and_fact_text_without_writing(self):
        contact_marker = 'SYN_CONTACT_7Q4'
        contact_tail = 'CONTACT_TAIL_8P2'
        fact_marker = 'SYN_FACT_4R9'
        fact_tail = 'FACT_TAIL_2K6'
        invalid_cases = (
            (dict(contact={'first_name': contact_marker + ('c' * 301) + contact_tail},
                  facts=[]), contact_marker, contact_tail, ['body', '[field]', '[field]']),
            (dict(contact={}, facts=[dict(id='synthetic', kind='skill',
                  text=fact_marker + ('f' * 10001) + fact_tail, source='Manual entry',
                  confidence=100, verified=False, user_approved=False)]),
             fact_marker, fact_tail, ['body', '[field]', 0, '[field]']),
        )
        for change, marker, tail, expected_location in invalid_cases:
            response = self.put_profile(dict(PROFILE, **change))
            self.assertEqual(response.status_code, 422)
            errors = response.json()['detail']
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0]['type'], 'string_too_long')
            self.assertEqual(errors[0]['loc'], expected_location)
            response_body = response.text
            self.assertFalse(marker in response_body)
            self.assertFalse(tail in response_body)
            self.assertEqual(self.store.profiles(), [])
            with self.store.engine.connect() as connection:
                self.assertEqual(connection.execute(select(m.profile_versions)).all(), [])

        valid = dict(PROFILE,
                     contact={'first_name': 'Synthetic Example'},
                     facts=[dict(id='synthetic', kind='skill', text='Synthetic skill entry',
                                 source='Manual entry', confidence=100,
                                 verified=False, user_approved=False)])
        accepted = self.put_profile(valid)
        self.assertEqual(accepted.status_code, 200)
        saved = self.client.get('/profiles/fixture').json()
        self.assertEqual(saved['contact']['first_name'], 'Synthetic Example')
        self.assertEqual(saved['facts'][0]['text'], 'Synthetic skill entry')

    def test_complete_career_profile_survives_restart_without_approving_answers(self):
        contact = dict(first_name='Alex', middle_name='Q', last_name='Example', preferred_name='Al',
                       phones=['+1 202 555 0142'], city='Tulsa', state='OK', postal_code='74101',
                       country='US', linkedin='https://linkedin.com/in/example',
                       github='https://github.com/example', portfolio='https://example.invalid')
        preferences = dict(desired_roles=['Systems Administrator'], work_arrangements=['REMOTE'],
                           employment_types=['FULL_TIME'], salary_expectations='USD 65000 annually',
                           work_authorization='Authorized to work in the United States',
                           sponsorship_needs='NOT_REQUIRED', travel_preference='Up to 10%',
                           career_goals='Develop senior administration skills')
        kinds = ['experience', 'responsibility', 'education', 'certification', 'skill', 'project',
                 'accomplishment', 'technology_experience']
        facts = [dict(id=kind, kind=kind, text='User supplied ' + kind, source='Manual entry',
                      confidence=100, verified=False, user_approved=False) for kind in kinds]
        response = self.put_profile(dict(PROFILE, contact=contact,
                                  preferences=preferences, facts=facts, answers=[]))
        self.assertEqual(response.status_code, 200, response.text)
        version = response.json()['version']
        # A changed preference must not rewrite the immutable earlier profile.
        preferences['sponsorship_needs'] = 'REQUIRED'
        self.assertEqual(self.put_profile(dict(PROFILE, contact=contact,
                         preferences=preferences, facts=facts, answers=[])).status_code, 200)
        restarted = Store(self.store.url)
        try:
            saved = restarted.profile('fixture')
            self.assertEqual({k:saved['contact'][k] for k in contact}, contact)
            self.assertEqual({k:saved['preferences'][k] for k in preferences}, preferences)
            self.assertEqual(saved['answers'], [])
            self.assertEqual({f['kind'] for f in saved['facts']}, set(kinds))
            self.assertTrue(all(not f['verified'] and not f['user_approved'] for f in saved['facts']))
            self.assertEqual(restarted.profile('fixture', version)['preferences']['sponsorship_needs'], 'NOT_REQUIRED')
        finally:
            restarted.engine.dispose()

    def test_authorization_is_optional_and_rejects_invented_sponsorship_states(self):
        self.assertEqual(self.put_profile(dict(PROFILE, facts=[])).status_code, 200)
        preferences = self.client.get('/profiles/fixture').json()['preferences']
        self.assertEqual(preferences['work_authorization'], '')
        self.assertEqual(preferences['sponsorship_needs'], 'NOT_SPECIFIED')
        for preferences in ({'sponsorship_needs': 'probably'}, {'work_authorization': True}):
            self.assertEqual(self.put_profile(dict(PROFILE, preferences=preferences)).status_code, 422)

    def test_empty_and_imported_pending_profiles_cannot_generate_documents(self):
        self.store.save_profile(dict(PROFILE, facts=[]))
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
        job = self.store.jobs()[0]
        with self.assertRaisesRegex(PreparationError, 'Approve and verify'):
            prepare(self.store, job['id'], 'fixture', self.root)
        uploaded = self.upload().json()
        facts = self.extract(f"/profiles/fixture/resumes/{uploaded['id']}/extract")['facts']
        self.assertTrue(facts)
        self.assertEqual(self.put_profile(dict(PROFILE, facts=facts)).status_code, 200)
        with self.assertRaisesRegex(PreparationError, 'Approve and verify'):
            prepare(self.store, job['id'], 'fixture', self.root)
        facts[0].update(verified=True, user_approved=True)
        self.put_profile(dict(PROFILE, facts=facts))
        application = self.store.application(prepare(self.store, job['id'], 'fixture', self.root))
        self.assertEqual(application['fact_ids'], [facts[0]['id']])

    def test_concurrent_version_uploads_allocate_unique_versions(self):
        self.store.save_profile(PROFILE)
        first = self.upload().json()
        def upload_version(index):
            return save_resume(self.store, self.root, 'fixture', 'base.txt', 'text/plain',
                               f'Example revision {index}'.encode(), series_id=first['series_id'])
        with ThreadPoolExecutor(max_workers=3) as pool:
            revisions = list(pool.map(upload_version, range(3)))
        self.assertEqual(sorted(row['version'] for row in revisions), [2,3,4])

    def test_extract_pdf_populates_review_candidates_without_saving_or_approving(self):
        self.store.save_profile(PROFILE)
        before = self.store.profile('fixture')
        stream = BytesIO()
        pdf = canvas.Canvas(stream)
        text = pdf.beginText(40, 780)
        for line in ['Example Applicant', 'example@example.invalid', '+1 202 555 0142',
                     'Skills', 'Python, SQL', 'Experience', 'Example Co | Engineer | 2020-2024']:
            text.textLine(line)
        pdf.drawText(text)
        pdf.save()
        uploaded = self.client.post('/profiles/fixture/resumes', content=stream.getvalue(),
                                    headers={'X-Filename':'base.pdf','Content-Type':'application/pdf'}).json()
        endpoint = f"/profiles/fixture/resumes/{uploaded['id']}/extract"
        extracted = self.extract(endpoint)
        self.assertEqual(extracted['status'], 'READY_FOR_REVIEW')
        self.assertEqual(extracted['contact']['email'], 'example@example.invalid')
        self.assertIn('Python', [fact['text'] for fact in extracted['facts']])
        dated = next(fact for fact in extracted['facts'] if '2020-2024' in fact['text'])
        self.assertEqual(extracted['date_ranges'], [{'fact_id': dated['id'], 'raw': '2020-2024',
                                                    'start': '2020', 'end': '2024'}])
        self.assertTrue(all(not f['verified'] and not f['user_approved'] for f in extracted['facts']))
        self.assertTrue(all(uploaded['id'] in f['source'] for f in extracted['facts']))
        self.assertEqual(self.store.profile('fixture'), before)
        self.assertEqual(self.extract(endpoint), extracted)
        self.store.save_profile(dict(PROFILE, id='other'))
        self.assertEqual(self.client.post(endpoint.replace('/fixture/', '/other/')).status_code, 404)
        path = self.root / 'uploads' / (uploaded['id'] + '.pdf')
        path.write_bytes(b'corrupt')
        self.assertEqual(self.client.post(endpoint).status_code, 409)

    def test_explicit_extract_cancel_is_profile_scoped_and_persistent(self):
        self.store.save_profile(PROFILE)
        uploaded = self.upload().json()
        endpoint = f"/profiles/fixture/resumes/{uploaded['id']}/extract"
        admitted = self.client.post(endpoint)
        self.assertEqual(admitted.status_code, 202, admitted.text)
        denied = self.client.post(endpoint.replace('/fixture/', '/another/') + '/cancel')
        self.assertEqual(denied.status_code, 404)
        response = self.client.post(endpoint + '/cancel')
        self.assertTrue(response.json()['cancelled'])
        readback = self.client.get(endpoint + '/queued/' + admitted.json()['operation_id'])
        self.assertEqual(readback.json()['state'], 'CANCELLED')
        self.assertNotIn('result', readback.json())

    def test_named_resume_versions_are_idempotent_scoped_and_downloadable(self):
        self.store.save_profile(PROFILE)
        first = self.upload(**{'X-Resume-Label':'Engineering'}).json()
        self.assertEqual(first.get('version'), 1)
        second = self.upload(content=b'Example Applicant\nSkills\nPython, SQL, Linux',
                             **{'X-Resume-Series':first['series_id']}).json()
        retry = self.upload(content=b'Example Applicant\nSkills\nPython, SQL, Linux',
                            **{'X-Resume-Series':first['series_id']}).json()
        self.assertEqual(second['version'], 2)
        self.assertEqual(retry, second)
        self.assertEqual(second['label'], 'Engineering')
        independent = self.upload(content=b'Example Applicant\nSkills\nWriting',
                                  **{'X-Resume-Label':'Writing'}).json()
        self.assertNotEqual(independent['series_id'], first['series_id'])
        rows = self.client.get('/profiles/fixture/resumes').json()['resumes']
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(self.client.get(f"/profiles/fixture/resumes/{row['id']}").status_code, 200)
        self.store.save_profile(dict(PROFILE, id='other'))
        self.assertEqual(self.upload(profile='other', **{'X-Resume-Series':first['series_id']}).status_code, 404)
        self.assertEqual(self.upload(**{'X-Resume-Series':'missing'}).status_code, 404)


if __name__ == '__main__':
    unittest.main()
