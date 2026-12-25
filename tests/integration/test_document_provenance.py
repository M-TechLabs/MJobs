"""Generated artifacts retain factual inputs, timestamps and identical outputs."""
from datetime import datetime
import hashlib
import unittest
import tempfile
from pathlib import Path
from io import BytesIO
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfReader

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration import test_user_read_models as read_models
from tests.integration.test_spine import PROFILE
from packages.persistence.store import Store
from tests.integration.verified_company_fixture import verify_discovered_jobs


class DocumentProvenanceTests(unittest.TestCase):
    def setUp(self):
        from alembic import command
        from alembic.config import Config
        import os
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        url = f"sqlite:///{(self.root/'test.db').as_posix()}"
        config = Config('alembic.ini')
        config.set_main_option('sqlalchemy.url', url.replace('%','%%'))
        with patch.dict(os.environ, {'MJOBS_DATABASE_URL':url}):
            command.upgrade(config, 'head')
        self.store = Store(url)
        self.store.bind_workspace_mode('FIXTURE')
        self.store.save_profile(PROFILE)

    tearDown = read_models.UserReadModelTests.tearDown

    def test_three_formats_and_historical_provenance_survive_profile_changes(self):
        profile = dict(PROFILE, facts=[PROFILE['facts'][0], dict(PROFILE['facts'][1], user_approved=False)])
        version = self.store.save_profile(profile)
        with fixture_server() as origin, TestClient(create_app(self.store, origin, self.root, operation_mode='FIXTURE')) as client:
            discover(self.store, origin, 'fixture')
            verify_discovered_jobs(self.store)
            job = self.store.jobs()[0]
            with patch('services.documents.generate.now', return_value='2026-10-04T12:00:00+00:00'):
                app_id = prepare(self.store, job['id'], 'fixture', self.root)
            first = client.get(f'/profiles/fixture/applications/{app_id}/documents').json()['documents']
            before = {}
            for row in first:
                self.assertEqual(row['generation_model'], 'deterministic-fact-copy-v2' if row['kind']=='resume' else 'deterministic-job-evidence-v1')
                self.assertEqual(row['created_at'], '2026-10-04T12:00:00+00:00')
                datetime.fromisoformat(row['created_at'])
                self.assertEqual(row['job_id'], job['id'])
                self.assertEqual(row['profile_version'], version)
                self.assertEqual(row['fact_ids'], ['python'])
                self.assertEqual([f['text'] for f in row['facts_used']], ['Python'])
                self.assertEqual(row['facts_used'][0]['source'], 'fictional-test-profile')
                self.assertEqual(row['missing_fact_ids'], [])
                self.assertEqual(set(row['files']), {'pdf','docx','txt'})
                outputs = {}
                for fmt in row['files']:
                    response = client.get(f"/profiles/fixture/documents/{row['id']}/{fmt}")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(hashlib.sha256(response.content).hexdigest(), row['sha256'][fmt])
                    outputs[fmt] = response.content
                    before[(row['id'],fmt)] = response.content
                txt = outputs['txt'].decode('utf-8').strip()
                docx = '\n'.join(p.text for p in Document(BytesIO(outputs['docx'])).paragraphs)
                pdf = '\n'.join(p.extract_text() for p in PdfReader(BytesIO(outputs['pdf'])).pages).strip()
                self.assertEqual(txt, docx)
                self.assertEqual(txt.split(), pdf.split())
                if row['kind'] == 'resume':
                    self.assertNotIn('SQL', txt)
                else:
                    self.assertIn('The posting explicitly requires: Python; SQL.', txt)
                    self.assertIn('Approved career facts relevant to these details: Python.', txt)
                    self.assertNotIn('Approved career facts relevant to these details: Python; SQL.', txt)
            changed = dict(PROFILE, facts=[dict(PROFILE['facts'][0], text='Python systems'), PROFILE['facts'][1]])
            self.store.save_profile(changed)
            with patch('services.documents.generate.now', return_value='2026-10-04T13:00:00+00:00'):
                prepare(self.store, job['id'], 'fixture', self.root)
            rows = client.get(f'/profiles/fixture/applications/{app_id}/documents').json()['documents']
            self.assertEqual(len(rows), 4)
            self.assertEqual([r for r in rows if r['version']==1], first)
            self.assertEqual({r['created_at'] for r in rows}, {'2026-10-04T12:00:00+00:00','2026-10-04T13:00:00+00:00'})
            for (identifier,fmt), data in before.items():
                self.assertEqual(client.get(f'/profiles/fixture/documents/{identifier}/{fmt}').content, data)
            for row in rows:
                if row['version']==2:
                    self.assertEqual([f['text'] for f in row['facts_used']], ['Python systems','SQL'])

    def test_non_english_source_text_and_language_metadata_survive_generation(self):
        from services.documents.history import application_documents
        spanish_fact = dict(PROFILE['facts'][0], text='Python; administración de sistemas Linux')
        self.store.save_profile(dict(PROFILE, facts=[spanish_fact]))
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            verify_discovered_jobs(self.store)
            job = self.store.jobs()[0]
            app_id = prepare(self.store, job['id'], 'fixture', self.root,
                             source_language='es-MX')
        rows = application_documents(self.store, app_id, self.root)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row['generation_context']['source_language'], 'es-mx')
            self.assertEqual(row['generation_context']['document_language'], 'es-mx')
            text_path = self.root / app_id / row['files']['txt']
            self.assertIn('administración de sistemas Linux', text_path.read_text(encoding='utf-8'))
            docx = Document(BytesIO((self.root / app_id / row['files']['docx']).read_bytes()))
            self.assertTrue(docx.paragraphs)
            self.assertEqual(
                docx.paragraphs[0].runs[0]._element.rPr.find('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}lang').get(
                    '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val'),
                'es-mx',
            )
            pdf = PdfReader(self.root / app_id / row['files']['pdf'])
            self.assertEqual(pdf.trailer['/Root']['/Lang'], 'es-mx')

    def test_migration_preserves_legacy_bytes_and_refuses_new_provenance_loss(self):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import text, inspect
        import os
        with fixture_server() as origin:
            discover(self.store, origin, 'fixture')
            verify_discovered_jobs(self.store)
            app_id = prepare(self.store, self.store.jobs()[0]['id'], 'fixture', self.root)
        files = {str(p):p.read_bytes() for p in (self.root/app_id).rglob('*') if p.is_file()}
        config = Config('alembic.ini')
        config.set_main_option('sqlalchemy.url', str(self.store.engine.url).replace('%','%%'))
        # Newer company confirmations refuse their own lossy downgrade first.
        with self.store.engine.begin() as c:
            c.execute(text('DELETE FROM company_name_confirmations'))
        with patch.dict(os.environ, {'MJOBS_DATABASE_URL':str(self.store.engine.url)}):
            with self.assertRaisesRegex(RuntimeError, 'Refusing to discard document generation provenance'):
                command.downgrade(config, 'e9024a1b7c30')
            # Simulate genuine pre-feature rows by removing only this fixture's
            # new metadata, then downgrade to the actual predecessor schema.
            with self.store.engine.begin() as c:
                c.execute(text('UPDATE documents SET created_at=NULL, generation_model=NULL, generation_context=NULL'))
            command.downgrade(config, 'e9024a1b7c30')
            self.assertNotIn('created_at', {c['name'] for c in inspect(self.store.engine).get_columns('documents')})
            command.upgrade(config, 'head')
            with self.store.engine.connect() as c:
                rows = c.execute(text('SELECT created_at,generation_model FROM documents')).all()
            self.assertEqual(rows, [(None,None),(None,None)])
            self.assertEqual(files, {str(p):p.read_bytes() for p in (self.root/app_id).rglob('*') if p.is_file()})
            command.downgrade(config, 'e9024a1b7c30')
            command.upgrade(config, 'head')
