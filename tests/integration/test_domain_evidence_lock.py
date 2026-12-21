"""Domain evidence writes and locked reads share a normalized host boundary."""
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery import domains
from services.company_discovery.domains import record_company_domain


class DomainEvidenceLockTests(unittest.TestCase):
    def test_reobservations_preserve_strongest_method_after_reopen(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as engines:
            url = f"sqlite:///{(Path(directory) / 'precedence.db').as_posix()}"
            store = Store(url)
            engines.callback(store.engine.dispose)
            store.migrate()
            with store.engine.begin() as connection:
                upsert(connection, m.companies, dict(id='a', name='Synthetic Employer', domain=''))
            methods = domains.DOCUMENTED_EVIDENCE_METHODS
            for first in methods:
                for second in methods:
                    host = f'{methods.index(first)}-{methods.index(second)}.example'
                    with self.subTest(first=first, second=second):
                        original = record_company_domain(store, 'a', host, first, ['first'])
                        result = record_company_domain(store, 'a', host, second, ['second'])
                        strongest = min((first, second), key=domains.METHOD_PRIORITY.__getitem__)
                        self.assertEqual(result['verification_method'], strongest)
                        self.assertEqual(result['confidence'], domains.METHOD_CONFIDENCE[strongest])
                        self.assertEqual(result['first_seen_at'], original['first_seen_at'])
                        self.assertEqual(result['verified'], strongest in domains.VERIFIED_METHODS)
                        expected_evidence = (['first'] if first in domains.VERIFIED_METHODS
                                             and second not in domains.VERIFIED_METHODS
                                             else ['first', 'second'])
                        self.assertEqual(result['evidence'], expected_evidence)
            store.engine.dispose()
            reopened = Store(url)
            engines.callback(reopened.engine.dispose)
            with reopened.engine.connect() as connection:
                rows = connection.execute(m.company_domains.select()).mappings().all()
            self.assertEqual(len(rows), len(methods) ** 2)
            for row in rows:
                first, second = (methods[int(i)] for i in row['domain'].split('.')[0].split('-'))
                self.assertEqual(row['verification_method'], min((first, second), key=domains.METHOD_PRIORITY.__getitem__))

    def test_locked_domain_read_includes_all_owners_and_unverified_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(f"sqlite:///{(Path(directory) / 'domains.db').as_posix()}")
            try:
                store.migrate()
                with store.engine.begin() as connection:
                    for company_id in ('a', 'b'):
                        upsert(connection, m.companies, dict(id=company_id, name=company_id, domain=''))
                record_company_domain(store, 'b', 'employer.example', 'PUBLIC_METADATA', ['observed'])
                record_company_domain(store, 'a', 'employer.example', 'VERIFIED_EXISTING_DOMAIN', ['independent'])
                with store.engine.begin() as connection:
                    connection.exec_driver_sql('BEGIN IMMEDIATE')
                    self.assertTrue(hasattr(domains, 'lock_domain_evidence'))
                    rows = domains.lock_domain_evidence(connection, 'https://www.employer.example/')
                self.assertEqual([row['id'] for row in rows], sorted(row['id'] for row in rows))
                self.assertEqual({row['company_id']: row['verified'] for row in rows},
                                 {'a': True, 'b': False})
            finally:
                store.engine.dispose()


if __name__ == '__main__':
    unittest.main()
