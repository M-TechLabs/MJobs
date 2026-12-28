"""Guarded migration policy: no Docker/credentials/services in these tests."""
import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch, MagicMock
from contextlib import ExitStack
from cli import migration_precondition as guard


def _protected_runtime_patches(bad_consumed_uid=None, bad_consumed_perm=None,
                               on_consumed_lstat=None):
    real_lstat=Path.lstat
    consumed_reads=[0]
    def owned_lstat(path):
        info=real_lstat(path)
        if path.name=='receipt.consumed' and on_consumed_lstat is not None:
            consumed_reads[0]+=1
            on_consumed_lstat(consumed_reads[0])
        if stat.S_ISLNK(info.st_mode):
            return info
        if stat.S_ISDIR(info.st_mode):
            mode=stat.S_IFDIR | 0o700
        else:
            mode=stat.S_IFREG | 0o600
        uid=10001
        if path.name=='receipt.consumed':
            if bad_consumed_uid is not None:
                uid=bad_consumed_uid
            if bad_consumed_perm is not None:
                mode=stat.S_IFREG | bad_consumed_perm
        return os.stat_result((mode, info.st_ino, info.st_dev, info.st_nlink, uid, 10001,
                               info.st_size, info.st_atime, info.st_mtime, info.st_ctime))
    stack=ExitStack()
    stack.enter_context(patch.object(guard.os,'name','posix'))
    stack.enter_context(patch.object(guard.os,'geteuid',lambda: 10001, create=True))
    stack.enter_context(patch.object(Path,'lstat',owned_lstat))
    return stack


class MigrationPolicyTests(unittest.TestCase):
    def test_pg17_builtin_language_catalog_passes_actual_predicate_but_unknown_language_fails(self):
        # REL_17_STABLE/src/include/catalog/pg_language.dat: internal/c/sql;
        # the default plpgsql extension adds the fourth language. This tests
        # only the actual portable language predicate, NOT the full PG bootstrap.
        predicate=re.search(r'NOT EXISTS \(SELECT 1 FROM pg_language WHERE lanname NOT IN \([^)]*\)\)',
                            guard.EMPTY_SQL).group(0)
        connection=sqlite3.connect(':memory:')
        try:
            connection.execute('CREATE TABLE pg_language(lanname TEXT)')
            connection.executemany('INSERT INTO pg_language VALUES (?)',
                                   [(name,) for name in ('internal','c','sql','plpgsql')])
            self.assertEqual(connection.execute('SELECT '+predicate).fetchone(),(1,))
            connection.execute("INSERT INTO pg_language VALUES ('plpythonu')")
            self.assertEqual(connection.execute('SELECT '+predicate).fetchone(),(0,))
        finally: connection.close()

    def test_populated_pending_without_receipt_never_enters_upgrade(self):
        config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
        script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
        engine=MagicMock()
        with patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                patch.object(guard,'create_engine',return_value=engine), \
                patch.object(guard,'current_heads',return_value=['old']), \
                patch.object(guard,'workspace_anchor',return_value=None), \
                patch.object(guard.command,'upgrade') as upgrade:
            with self.assertRaises(guard.MigrationRefused):
                guard.migrate_guarded('synthetic-never-connected',config)
            upgrade.assert_not_called()

    def test_already_head_and_empty_bootstrap_validate_before_success(self):
        for source in ([],['new']):
            engine=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
            script.walk_revisions.return_value=[type('Revision',(),{'revision':'new'})()]
            with patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard,'current_heads',return_value=source), \
                    patch.object(guard,'workspace_anchor',return_value=None), \
                    patch.object(guard,'database_identity',return_value={
                        'system_identifier':'123','database':'mjobs_test','database_oid':42}), \
                    patch.object(guard,'fresh_empty',return_value=True), \
                    patch.object(guard,'validate_database') as validate, \
                    patch.object(guard.command,'upgrade') as upgrade:
                guard.migrate_guarded('synthetic-never-connected',MagicMock())
                self.assertEqual(upgrade.call_count,0 if source else 1)
                validate.assert_called_once()

    def test_schema_extras_allowed_but_required_string_cannot_narrow(self):
        required={'policy_version':1,'tables':{'sample':{'columns':{'id':{'family':'string','length':128,'nullable':False}},
                  'pk':['id'],'pk_validated':True,'fks':[]}}}
        actual=copy.deepcopy(required)
        actual['tables']['obsolete']={'columns':{},'pk':[],'fks':[]}
        actual['tables']['sample']['columns']['extra']={'family':'string','length':None,'nullable':True}
        actual['tables']['sample']['columns']['id']['length']=None
        guard.validate_signature(required,actual)
        actual['tables']['sample']['columns']['id']['length']=127
        with self.assertRaises(guard.MigrationRefused): guard.validate_signature(required,actual)

    def test_wrong_workspace_blocks_postvalidation(self):
        connection=MagicMock(); expected=guard.required_signature()
        with patch.object(guard,'current_heads',return_value=['target']), \
                patch.object(guard,'observed_signature',return_value=expected), \
                patch.object(guard,'workspace_anchor',return_value={'id':'workspace','operation_mode':'FIXTURE','bound_at':'changed'}):
            with self.assertRaisesRegex(guard.MigrationRefused,'Workspace'):
                guard.validate_database(connection,'target',None)

    def test_required_signature_registers_resume_workspace_and_is_deterministic(self):
        first = guard.required_signature()
        self.assertIn('resume_workspace_revisions', first['tables'])
        self.assertEqual(first, guard.required_signature())
        self.assertEqual(first['policy_version'], 1)

    def test_metadata_type_normalization_is_explicit(self):
        from sqlalchemy import String, Text, Integer, Float, Boolean, JSON, LargeBinary, DateTime, Numeric
        for value, family in ((String(128),'string'),(Text(),'string'),(Integer(),'integer'),
                              (Float(),'float'),(Boolean(),'boolean'),(JSON(),'json'),
                              (LargeBinary(),'binary'),(DateTime(timezone=True),'timestamp_tz')):
            with self.subTest(family=family):
                self.assertEqual(guard.type_signature(value)['family'], family)
        with self.assertRaises(guard.MigrationRefused):
            guard.type_signature(Numeric())

    def test_schema_rejects_changed_nullability_pk_and_unvalidated_fk(self):
        required = guard.required_signature()
        guard.validate_signature(required, copy.deepcopy(required))
        table = next(name for name, data in required['tables'].items() if data['fks'])
        for change in ('nullable','pk','fk'):
            observed = copy.deepcopy(required)
            data = observed['tables'][table]
            if change == 'nullable':
                column = next(iter(data['columns'].values()))
                column['nullable'] = not column['nullable']
            elif change == 'pk': data['pk'] = []
            else: data['fks'][0]['validated'] = False
            with self.subTest(change=change), self.assertRaises(guard.MigrationRefused):
                guard.validate_signature(required, observed)

    def test_workspace_anchor_is_only_absence_or_valid_exact_singleton(self):
        row = {'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
        self.assertIsNone(guard.normalize_anchor([]))
        self.assertEqual(guard.normalize_anchor([row]),row)
        for rows in ([row,row],[dict(row,id='other')],[dict(row,operation_mode='UNKNOWN')]):
            with self.assertRaises(guard.MigrationRefused): guard.normalize_anchor(rows)

    def test_receipt_is_target_bound_and_consumed_only_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); run_id = 'a'*32; nonce = 'b'*64
            child=root/run_id; child.mkdir(); data=b'fixed synthetic dump'
            (child/'database.dump').write_bytes(data)
            expected={'source_identity':{'system_identifier':'123','database':'mjobs_test','database_oid':42},
                      'source_heads':['old'],'target_head':'new','code_hash':'c'*64,
                      'schema_hash':'d'*64,'anchor':None}
            receipt=dict(expected,version=1,run_id=run_id,nonce_hash=hashlib.sha256(nonce.encode()).hexdigest(),
                         issued_at=1000,expires_at=1900,dump_sha256=hashlib.sha256(data).hexdigest(),
                         dump_size=len(data),archive_sha256='e'*64,project='synthetic',
                         postgres_container='f'*64,database_volume='synthetic_database')
            (child/'receipt.ready').write_text(json.dumps(receipt))
            with patch.object(guard,'require_private_run'):
                guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertTrue((child/'receipt.consumed').is_file())
                with self.assertRaises(guard.MigrationRefused):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)

    def _receipt_fixture(self, directory):
        root=Path(directory); run_id='a'*32; nonce='b'*64
        child=root/run_id; child.mkdir(); data=b'fixed synthetic dump'
        (child/'database.dump').write_bytes(data)
        expected={'source_identity':{'system_identifier':'123','database':'mjobs_test','database_oid':42},
                  'source_heads':['old'],'target_head':'new','code_hash':'c'*64,
                  'schema_hash':'d'*64,'anchor':None}
        receipt=dict(expected,version=1,run_id=run_id,nonce_hash=hashlib.sha256(nonce.encode()).hexdigest(),
                     issued_at=1000,expires_at=1900,dump_sha256=hashlib.sha256(data).hexdigest(),
                     dump_size=len(data),archive_sha256='e'*64,project='synthetic',
                     postgres_container='f'*64,database_volume='synthetic_database')
        (child/'receipt.ready').write_text(json.dumps(receipt))
        return root,run_id,nonce,expected,child

    def _protected_runtime(self, bad_consumed_uid=None, bad_consumed_perm=None):
        return _protected_runtime_patches(bad_consumed_uid,bad_consumed_perm)

    def test_protected_runtime_reports_exact_value_free_marker_state_on_retry(self):
        cases=(
            ('already_consumed','Migration authorization receipt is already consumed; operator inspection required'),
            ('consumed_with_ready','Migration authorization receipt markers are ambiguous; operator inspection required'),
            ('interrupted_without_ready','Migration authorization interrupted marker remains without ready receipt; operator inspection required'),
            ('interrupted_with_ready','Migration authorization interrupted marker remains with ready receipt preserved; operator inspection required'),
            ('pending_without_ready','Migration authorization receipt is in pending (withdrawn) state; operator inspection required'),
            ('pending_and_consumed','Migration authorization receipt markers are ambiguous; operator inspection required'),
            ('nonregular_consumed','Migration authorization consumed marker is not a regular file; operator inspection required'),
        )
        for state,message in cases:
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                root,run_id,nonce,expected,child=self._receipt_fixture(directory)
                if state=='already_consumed':
                    (child/'receipt.ready').rename(child/'receipt.consumed')
                elif state=='consumed_with_ready':
                    (child/'receipt.consumed').write_text('{"synthetic":"other-attempt"}')
                elif state=='interrupted_without_ready':
                    (child/'receipt.ready').unlink(); (child/'receipt.consumed').write_bytes(b'')
                elif state=='interrupted_with_ready':
                    (child/'receipt.consumed').write_bytes(b'')
                elif state=='pending_without_ready':
                    (child/'receipt.ready').unlink(); (child/'receipt.pending').write_text('{}')
                elif state=='pending_and_consumed':
                    (child/'receipt.pending').write_text('{}'); (child/'receipt.consumed').write_text('{}')
                elif state=='nonregular_consumed':
                    (child/'receipt.consumed').mkdir()
                before={p.name:(p.read_bytes() if p.is_file() else None) for p in child.iterdir()}
                with self._protected_runtime():
                    with self.assertRaises(guard.MigrationRefused) as caught:
                        guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertEqual(str(caught.exception),message)
                for value in (run_id,nonce,str(root),'synthetic',expected['code_hash'],expected['schema_hash']):
                    self.assertNotIn(value,str(caught.exception))
                after={p.name:(p.read_bytes() if p.is_file() else None) for p in child.iterdir()}
                self.assertEqual(after,before)

    def test_protected_runtime_refuses_changed_consumed_marker_ownership_without_values(self):
        cases=(('already_consumed',{'bad_consumed_uid':0}),
               ('already_consumed',{'bad_consumed_perm':0o666}),
               ('interrupted_with_ready',{'bad_consumed_uid':0}),
               ('interrupted_with_ready',{'bad_consumed_perm':0o666}))
        for state,kwargs in cases:
            with self.subTest(state=state,kwargs=kwargs), tempfile.TemporaryDirectory() as directory:
                root,run_id,nonce,expected,child=self._receipt_fixture(directory)
                if state=='already_consumed':
                    (child/'receipt.ready').rename(child/'receipt.consumed')
                else:
                    (child/'receipt.consumed').write_bytes(b'')
                before=(child/'receipt.consumed').read_bytes()
                with self._protected_runtime(**kwargs):
                    with self.assertRaises(guard.MigrationRefused) as caught:
                        guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertEqual(str(caught.exception),'Unsafe migration receipt ownership')
                self.assertNotIn(run_id,str(caught.exception))
                self.assertEqual((child/'receipt.consumed').read_bytes(),before)
                self.assertTrue((child/'receipt.ready').exists() if state=='interrupted_with_ready'
                                else not (child/'receipt.ready').exists())

    def test_retry_after_consumed_or_interrupted_marker_never_upgrades_or_rewrites_archive(self):
        cases=(
            ('already_consumed','Migration authorization receipt is already consumed; operator inspection required'),
            ('interrupted_without_ready','Migration authorization interrupted marker remains without ready receipt; operator inspection required'),
            ('ambiguous','Migration authorization receipt markers are ambiguous; operator inspection required'),
        )
        for state,message in cases:
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                root=Path(directory); run_id='a'*32; nonce='b'*64
                child=root/run_id; child.mkdir(); dump=b'fixed synthetic dump'
                (child/'database.dump').write_bytes(dump)
                archive=root/'prior-valid-archive'; archive.write_bytes(b'preserved prior archive bytes')
                identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
                anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
                now=int(time.time())
                receipt={'version':1,'run_id':run_id,'nonce_hash':hashlib.sha256(nonce.encode()).hexdigest(),
                         'issued_at':now,'expires_at':now+900,'source_identity':identity,'source_heads':['old'],
                         'target_head':'new','code_hash':guard.code_hash(),
                         'schema_hash':guard.digest(guard.required_signature()),
                         'anchor':anchor,'dump_sha256':hashlib.sha256(dump).hexdigest(),'dump_size':len(dump),
                         'archive_sha256':'e'*64,'project':'synthetic','postgres_container':'f'*64,
                         'database_volume':'synthetic_database'}
                (child/'receipt.ready').write_text(json.dumps(receipt))
                if state=='already_consumed':
                    (child/'receipt.ready').rename(child/'receipt.consumed')
                elif state=='interrupted_without_ready':
                    (child/'receipt.ready').unlink(); (child/'receipt.consumed').write_bytes(b'')
                else:
                    (child/'receipt.pending').write_text('{}')
                    (child/'receipt.consumed').write_text('{}')
                before={p.name:(p.read_bytes() if p.is_file() else None) for p in child.iterdir()}
                config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
                script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
                engine=MagicMock()
                from sqlalchemy.dialects.postgresql import dialect
                engine.connect.return_value.__enter__.return_value.dialect=dialect()
                with self._protected_runtime(), \
                        patch.object(guard,'RUN_ROOT',root), \
                        patch.object(guard,'create_engine',return_value=engine), \
                        patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                        patch.object(guard,'current_heads',return_value=['old']), \
                        patch.object(guard,'workspace_anchor',return_value=anchor), \
                        patch.object(guard,'database_identity',return_value=identity), \
                        patch.object(guard.command,'upgrade') as upgrade:
                    with self.assertRaises(guard.MigrationRefused) as caught:
                        guard.migrate_guarded('synthetic-never-connected',config,
                                              run_id=run_id,nonce=nonce)
                    self.assertEqual(str(caught.exception),message)
                self.assertNotIn(run_id,str(caught.exception))
                self.assertNotIn(nonce,str(caught.exception))
                self.assertEqual(upgrade.call_count,0)
                self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')
                after={p.name:(p.read_bytes() if p.is_file() else None) for p in child.iterdir()}
                self.assertEqual(after,before)

    def test_withdrawn_pending_receipt_state_blocks_consumption(self):
        with tempfile.TemporaryDirectory() as directory:
            root,run_id,nonce,expected,child=self._receipt_fixture(directory)
            (child/'receipt.pending').write_text(json.dumps({'synthetic':'withdrawn'}))
            with patch.object(guard,'require_private_run'):
                with self.assertRaises(guard.MigrationRefused):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
            self.assertTrue((child/'receipt.ready').is_file())
            self.assertTrue((child/'receipt.pending').is_file())
            self.assertFalse((child/'receipt.consumed').exists())

    def test_two_ordinary_retries_with_existing_pending_state_never_consume_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root,run_id,nonce,expected,child=self._receipt_fixture(directory)
            (child/'receipt.pending').write_text(json.dumps({'synthetic':'withdrawn'}))
            barrier=threading.Barrier(2)
            def attempt():
                barrier.wait(timeout=5)
                try:
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                    return 'consumed'
                except guard.MigrationRefused:
                    return 'refused'
            with patch.object(guard,'require_private_run'), \
                    ThreadPoolExecutor(max_workers=2) as executor:
                results=list(executor.map(lambda _: attempt(),range(2)))
            self.assertEqual(results,['refused','refused'])
            self.assertTrue((child/'receipt.ready').is_file())
            self.assertTrue((child/'receipt.pending').is_file())
            self.assertFalse((child/'receipt.consumed').exists())

    def test_two_ordinary_retries_racing_on_valid_receipt_consume_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root,run_id,nonce,expected,child=self._receipt_fixture(directory)
            barrier=threading.Barrier(2)
            def attempt():
                barrier.wait(timeout=5)
                try:
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                    return 'consumed'
                except guard.MigrationRefused:
                    return 'refused'
            with patch.object(guard,'require_private_run'), \
                    ThreadPoolExecutor(max_workers=2) as executor:
                results=list(executor.map(lambda _: attempt(),range(2)))
            self.assertEqual(sorted(results),['consumed','refused'])
            self.assertFalse((child/'receipt.ready').exists())
            self.assertTrue((child/'receipt.consumed').is_file())

    def test_interrupted_consumption_after_marker_creation_remains_retryable_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root,run_id,nonce,expected,child=self._receipt_fixture(directory)
            real_replace=os.replace
            calls=[]
            def replace(source,destination):
                calls.append((Path(source).name,Path(destination).name))
                if len(calls)==1:
                    raise OSError('synthetic replace failure after marker')
                return real_replace(source,destination)
            with patch.object(guard,'require_private_run'), \
                    patch.object(guard.os,'replace',side_effect=replace):
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'consumption interrupted before ready replacement; retry is safe'):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertTrue((child/'receipt.ready').is_file())
                self.assertFalse((child/'receipt.consumed').exists())
                self.assertFalse((child/'receipt.pending').exists())
                self.assertEqual(json.loads(
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001) and
                    (child/'receipt.consumed').read_text(encoding='utf8'))['run_id'],run_id)
                self.assertFalse((child/'receipt.ready').exists())
                self.assertTrue((child/'receipt.consumed').is_file())
                with self.assertRaises(guard.MigrationRefused):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)

    def test_interrupted_consumption_refusal_then_retry_upgrades_exactly_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); run_id='a'*32; nonce='b'*64
            child=root/run_id; child.mkdir(); dump=b'fixed synthetic dump'
            (child/'database.dump').write_bytes(dump)
            identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
            anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
            required=guard.required_signature()
            now=int(time.time())
            receipt={'version':1,'run_id':run_id,'nonce_hash':hashlib.sha256(nonce.encode()).hexdigest(),
                     'issued_at':now,'expires_at':now+900,'source_identity':identity,'source_heads':['old'],
                     'target_head':'new','code_hash':guard.code_hash(),'schema_hash':guard.digest(required),
                     'anchor':anchor,'dump_sha256':hashlib.sha256(dump).hexdigest(),'dump_size':len(dump),
                     'archive_sha256':'e'*64,'project':'synthetic','postgres_container':'f'*64,
                     'database_volume':'synthetic_database'}
            (child/'receipt.ready').write_text(json.dumps(receipt))
            real_replace=os.replace; calls=[]
            def replace(source,destination):
                calls.append(source)
                if len(calls)==1:
                    raise OSError('synthetic replace failure after marker')
                return real_replace(source,destination)
            config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
            script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
            engine=MagicMock()
            from sqlalchemy.dialects.postgresql import dialect
            engine.connect.return_value.__enter__.return_value.dialect=dialect()
            with patch.object(guard,'RUN_ROOT',root), \
                    patch.object(guard,'require_private_run'), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',side_effect=[['old'],['old'],['new']]), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard,'observed_signature',return_value=required), \
                    patch.object(guard.os,'replace',side_effect=replace), \
                    patch.object(guard.time,'time',return_value=now+1), \
                    patch.object(guard.command,'upgrade') as upgrade:
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'consumption interrupted before ready replacement; retry is safe'):
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce=nonce)
                self.assertEqual(upgrade.call_count,0)
                self.assertTrue((child/'receipt.ready').exists())
                self.assertFalse((child/'receipt.consumed').exists())
                guard.migrate_guarded('synthetic-never-connected',config,
                                      run_id=run_id,nonce=nonce)
                self.assertEqual(upgrade.call_count,1)
                self.assertTrue((child/'receipt.consumed').exists())
                self.assertFalse((child/'receipt.ready').exists())

    def test_interrupted_consumption_after_local_move_reports_consumed_state_without_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); run_id='a'*32; nonce='b'*64
            child=root/run_id; child.mkdir(); dump=b'fixed synthetic dump'
            (child/'database.dump').write_bytes(dump)
            archive=root/'prior-valid-archive'; archive.write_bytes(b'preserved prior archive bytes')
            identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
            anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
            required=guard.required_signature(); now=int(time.time())
            receipt={'version':1,'run_id':run_id,'nonce_hash':hashlib.sha256(nonce.encode()).hexdigest(),
                     'issued_at':now,'expires_at':now+900,'source_identity':identity,'source_heads':['old'],
                     'target_head':'new','code_hash':guard.code_hash(),'schema_hash':guard.digest(required),
                     'anchor':anchor,'dump_sha256':hashlib.sha256(dump).hexdigest(),'dump_size':len(dump),
                     'archive_sha256':'e'*64,'project':'synthetic','postgres_container':'f'*64,
                     'database_volume':'synthetic_database'}
            (child/'receipt.ready').write_text(json.dumps(receipt))
            real_replace=os.replace
            def replace(source,destination):
                real_replace(source,destination)
                raise KeyboardInterrupt('synthetic interruption after local move before acknowledgement')
            from sqlalchemy.dialects.postgresql import dialect
            def engine_and_script():
                config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
                script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
                engine=MagicMock()
                engine.connect.return_value.__enter__.return_value.dialect=dialect()
                return config,script,engine
            config,script,engine=engine_and_script()
            with patch.object(guard,'RUN_ROOT',root), \
                    patch.object(guard,'require_private_run'), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',return_value=['old']), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard.os,'replace',side_effect=replace), \
                    patch.object(guard.time,'time',return_value=now+1), \
                    patch.object(guard.command,'upgrade') as upgrade:
                with self.assertRaises(guard.MigrationRefused) as caught:
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce=nonce)
                self.assertEqual(str(caught.exception),
                    'Migration authorization receipt is already consumed; operator inspection required')
            self.assertEqual(upgrade.call_count,0)
            self.assertTrue((child/'receipt.consumed').is_file())
            self.assertFalse((child/'receipt.ready').exists())
            consumed_bytes=(child/'receipt.consumed').read_bytes()
            self.assertEqual(json.loads(consumed_bytes)['run_id'],run_id)
            self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')
            config,script,engine=engine_and_script()
            with patch.object(guard,'RUN_ROOT',root), \
                    patch.object(guard,'require_private_run'), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',return_value=['old']), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard.command,'upgrade') as retry_upgrade:
                with self.assertRaisesRegex(guard.MigrationRefused,'receipt is already consumed'):
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce=nonce)
                self.assertEqual(retry_upgrade.call_count,0)
            self.assertEqual((child/'receipt.consumed').read_bytes(),consumed_bytes)
            self.assertFalse((child/'receipt.ready').exists())
            self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')

    def test_interrupted_consumption_before_local_move_reports_preserved_marker_without_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); run_id='a'*32; nonce='b'*64
            child=root/run_id; child.mkdir(); dump=b'fixed synthetic dump'
            (child/'database.dump').write_bytes(dump)
            archive=root/'prior-valid-archive'; archive.write_bytes(b'preserved prior archive bytes')
            identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
            anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
            required=guard.required_signature(); now=int(time.time())
            receipt={'version':1,'run_id':run_id,'nonce_hash':hashlib.sha256(nonce.encode()).hexdigest(),
                     'issued_at':now,'expires_at':now+900,'source_identity':identity,'source_heads':['old'],
                     'target_head':'new','code_hash':guard.code_hash(),'schema_hash':guard.digest(required),
                     'anchor':anchor,'dump_sha256':hashlib.sha256(dump).hexdigest(),'dump_size':len(dump),
                     'archive_sha256':'e'*64,'project':'synthetic','postgres_container':'f'*64,
                     'database_volume':'synthetic_database'}
            (child/'receipt.ready').write_text(json.dumps(receipt))
            config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
            script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
            engine=MagicMock()
            from sqlalchemy.dialects.postgresql import dialect
            engine.connect.return_value.__enter__.return_value.dialect=dialect()
            with patch.object(guard,'RUN_ROOT',root), \
                    patch.object(guard,'require_private_run'), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',return_value=['old']), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard.os,'replace',
                        side_effect=KeyboardInterrupt('synthetic interruption before local move')), \
                    patch.object(guard.time,'time',return_value=now+1), \
                    patch.object(guard.command,'upgrade') as upgrade:
                with self.assertRaises(guard.MigrationRefused) as caught:
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce=nonce)
                self.assertEqual(str(caught.exception),
                    'Migration authorization interrupted marker remains with ready receipt preserved; '
                    'operator inspection required')
            self.assertEqual(upgrade.call_count,0)
            self.assertTrue((child/'receipt.consumed').is_file())
            self.assertEqual((child/'receipt.consumed').stat().st_size,0)
            self.assertTrue((child/'receipt.ready').is_file())
            self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')
            config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
            script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
            engine=MagicMock()
            engine.connect.return_value.__enter__.return_value.dialect=dialect()
            with patch.object(guard,'RUN_ROOT',root), \
                    patch.object(guard,'require_private_run'), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',return_value=['old']), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard.command,'upgrade') as retry_upgrade:
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'interrupted marker remains with ready receipt preserved'):
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce=nonce)
                self.assertEqual(retry_upgrade.call_count,0)
            self.assertTrue((child/'receipt.consumed').is_file())
            self.assertEqual((child/'receipt.consumed').stat().st_size,0)
            self.assertTrue((child/'receipt.ready').is_file())
            self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')

    def test_retry_after_fail_closed_marker_reports_interrupted_state_without_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); run_id='a'*32; nonce='b'*64
            child=root/run_id; child.mkdir(); dump=b'fixed synthetic dump'
            (child/'database.dump').write_bytes(dump)
            identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
            anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
            required=guard.required_signature()
            now=int(time.time())
            receipt={'version':1,'run_id':run_id,'nonce_hash':hashlib.sha256(nonce.encode()).hexdigest(),
                     'issued_at':now,'expires_at':now+900,'source_identity':identity,'source_heads':['old'],
                     'target_head':'new','code_hash':guard.code_hash(),'schema_hash':guard.digest(required),
                     'anchor':anchor,'dump_sha256':hashlib.sha256(dump).hexdigest(),'dump_size':len(dump),
                     'archive_sha256':'e'*64,'project':'synthetic','postgres_container':'f'*64,
                     'database_volume':'synthetic_database'}
            (child/'receipt.ready').write_text(json.dumps(receipt))
            config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
            script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
            engine=MagicMock()
            from sqlalchemy.dialects.postgresql import dialect
            engine.connect.return_value.__enter__.return_value.dialect=dialect()
            with patch.object(guard,'RUN_ROOT',root), \
                    patch.object(guard,'require_private_run'), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',return_value=['old']), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard.os,'replace',
                        side_effect=OSError('synthetic replace failure after marker')), \
                    patch.object(Path,'unlink',
                        side_effect=OSError('synthetic marker cleanup failure')), \
                    patch.object(guard.time,'time',return_value=now+1), \
                    patch.object(guard.command,'upgrade') as upgrade:
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'marker cleanup or ownership check failed'):
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce=nonce)
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'interrupted marker remains with ready receipt preserved'):
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce=nonce)
                self.assertEqual(upgrade.call_count,0)
            self.assertTrue((child/'receipt.ready').is_file())
            self.assertTrue((child/'receipt.consumed').is_file())
            self.assertEqual((child/'receipt.consumed').stat().st_size,0)

    def test_interrupted_consumption_cleanup_failure_keeps_marker_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root,run_id,nonce,expected,child=self._receipt_fixture(directory)
            with patch.object(guard,'require_private_run'), \
                    patch.object(guard.os,'replace',
                        side_effect=OSError('synthetic replace failure after marker')), \
                    patch.object(Path,'unlink',
                        side_effect=OSError('synthetic marker cleanup failure')):
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'marker cleanup or ownership check failed'):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertTrue((child/'receipt.consumed').is_file())
                self.assertEqual((child/'receipt.consumed').stat().st_size,0)
                self.assertTrue((child/'receipt.ready').is_file())
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'interrupted marker remains with ready receipt preserved'):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertTrue((child/'receipt.consumed').is_file())
                self.assertFalse((child/'receipt.consumed').stat().st_size)

    def test_interrupted_consumption_cleanup_keeps_marker_when_ready_metadata_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            root,run_id,nonce,expected,child=self._receipt_fixture(directory)
            archive=root/'prior-valid-archive'; archive.write_bytes(b'preserved prior archive bytes')
            real_exists=Path.exists; ready_checks=[0]
            def exists(path,*args,**kwargs):
                if path.name=='receipt.ready':
                    ready_checks[0]+=1
                    if ready_checks[0]==1:
                        raise OSError('synthetic ready metadata unavailable')
                return real_exists(path,*args,**kwargs)
            with patch.object(guard,'require_private_run'), \
                    patch.object(guard.os,'replace',
                        side_effect=OSError('synthetic replace failure after marker')), \
                    patch.object(Path,'exists',exists):
                with self.assertRaises(guard.MigrationRefused) as caught:
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertEqual(str(caught.exception),
                    'Migration authorization consumption interrupted; marker cleanup or ownership '
                    'check failed; preserve the archive and inspect the migration run')
                self.assertTrue((child/'receipt.consumed').is_file())
                self.assertEqual((child/'receipt.consumed').stat().st_size,0)
                self.assertTrue((child/'receipt.ready').is_file())
                self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'interrupted marker remains with ready receipt preserved'):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
            with patch.object(guard,'require_private_run'):
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'interrupted marker remains with ready receipt preserved'):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
            self.assertTrue((child/'receipt.ready').is_file())
            self.assertTrue((child/'receipt.consumed').is_file())
            self.assertEqual((child/'receipt.consumed').stat().st_size,0)
            self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')

    def test_interrupted_consumption_cleanup_keeps_marker_when_ready_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            root,run_id,nonce,expected,child=self._receipt_fixture(directory)
            archive=root/'prior-valid-archive'; archive.write_bytes(b'preserved prior archive bytes')
            def replace(source,destination):
                Path(source).unlink()
                raise OSError('synthetic replace failure after ready vanished')
            with patch.object(guard,'require_private_run'), \
                    patch.object(guard.os,'replace',side_effect=replace):
                with self.assertRaises(guard.MigrationRefused) as caught:
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertEqual(str(caught.exception),
                    'Migration authorization consumption interrupted; marker cleanup or ownership '
                    'check failed; preserve the archive and inspect the migration run')
                self.assertTrue((child/'receipt.consumed').is_file())
                self.assertEqual((child/'receipt.consumed').stat().st_size,0)
                self.assertFalse((child/'receipt.ready').exists())
                self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')
                with self.assertRaisesRegex(guard.MigrationRefused,
                        'interrupted marker remains without ready receipt'):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertTrue((child/'receipt.consumed').is_file())
                self.assertEqual((child/'receipt.consumed').stat().st_size,0)
            self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')

    def test_interrupted_consumption_replaced_marker_is_not_deleted(self):
        for replacement in ('nonempty','empty_new_identity'):
            with self.subTest(replacement=replacement), \
                    tempfile.TemporaryDirectory() as directory:
                root,run_id,nonce,expected,child=self._receipt_fixture(directory)
                def replace(source,destination):
                    held=child/'receipt.consumed'
                    if replacement=='empty_new_identity':
                        held.unlink()
                        held.write_text('')
                    else:
                        held.write_text(json.dumps({'synthetic':'other-attempt'}))
                    raise OSError('synthetic replace failure after ownership change')
                with patch.object(guard,'require_private_run'), \
                        patch.object(guard.os,'replace',side_effect=replace):
                    with self.assertRaisesRegex(guard.MigrationRefused,
                            'marker cleanup or ownership check failed'):
                        guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                    held=child/'receipt.consumed'
                    self.assertTrue(held.is_file())
                    if replacement=='nonempty':
                        self.assertEqual(json.loads(held.read_text(encoding='utf8')),
                                         {'synthetic':'other-attempt'})
                        with self.assertRaisesRegex(guard.MigrationRefused,
                                'receipt markers are ambiguous'):
                            guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                    else:
                        self.assertEqual(held.stat().st_size,0)
                        with self.assertRaisesRegex(guard.MigrationRefused,
                                'interrupted marker remains with ready receipt preserved'):
                            guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                    self.assertTrue(held.is_file())
                    if replacement=='nonempty':
                        self.assertEqual(json.loads(held.read_text(encoding='utf8')),
                                         {'synthetic':'other-attempt'})
                    else:
                        self.assertEqual(held.stat().st_size,0)
                    self.assertTrue((child/'receipt.ready').is_file())

    def test_parent_permission_check_never_mutates_acl(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(guard,'_check_posix_parent') as posix, patch.object(guard,'_check_windows_parent') as windows:
                guard.require_private_parent(Path(directory))
                self.assertEqual(posix.call_count+windows.call_count,1)

    def test_windows_acl_unknown_allow_or_owner_is_refused_without_changes(self):
        safe={'user':'S-1-5-21-synthetic','rows':[{'owner':'S-1-5-21-synthetic','rules':[
            {'sid':'S-1-5-18','allow':True,'rights':0x1f01ff,'inherited':False,'inheritance':0,'propagation':0}]}]}
        with patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(safe).encode())):
            guard._check_windows_parent(Path('synthetic'))
        for changed in ('owner','allow'):
            value=copy.deepcopy(safe)
            if changed=='owner': value['rows'][0]['owner']='unknown'
            else: value['rows'][0]['rules'].append({'sid':'unknown','allow':True,'rights':1,
                                                  'inherited':True,'inheritance':0,'propagation':0})
            with patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(value).encode())), \
                    self.assertRaises(guard.MigrationRefused):
                guard._check_windows_parent(Path('synthetic'))

    def test_ancestor_inherit_only_is_not_direct_but_applicable_inherited_delete_child_refuses(self):
        data={'user':'S-1-5-21-synthetic','rows':[
            {'owner':'S-1-5-21-synthetic','rules':[]},
            {'owner':'S-1-5-18','rules':[{'sid':'S-1-3-0','allow':True,'rights':0x1f01ff,
                                       'inherited':False,'inheritance':3,'propagation':2}]}]}
        with patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(data).encode())):
            guard._check_windows_parent(Path('synthetic'))

        for replacement in (0x40,0x10000000):  # DELETE_CHILD and an unmapped GENERIC_ALL ACE
            data['rows'][1]['rules'][0].update(sid='unknown',inherited=True,propagation=0,rights=replacement)
            with self.subTest(replacement=replacement), \
                    patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(data).encode())), \
                    self.assertRaises(guard.MigrationRefused):
                guard._check_windows_parent(Path('synthetic'))
        # The actual private parent stays strict, including child-only grants.
        data['rows'][0]['rules']=[{'sid':'S-1-3-0','allow':True,'rights':1,
                                  'inherited':False,'inheritance':3,'propagation':2}]
        data['rows'][1]['rules']=[]
        with patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(data).encode())), \
                self.assertRaises(guard.MigrationRefused):
            guard._check_windows_parent(Path('synthetic'))

    def test_windows_owner_rights_current_owned_leaf_is_private(self):
        # Windows tempfile creates a protected OWNER RIGHTS + SYSTEM/Admin DACL.
        data={'user':'S-1-5-21-synthetic','rows':[{'owner':'S-1-5-21-synthetic','rules':[
            {'sid':sid,'allow':True,'rights':0x1f01ff,'inherited':False,'inheritance':3,'propagation':0}
            for sid in ('S-1-3-4','S-1-5-18','S-1-5-32-544')]}]}
        with patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(data).encode())):
            guard._check_windows_parent(Path('synthetic'))

    def test_windows_owner_rights_on_current_owned_archive_ancestor_is_private(self):
        # A descendant check must resolve the archive root's owner alias too.
        data={'user':'S-1-5-21-synthetic','rows':[
            {'owner':'S-1-5-21-synthetic','rules':[]},
            {'owner':'S-1-5-21-synthetic','rules':[
                {'sid':'S-1-3-4','allow':True,'rights':0x1f01ff,
                 'inherited':False,'inheritance':3,'propagation':0}]}]}
        with patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(data).encode())):
            guard._check_windows_parent(Path('synthetic'))

    def test_windows_inherited_owner_rights_resolves_only_current_node_owner(self):
        data={'user':'S-1-5-21-synthetic','rows':[
            {'owner':'S-1-5-21-synthetic','rules':[
                {'sid':'S-1-3-4','allow':True,'rights':0x1f01ff,
                 'inherited':True,'inheritance':3,'propagation':0}]},
            {'owner':'S-1-5-21-synthetic','rules':[]}]}
        with patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(data).encode())):
            guard._check_windows_parent(Path('synthetic'))
        for change in ('noncurrent_leaf_owner','noncurrent_ancestor_owner','creator_owner','unrelated_allow'):
            changed=copy.deepcopy(data)
            if change=='noncurrent_leaf_owner': changed['rows'][0]['owner']='S-1-5-18'
            elif change=='noncurrent_ancestor_owner':
                changed['rows'][1]={'owner':'S-1-5-18','rules':copy.deepcopy(data['rows'][0]['rules'])}
            elif change=='creator_owner': changed['rows'][0]['rules'][0]['sid']='S-1-3-0'
            else: changed['rows'][0]['rules'].append({'sid':'unrelated','allow':True,'rights':1,
                                                     'inherited':False,'inheritance':0,'propagation':0})
            with self.subTest(change=change), \
                    patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(changed).encode())), \
                    self.assertRaises(guard.MigrationRefused):
                guard._check_windows_parent(Path('synthetic'))

    def test_exact_trustedinstaller_is_ancestor_owner_only_never_private_leaf_allow(self):
        ti='S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
        data={'user':'S-1-5-21-synthetic','rows':[
            {'owner':'S-1-5-21-synthetic','rules':[]},{'owner':ti,'rules':[]}]}
        with patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(data).encode())):
            guard._check_windows_parent(Path('synthetic'))
        for change in ('arbitrary_service_owner','ti_leaf_owner','ti_leaf_allow'):
            changed=copy.deepcopy(data)
            if change=='arbitrary_service_owner': changed['rows'][1]['owner']='S-1-5-80-1-2-3-4-5'
            elif change=='ti_leaf_owner': changed['rows'][0]['owner']=ti
            else: changed['rows'][0]['rules']=[{'sid':ti,'allow':True,'rights':1,
                                              'inherited':False,'inheritance':0,'propagation':0}]
            with self.subTest(change=change), \
                    patch.object(guard.subprocess,'run',return_value=MagicMock(stdout=json.dumps(changed).encode())), \
                    self.assertRaises(guard.MigrationRefused):
                guard._check_windows_parent(Path('synthetic'))

    def test_duplicate_authorization_fields_are_not_last_value_wins(self):
        with self.assertRaises(guard.MigrationRefused):
            guard.strict_json('{"nonce":"old","nonce":"new"}')

    def test_missing_or_wrong_receipt_cannot_authorize_upgrade(self):
        for run_id,nonce in (('../escape','b'*64),('a'*32,'bad'),('a'*32,'b'*64)):
            with tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(guard.MigrationRefused):
                    guard.consume_receipt(Path(directory),run_id,nonce,{})

    def test_corrupt_expired_wrong_target_and_nonce_receipts_remain_unconsumed(self):
        mutations=({'target_head':'wrong'},{'expires_at':1001},{'nonce_hash':'f'*64},{'dump_sha256':'f'*64},
                   {'source_heads':['wrong']},{'version':True},{'dump_size':999})
        for mutation in mutations:
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root=Path(directory); run_id='a'*32; nonce='b'*64
                child=root/run_id; child.mkdir(); data=b'synthetic dump'; (child/'database.dump').write_bytes(data)
                expected={'source_identity':{'system_identifier':'123','database':'mjobs_test','database_oid':42},
                          'source_heads':['old'],'target_head':'new','code_hash':'c'*64,'schema_hash':'d'*64,'anchor':None}
                value=dict(expected,version=1,run_id=run_id,nonce_hash=hashlib.sha256(nonce.encode()).hexdigest(),
                    issued_at=1000,expires_at=1900,dump_sha256=hashlib.sha256(data).hexdigest(),dump_size=len(data),
                    archive_sha256='e'*64,project='synthetic',postgres_container='f'*64,database_volume='synthetic_database')
                value.update(mutation); (child/'receipt.ready').write_text(json.dumps(value))
                with patch.object(guard,'require_private_run'), self.assertRaises(guard.MigrationRefused):
                    guard.consume_receipt(root,run_id,nonce,expected,clock=1001)
                self.assertTrue((child/'receipt.ready').exists()); self.assertFalse((child/'receipt.consumed').exists())

    def test_compose_volume_is_confined_to_postgres_and_migrate(self):
        import yaml
        root=Path(__file__).resolve().parents[2]
        config=yaml.safe_load((root/'compose.yml').read_text())
        consumers={name for name,service in config['services'].items()
                   if any(str(v).startswith('migration-backups:') for v in service.get('volumes',[]))}
        self.assertEqual(consumers,{'postgres','migrate'})
        self.assertNotIn('docker.sock',(root/'compose.yml').read_text())

    def test_restored_identity_mismatch_after_upgrade_is_refused(self):
        config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
        script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
        engine=MagicMock()
        from sqlalchemy.dialects.postgresql import dialect
        engine.connect.return_value.__enter__.return_value.dialect=dialect()
        source_identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
        restored_identity=dict(source_identity,database_oid=99)
        anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
        with patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                patch.object(guard,'create_engine',return_value=engine), \
                patch.object(guard,'current_heads',side_effect=[['old'],['new']]), \
                patch.object(guard,'workspace_anchor',return_value=anchor), \
                patch.object(guard,'database_identity',side_effect=[source_identity,restored_identity]), \
                patch.object(guard,'observed_signature',return_value=guard.required_signature()), \
                patch.object(guard,'consume_receipt',return_value={}) as consume, \
                patch.object(guard.command,'upgrade') as upgrade:
            with self.assertRaisesRegex(guard.MigrationRefused,'Database identity changed'):
                guard.migrate_guarded('synthetic-never-connected',config,
                                      run_id='a'*32,nonce='b'*64)
            consume.assert_called_once()
            upgrade.assert_called_once()

    def test_postvalidation_refuses_restored_database_identity_mismatch(self):
        connection=MagicMock(); expected=guard.required_signature()
        from sqlalchemy.dialects.postgresql import dialect
        connection.dialect=dialect()
        source_identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
        restored_identity=dict(source_identity,database_oid=99)
        with patch.object(guard,'current_heads',return_value=['target']), \
                patch.object(guard,'database_identity',return_value=restored_identity), \
                patch.object(guard,'observed_signature',return_value=expected), \
                self.assertRaisesRegex(guard.MigrationRefused,'Database identity changed'):
            guard.validate_database(connection,'target',None,
                                    expected_identity=source_identity)


class OfflineSequenceTests(unittest.TestCase):
    """Real host driver ordering; existing backup archive verifier, no Docker calls."""
    def exercise(self, root, *, failure=None, archive_name='archive', capture_error=False,
                 capture_state=False):
        from cli import guarded_migration as host
        from tests.unit.test_local_backup import LocalBackupTests
        events=[]; archive=root/archive_name; source={'identity':{'database':'mjobs_test','database_oid':42,
            'system_identifier':'123'},'heads':['old'],
            'anchor':{'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}}
        pg={'container':'f'*64,'image':'sha256:'+'a'*64,
            'volumes':{'migration-backups':'synthetic_migration-backups','database':'synthetic_database'}}
        migration=dict(pg,container='e'*64,volumes={'migration-backups':'synthetic_migration-backups'})
        def create(project, destination):
            events.append('backup')
            if failure=='backup': raise host.backup.BackupError('synthetic failed dump')
            destination.mkdir(); manifest=LocalBackupTests.archive_fixture(destination)
            manifest.update(source_project='synthetic',alembic_revision='old')
            if failure=='wrong_project': manifest['source_project']='different'
            (destination/'manifest.json').write_text(json.dumps(manifest))
            return manifest
        def backup_run(*args,**kwargs):
            if (failure=='staging' and args and args[0][:2]==['docker','cp']):
                raise host.backup.BackupError('synthetic staging copy failure')
            return b''
        markers={'pending':False,'ready':False,'consumed':False}
        withdraw_calls=[0]
        inspect_calls=[0]
        metadata_calls=[0]
        nodes={}
        def set_node(name,*,mode=None,uid=10001,links=1):
            nodes[name]={'mode':stat.S_IFREG|0o600 if mode is None else mode,
                         'uid':uid,'links':links}
        def move_node(source,destination):
            if source in nodes:
                nodes[destination]=nodes.pop(source)
        volume=root/'volume'
        def local_path(path):
            if isinstance(path,str) and path.startswith(host.VOLUME_PATH+'/'):
                return volume / path[len(host.VOLUME_PATH)+1:]
            return None
        def execute(*args,**kwargs):
            action=kwargs['action']; events.append(action)
            if 'version' in args: return b'pg_dump (PostgreSQL) 17.6\n'
            if '--version' in args: return b'pg_restore (PostgreSQL) 17.6\n'
            if '--list' in args:
                if failure=='list': raise host.backup.BackupError('synthetic invalid native dump')
                return b'; synthetic list structure\n'
            if action=='Create private migration run':
                local=local_path(args[-1])
                local.mkdir(parents=True,exist_ok=True)
                return b''
            if args[2:3]==('sha256sum',) or 'sha256sum' in args:
                markers['pending']=True
                run=local_path(args[-1].rsplit('/',1)[0])
                (run/'database.dump').write_bytes((archive/'database.dump').read_bytes())
                (run/'receipt.pending').write_bytes(b'{}')
                nodes.clear(); set_node('receipt.pending')
                return (host.backup.checksum(archive/'database.dump')+'  database.dump\n').encode()
            if action=='Publish one-use migration authorization':
                if failure=='publish_failed_before_rename':
                    raise host.backup.BackupError('synthetic publish failure')
                local_src=local_path(args[-2]); local_dst=local_path(args[-1])
                if local_src.exists(): local_src.replace(local_dst)
                move_node('receipt.pending','receipt.ready')
                markers['pending']=False; markers['ready']=True; markers['consumed']=False
                if failure=='publish_conflict_consumed_ready':
                    local_dst.replace(local_dst.parent/'receipt.consumed')
                    (local_dst.parent/'receipt.consumed').write_bytes(
                        b'{"receipt":"first-consumed"}')
                    move_node('receipt.ready','receipt.consumed')
                    markers['ready']=False; markers['consumed']=True
                    local_dst.write_bytes(b'{"receipt":"late-ready"}')
                    set_node('receipt.ready')
                    markers['ready']=True
                if failure in ('publish_transport_failure','publish_withdraw_ack_lost',
                               'publish_withdraw_late_publish','publish_withdraw_late_consumed',
                               'publish_conflict_consumed_ready','inspection_unavailable_ready',
                               'publish_conflict_race_ready_consumed',
                               'ready_changes_type_before_withdraw',
                               'ready_changes_ownership_before_withdraw','metadata_delayed',
                               'withdraw_fails_then_marker_unsafe',
                               'metadata_unavailable_once_after_failed_withdrawal',
                               'metadata_interrupted','withdraw_interrupted_ready',
                               'withdraw_interrupted_consumed','withdraw_interrupted_unsafe',
                               'withdraw_interrupted_pending'):
                    raise host.backup.BackupError('synthetic lost publish response')
                if failure=='publish_interrupted':
                    raise KeyboardInterrupt('synthetic interruption during publication')
                return b''
            if action=='Withdraw unpublished migration authorization':
                if failure=='withdraw_fails_then_marker_unsafe':
                    set_node('receipt.ready',mode=stat.S_IFDIR|0o700,links=2)
                    raise host.backup.BackupError('synthetic withdrawal failure')
                if failure=='withdraw_interrupted_ready':
                    raise KeyboardInterrupt('synthetic withdrawal interruption')
                if failure=='withdraw_interrupted_consumed':
                    local_src=local_path(args[-2])
                    local_src.replace(local_src.parent/'receipt.consumed')
                    move_node('receipt.ready','receipt.consumed')
                    markers['ready']=False; markers['consumed']=True
                    raise KeyboardInterrupt('synthetic withdrawal interruption after consumption')
                if failure=='withdraw_interrupted_unsafe':
                    set_node('receipt.ready',mode=stat.S_IFDIR|0o700,links=2)
                    raise KeyboardInterrupt('synthetic withdrawal interruption with unsafe state')
                if failure=='withdraw_interrupted_pending':
                    local_src=local_path(args[-2]); local_dst=local_path(args[-1])
                    local_src.replace(local_dst)
                    move_node('receipt.ready','receipt.pending')
                    markers['ready']=False; markers['pending']=True
                    raise KeyboardInterrupt('synthetic withdrawal interruption after local withdrawal')
                if failure in ('withdraw_failed','withdraw_failed_indeterminate',
                               'metadata_unavailable_once_after_failed_withdrawal'):
                    raise host.backup.BackupError('synthetic withdrawal failure')
                if not markers['ready']:
                    raise host.backup.BackupError('synthetic withdrawal has no ready marker')
                local_src=local_path(args[-2]); local_dst=local_path(args[-1])
                if local_src.exists(): local_src.replace(local_dst)
                move_node('receipt.ready','receipt.pending')
                markers['ready']=False; markers['pending']=True
                withdraw_calls[0]+=1
                if failure=='publish_withdraw_late_publish' and withdraw_calls[0]==1:
                    # The original publication command completes after withdrawal.
                    local_dst.replace(local_src)
                    move_node('receipt.pending','receipt.ready')
                    markers['pending']=False; markers['ready']=True
                if failure=='publish_withdraw_late_consumed' and withdraw_calls[0]==1:
                    # A late publication completes and the protected handoff consumes it.
                    local_dst.replace(local_src)
                    move_node('receipt.pending','receipt.ready')
                    markers['pending']=False; markers['ready']=True
                    local_src.replace(local_src.parent/'receipt.consumed')
                    move_node('receipt.ready','receipt.consumed')
                    markers['ready']=False; markers['consumed']=True
                if failure in ('withdraw_ack_lost','publish_withdraw_ack_lost'):
                    raise host.backup.BackupError('synthetic lost withdrawal acknowledgement')
                return b''
            if action=='Inspect unpublished migration authorization':
                if failure in ('withdraw_failed_indeterminate','inspection_unavailable_ready'):
                    raise host.backup.BackupError('synthetic marker inspection failure')
                local=local_path(args[-1])
                if local is None or not local.is_dir():
                    raise host.backup.BackupError('synthetic marker inspection unavailable')
                inspect_calls[0]+=1
                if inspect_calls[0]==2 and failure=='ready_changes_type_before_withdraw':
                    set_node('receipt.ready',mode=stat.S_IFDIR|0o700,links=2)
                if inspect_calls[0]==2 and failure=='ready_changes_ownership_before_withdraw':
                    set_node('receipt.ready',uid=0)
                if failure=='publish_conflict_race_ready_consumed' and inspect_calls[0]>=2:
                    if not (local/'receipt.consumed').exists():
                        (local/'receipt.consumed').write_bytes(b'{"receipt":"first-consumed"}')
                    set_node('receipt.consumed')
                    markers['consumed']=True
                return ('\n'.join(sorted(path.name for path in local.iterdir()))+'\n').encode()
            if action=='Inspect unpublished migration authorization metadata':
                if failure=='metadata_delayed':
                    raise host.backup.BackupError('synthetic marker metadata delayed')
                if failure=='metadata_interrupted':
                    raise KeyboardInterrupt('synthetic marker metadata interruption')
                if failure=='metadata_unavailable_once_after_failed_withdrawal':
                    metadata_calls[0]+=1
                    if metadata_calls[0]==2:
                        raise host.backup.BackupError('synthetic marker metadata briefly unavailable')
                name=args[-1].rsplit('/',1)[-1]
                if name not in nodes:
                    raise host.backup.BackupError('synthetic marker metadata unavailable')
                info=nodes[name]
                return (f"{info['mode']:x}|{info['uid']}|{info['mode']&0o777:o}|{info['links']}\n").encode()
            return b''
        def launch(*args,**kwargs):
            events.append('launch')
            self.assertIn('--pull',args); self.assertIn('never',args); self.assertNotIn('--build',args)
            self.assertEqual(set(json.loads(kwargs['stdin'].read())),{'nonce'})
            return b''
        states={name:'exited' for name in host.backup.WRITERS}; states['postgres']='running'
        migrate_calls=[0]
        def inspect(project,service,environment):
            if service=='postgres': return pg
            migrate_calls[0]+=1
            if failure in ('migration_identity','withdraw_failed','withdraw_failed_indeterminate',
                           'withdraw_ack_lost') and migrate_calls[0]>=3:
                return dict(migration,container='d'*64)
            if failure=='prelaunch_interrupted' and migrate_calls[0]>=3:
                raise KeyboardInterrupt('synthetic interruption before launch')
            return migration
        script=MagicMock(); script.get_heads.return_value=['new']
        script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
        with ExitStack() as stack:
            for owner,name,value in ((host.guard,'require_private_parent',MagicMock()),
                    (host.guard,'require_private_archive',MagicMock()),(host.guard,'code_hash',lambda:'c'*64),
                    (host,'inspect_service',inspect),
                    (host,'_state',lambda *a,**k:copy.deepcopy(source)),
                    (host,'_exec',execute),(host.backup,'_config',lambda:{}),
                    (host.backup,'_service_states',lambda *a:dict(states)),
                    (host.backup,'create_backup',create),(host.backup,'_run',backup_run),
                    (host.backup,'_compose',launch)):
                stack.enter_context(patch.object(owner,name,value))
            stack.enter_context(patch.object(host.ScriptDirectory,'from_config',return_value=script))
            if failure=='copy':
                stack.enter_context(patch.object(host.shutil,'copyfile',
                                                 side_effect=OSError('synthetic copy failure')))
            if failure:
                with self.assertRaises((host.guard.MigrationRefused,host.backup.BackupError,OSError,
                                        KeyboardInterrupt)) as caught:
                    host.run('synthetic',archive)
                error=caught.exception
            else:
                error=None
                self.assertEqual(host.run('synthetic',archive),archive)
        result=(events,archive,error) if capture_error else (events,archive)
        return result+(markers,) if capture_state else result

    def test_missing_failed_or_wrong_source_backup_never_launches_migration(self):
        for failure in ('backup','list','wrong_project'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as directory:
                events,archive=self.exercise(Path(directory),failure=failure)
                self.assertNotIn('launch',events)
                if failure!='backup': self.assertTrue((archive/'database.dump').is_file())

    def test_copy_failure_preserves_archive_and_retry_launches_once(self):
        for failure in ('copy','staging'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                events,archive=self.exercise(root,failure=failure)
                self.assertNotIn('launch',events)
                self.assertNotIn('Publish one-use migration authorization',events)
                self.assertTrue((archive/'database.dump').is_file())
                retry_events,retry_archive=self.exercise(root,archive_name='retry-archive')
                self.assertEqual(retry_events.count('launch'),1)
                self.assertTrue(retry_archive.is_dir())
                self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_identity_refusal_after_publish_withdraws_authorization_and_preserves_archive(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            events,archive,error=self.exercise(root,failure='migration_identity',capture_error=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertIn('Migration service changed before launch',str(error))
            self.assertNotIn('launch',events)
            self.assertIn('Publish one-use migration authorization',events)
            self.assertIn('Withdraw unpublished migration authorization',events)
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            retry_events,retry_archive=self.exercise(root,archive_name='retry-archive')
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)
            self.assertEqual(retry_events.count('launch'),1)
            self.assertTrue(retry_archive.is_dir())

    def test_existing_valid_archive_is_preserved_atomically_before_backup_or_launch(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            self.exercise(root)
            archive=root/'archive'
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            events,_,error=self.exercise(root,failure='occupied',capture_error=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertIn('Choose a new backup destination',str(error))
            self.assertEqual(events,[])
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)

    def test_interrupted_or_unconfirmed_publication_withdraws_unpublished_authorization(self):
        from cli import guarded_migration as host
        cases=(
            'publish_transport_failure',
            'publish_interrupted',
            'prelaunch_interrupted',
        )
        message=('Migration authorization handoff was interrupted before launch; authorization is in '
                 'pending (withdrawn) state; preserve the archive and inspect the migration run')
        for failure in cases:
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                events,archive,error,markers=self.exercise(
                    root,failure=failure,capture_error=True,capture_state=True)
                self.assertIsInstance(error,host.guard.MigrationRefused)
                self.assertEqual(str(error),message)
                self.assertNotIn('launch',events)
                self.assertIn('Publish one-use migration authorization',events)
                self.assertIn('Withdraw unpublished migration authorization',events)
                self.assertIn('Inspect unpublished migration authorization',events)
                self.assertEqual(markers,{'pending':True,'ready':False,'consumed':False})
                before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in archive.rglob('*') if path.is_file()}
                retry_events,retry_archive,_,retry_markers=self.exercise(
                    root,archive_name='retry-archive',capture_error=True,capture_state=True)
                after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in archive.rglob('*') if path.is_file()}
                self.assertEqual(before,after)
                self.assertEqual(retry_events.count('launch'),1)
                self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
                self.assertTrue(retry_archive.is_dir())
                self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_failed_withdrawal_after_publish_refusal_reports_unconfirmed_state(self):
        from cli import guarded_migration as host
        cases=(
            ('withdraw_failed',
             'Migration service changed before launch; authorization remains in ready (published) state; '
             'preserve the archive and inspect the migration run',2,5),
            ('withdraw_failed_indeterminate',
             'Migration service changed before launch; authorization withdrawal could not be '
             'confirmed; preserve the archive and inspect the migration run',0,1),
        )
        for failure,message,withdrawals,probes in cases:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                events,archive,error,markers=self.exercise(
                    root,failure=failure,capture_error=True,capture_state=True)
                self.assertIsInstance(error,host.guard.MigrationRefused)
                self.assertEqual(str(error),message)
                self.assertNotIn(str(root),str(error))
                self.assertNotIn('synthetic',str(error))
                self.assertNotIn('launch',events)
                self.assertIn('Publish one-use migration authorization',events)
                self.assertEqual(events.count('Withdraw unpublished migration authorization'),withdrawals)
                self.assertEqual(events.count('Inspect unpublished migration authorization'),probes)
                self.assertEqual(markers,{'pending':False,'ready':True,'consumed':False})
                before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in archive.rglob('*') if path.is_file()}
                retry_events,retry_archive,_,retry_markers=self.exercise(
                    root,archive_name='retry-archive',capture_error=True,capture_state=True)
                after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in archive.rglob('*') if path.is_file()}
                self.assertEqual(before,after)
                self.assertEqual(retry_events.count('launch'),1)
                self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
                self.assertTrue(retry_archive.is_dir())

    def test_lost_withdrawal_acknowledgement_reports_withdrawn_state_and_protected_handoff(self):
        from cli import guarded_migration as host
        cases=(
            ('publish_withdraw_ack_lost',
             'Migration authorization handoff was interrupted before launch; authorization is in '
             'pending (withdrawn) state; preserve the archive and inspect the migration run'),
            ('withdraw_ack_lost',
             'Migration service changed before launch; authorization is in pending (withdrawn) state; '
             'preserve the archive and inspect the migration run'),
        )
        for failure,message in cases:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                events,archive,error,markers=self.exercise(
                    root,failure=failure,capture_error=True,capture_state=True)
                self.assertIsInstance(error,host.guard.MigrationRefused)
                self.assertEqual(str(error),message)
                self.assertNotIn(str(root),str(error))
                self.assertNotIn('synthetic',str(error))
                self.assertNotIn('launch',events)
                self.assertIn('Publish one-use migration authorization',events)
                self.assertIn('Withdraw unpublished migration authorization',events)
                self.assertIn('Inspect unpublished migration authorization',events)
                self.assertEqual(markers,{'pending':True,'ready':False,'consumed':False})
                run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
                self.assertEqual(len(run_dirs),1)
                run=run_dirs[0]; run_id=run.name
                self.assertRegex(run_id,r'^[0-9a-f]{32}$')
                self.assertTrue((run/'receipt.pending').is_file())
                self.assertFalse((run/'receipt.ready').exists())
                self.assertFalse((run/'receipt.consumed').exists())
                self.assertTrue((run/'database.dump').is_file())
                pending_bytes=(run/'receipt.pending').read_bytes()
                before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in archive.rglob('*') if path.is_file()}
                config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
                script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
                engine=MagicMock()
                from sqlalchemy.dialects.postgresql import dialect
                engine.connect.return_value.__enter__.return_value.dialect=dialect()
                anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
                identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
                with _protected_runtime_patches(), \
                        patch.object(guard,'RUN_ROOT',root/'volume'), \
                        patch.object(guard,'create_engine',return_value=engine), \
                        patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                        patch.object(guard,'current_heads',return_value=['old']), \
                        patch.object(guard,'workspace_anchor',return_value=anchor), \
                        patch.object(guard,'database_identity',return_value=identity), \
                        patch.object(guard.command,'upgrade') as upgrade:
                    with self.assertRaises(guard.MigrationRefused) as caught:
                        guard.migrate_guarded('synthetic-never-connected',config,
                                              run_id=run_id,nonce='b'*64)
                    self.assertEqual(str(caught.exception),
                        'Migration authorization receipt is in pending (withdrawn) state; '
                        'operator inspection required')
                self.assertEqual(upgrade.call_count,0)
                self.assertTrue((run/'receipt.pending').is_file())
                self.assertEqual((run/'receipt.pending').read_bytes(),pending_bytes)
                self.assertFalse((run/'receipt.ready').exists())
                self.assertFalse((run/'receipt.consumed').exists())
                retry_events,retry_archive,_,retry_markers=self.exercise(
                    root,archive_name='retry-archive',capture_error=True,capture_state=True)
                after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in archive.rglob('*') if path.is_file()}
                self.assertEqual(before,after)
                self.assertEqual(retry_events.count('launch'),1)
                self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
                self.assertTrue(retry_archive.is_dir())
                self.assertEqual((run/'receipt.pending').read_bytes(),pending_bytes)
                self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_late_publication_after_withdrawal_reconciles_or_reports_consumed_state(self):
        from cli import guarded_migration as host
        cases=(
            ('publish_withdraw_late_publish',
             'Migration authorization handoff was interrupted before launch; authorization is in '
             'pending (withdrawn) state; preserve the archive and inspect the migration run',
             {'pending':True,'ready':False,'consumed':False},2,5,
             'Migration authorization receipt is in pending (withdrawn) state; operator inspection required',
             'receipt.pending'),
            ('publish_withdraw_late_consumed',
             'Migration authorization handoff was interrupted before launch; authorization receipt '
             'marker is in consumed state; preserve the archive and inspect the migration run',
             {'pending':False,'ready':False,'consumed':True},1,3,
             'Migration authorization receipt is already consumed; operator inspection required',
             'receipt.consumed'),
        )
        for failure,message,expected_markers,withdrawals,probes,handoff_message,marker_file in cases:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                events,archive,error,markers=self.exercise(
                    root,failure=failure,capture_error=True,capture_state=True)
                self.assertIsInstance(error,host.guard.MigrationRefused)
                self.assertEqual(str(error),message)
                self.assertNotIn('launch',events)
                self.assertIn('Publish one-use migration authorization',events)
                self.assertEqual(events.count('Withdraw unpublished migration authorization'),withdrawals)
                self.assertEqual(events.count('Inspect unpublished migration authorization'),probes)
                self.assertEqual(markers,expected_markers)
                run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
                self.assertEqual(len(run_dirs),1)
                run=run_dirs[0]; run_id=run.name
                self.assertRegex(run_id,r'^[0-9a-f]{32}$')
                for name in ('receipt.pending','receipt.ready','receipt.consumed'):
                    self.assertEqual((run/name).exists(),name==marker_file)
                marker_bytes=(run/marker_file).read_bytes()
                before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in archive.rglob('*') if path.is_file()}
                config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
                script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
                engine=MagicMock()
                from sqlalchemy.dialects.postgresql import dialect
                engine.connect.return_value.__enter__.return_value.dialect=dialect()
                anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
                identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
                with _protected_runtime_patches(), \
                        patch.object(guard,'RUN_ROOT',root/'volume'), \
                        patch.object(guard,'create_engine',return_value=engine), \
                        patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                        patch.object(guard,'current_heads',return_value=['old']), \
                        patch.object(guard,'workspace_anchor',return_value=anchor), \
                        patch.object(guard,'database_identity',return_value=identity), \
                        patch.object(guard.command,'upgrade') as upgrade:
                    with self.assertRaises(guard.MigrationRefused) as caught:
                        guard.migrate_guarded('synthetic-never-connected',config,
                                              run_id=run_id,nonce='b'*64)
                    self.assertEqual(str(caught.exception),handoff_message)
                self.assertEqual(upgrade.call_count,0)
                self.assertEqual((run/marker_file).read_bytes(),marker_bytes)
                for name in ('receipt.pending','receipt.ready','receipt.consumed'):
                    self.assertEqual((run/name).exists(),name==marker_file)
                retry_events,retry_archive,_,retry_markers=self.exercise(
                    root,archive_name='retry-archive',capture_error=True,capture_state=True)
                after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in archive.rglob('*') if path.is_file()}
                self.assertEqual(before,after)
                self.assertEqual(retry_events.count('launch'),1)
                self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
                self.assertTrue(retry_archive.is_dir())
                self.assertEqual((run/marker_file).read_bytes(),marker_bytes)
                self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_late_ready_beside_consumed_receipt_is_never_mutated_or_auto_consumed(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            other=root/'volume'/('b'*32); other.mkdir(parents=True)
            (other/'receipt.consumed').write_bytes(b'{"receipt":"other-owner-consumed"}')
            other_bytes=(other/'receipt.consumed').read_bytes()
            events,archive,error,markers=self.exercise(
                root,failure='publish_conflict_consumed_ready',capture_error=True,capture_state=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertEqual(str(error),
                'Migration authorization handoff was interrupted before launch; authorization '
                'receipt marker state is ambiguous; preserve the archive and inspect the migration run')
            self.assertNotIn(str(root),str(error))
            self.assertNotIn('synthetic',str(error))
            self.assertNotIn('launch',events)
            self.assertIn('Publish one-use migration authorization',events)
            self.assertEqual(events.count('Withdraw unpublished migration authorization'),0)
            self.assertEqual(events.count('Inspect unpublished migration authorization'),1)
            self.assertEqual(markers,{'pending':False,'ready':True,'consumed':True})
            run_dirs=[path for path in (root/'volume').iterdir()
                      if path.is_dir() and path!=other]
            self.assertEqual(len(run_dirs),1)
            run=run_dirs[0]; run_id=run.name
            self.assertRegex(run_id,r'^[0-9a-f]{32}$')
            self.assertFalse((run/'receipt.pending').exists())
            self.assertTrue((run/'receipt.ready').is_file())
            self.assertTrue((run/'receipt.consumed').is_file())
            ready_bytes=(run/'receipt.ready').read_bytes()
            consumed_bytes=(run/'receipt.consumed').read_bytes()
            self.assertNotEqual(ready_bytes,consumed_bytes)
            self.assertEqual(consumed_bytes,b'{"receipt":"first-consumed"}')
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
            script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
            engine=MagicMock()
            from sqlalchemy.dialects.postgresql import dialect
            engine.connect.return_value.__enter__.return_value.dialect=dialect()
            anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
            identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
            with _protected_runtime_patches(), \
                    patch.object(guard,'RUN_ROOT',root/'volume'), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',return_value=['old']), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard.command,'upgrade') as upgrade:
                with self.assertRaises(guard.MigrationRefused) as caught:
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce='b'*64)
                self.assertEqual(str(caught.exception),
                    'Migration authorization receipt markers are ambiguous; operator inspection required')
            self.assertEqual(upgrade.call_count,0)
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertEqual((run/'receipt.consumed').read_bytes(),consumed_bytes)
            self.assertFalse((run/'receipt.pending').exists())
            self.assertEqual((other/'receipt.consumed').read_bytes(),other_bytes)
            retry_events,retry_archive,_,retry_markers=self.exercise(
                root,archive_name='retry-archive',capture_error=True,capture_state=True)
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)
            self.assertEqual(retry_events.count('launch'),1)
            self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
            self.assertTrue(retry_archive.is_dir())
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertEqual((run/'receipt.consumed').read_bytes(),consumed_bytes)
            self.assertEqual((other/'receipt.consumed').read_bytes(),other_bytes)
            self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_unavailable_marker_inspection_fails_closed_without_conflicting_withdrawal(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            events,archive,error,markers=self.exercise(
                root,failure='inspection_unavailable_ready',capture_error=True,capture_state=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertEqual(str(error),
                'Migration authorization handoff was interrupted before launch; withdrawal could '
                'not be confirmed; preserve the archive and inspect the migration run')
            self.assertNotIn(str(root),str(error))
            self.assertNotIn('synthetic',str(error))
            self.assertNotIn('launch',events)
            self.assertIn('Publish one-use migration authorization',events)
            self.assertEqual(events.count('Withdraw unpublished migration authorization'),0)
            self.assertEqual(events.count('Inspect unpublished migration authorization'),1)
            self.assertEqual(markers,{'pending':False,'ready':True,'consumed':False})
            run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
            self.assertEqual(len(run_dirs),1)
            run=run_dirs[0]
            self.assertTrue((run/'receipt.ready').is_file())
            self.assertFalse((run/'receipt.pending').exists())
            self.assertFalse((run/'receipt.consumed').exists())
            ready_bytes=(run/'receipt.ready').read_bytes()
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            retry_events,retry_archive,_,retry_markers=self.exercise(
                root,archive_name='retry-archive',capture_error=True,capture_state=True)
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)
            self.assertEqual(retry_events.count('launch'),1)
            self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
            self.assertTrue(retry_archive.is_dir())
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertFalse((run/'receipt.pending').exists())
            self.assertFalse((run/'receipt.consumed').exists())
            self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_racing_consumed_and_late_ready_observation_fails_closed_without_mutation(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            events,archive,error,markers=self.exercise(
                root,failure='publish_conflict_race_ready_consumed',
                capture_error=True,capture_state=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertEqual(str(error),
                'Migration authorization handoff was interrupted before launch; authorization '
                'receipt marker state is ambiguous; preserve the archive and inspect the migration run')
            self.assertNotIn(str(root),str(error))
            self.assertNotIn('synthetic',str(error))
            self.assertNotIn('launch',events)
            self.assertIn('Publish one-use migration authorization',events)
            self.assertEqual(events.count('Withdraw unpublished migration authorization'),0)
            self.assertEqual(events.count('Inspect unpublished migration authorization'),2)
            self.assertEqual(markers,{'pending':False,'ready':True,'consumed':True})
            run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
            self.assertEqual(len(run_dirs),1)
            run=run_dirs[0]; run_id=run.name
            self.assertRegex(run_id,r'^[0-9a-f]{32}$')
            self.assertFalse((run/'receipt.pending').exists())
            self.assertTrue((run/'receipt.ready').is_file())
            self.assertTrue((run/'receipt.consumed').is_file())
            ready_bytes=(run/'receipt.ready').read_bytes()
            consumed_bytes=(run/'receipt.consumed').read_bytes()
            self.assertNotEqual(ready_bytes,consumed_bytes)
            self.assertEqual(consumed_bytes,b'{"receipt":"first-consumed"}')
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
            script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
            engine=MagicMock()
            from sqlalchemy.dialects.postgresql import dialect
            engine.connect.return_value.__enter__.return_value.dialect=dialect()
            anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
            identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
            with _protected_runtime_patches(), \
                    patch.object(guard,'RUN_ROOT',root/'volume'), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',return_value=['old']), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard.command,'upgrade') as upgrade:
                with self.assertRaises(guard.MigrationRefused) as caught:
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce='b'*64)
                self.assertEqual(str(caught.exception),
                    'Migration authorization receipt markers are ambiguous; operator inspection required')
            self.assertEqual(upgrade.call_count,0)
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertEqual((run/'receipt.consumed').read_bytes(),consumed_bytes)
            self.assertFalse((run/'receipt.pending').exists())
            retry_events,retry_archive,_,retry_markers=self.exercise(
                root,archive_name='retry-archive',capture_error=True,capture_state=True)
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)
            self.assertEqual(retry_events.count('launch'),1)
            self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
            self.assertTrue(retry_archive.is_dir())
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertEqual((run/'receipt.consumed').read_bytes(),consumed_bytes)
            self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_consume_receipt_rereads_late_ready_visible_during_consumed_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); run_id='a'*32; nonce='b'*64
            child=root/run_id; child.mkdir(); dump=b'fixed synthetic dump'
            (child/'database.dump').write_bytes(dump)
            consumed=b'{"receipt":"first-consumed"}'
            (child/'receipt.consumed').write_bytes(consumed)
            archive=root/'prior-valid-archive'; archive.write_bytes(b'preserved prior archive bytes')
            late=b'{"receipt":"late-ready"}'
            def expose_late_ready(read_number):
                if read_number==4:
                    (child/'receipt.ready').write_bytes(late)
            config=MagicMock(); script=MagicMock(); script.get_heads.return_value=['new']
            script.walk_revisions.return_value=[type('Revision',(),{'revision':'old'})()]
            engine=MagicMock()
            from sqlalchemy.dialects.postgresql import dialect
            engine.connect.return_value.__enter__.return_value.dialect=dialect()
            anchor={'id':'workspace','operation_mode':'PERSONAL','bound_at':'2026-10-17T00:00:00Z'}
            identity={'system_identifier':'123','database':'mjobs_test','database_oid':42}
            with _protected_runtime_patches(on_consumed_lstat=expose_late_ready), \
                    patch.object(guard,'RUN_ROOT',root), \
                    patch.object(guard,'create_engine',return_value=engine), \
                    patch.object(guard.ScriptDirectory,'from_config',return_value=script), \
                    patch.object(guard,'current_heads',return_value=['old']), \
                    patch.object(guard,'workspace_anchor',return_value=anchor), \
                    patch.object(guard,'database_identity',return_value=identity), \
                    patch.object(guard.command,'upgrade') as upgrade:
                with self.assertRaises(guard.MigrationRefused) as caught:
                    guard.migrate_guarded('synthetic-never-connected',config,
                                          run_id=run_id,nonce=nonce)
                self.assertEqual(str(caught.exception),
                    'Migration authorization receipt markers are ambiguous; operator inspection required')
            self.assertEqual(upgrade.call_count,0)
            self.assertEqual((child/'receipt.consumed').read_bytes(),consumed)
            self.assertEqual((child/'receipt.ready').read_bytes(),late)
            self.assertFalse((child/'receipt.pending').exists())
            self.assertEqual(archive.read_bytes(),b'preserved prior archive bytes')

    def test_unexpected_marker_type_or_ownership_change_blocks_withdrawal_mutation(self):
        from cli import guarded_migration as host
        message=('Migration authorization handoff was interrupted before launch; migration marker '
                 'ownership or type is unsafe; preserve the archive and inspect the migration run')
        for failure in ('ready_changes_type_before_withdraw',
                        'ready_changes_ownership_before_withdraw'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                events,archive,error,markers=self.exercise(
                    root,failure=failure,capture_error=True,capture_state=True)
                self.assertIsInstance(error,host.guard.MigrationRefused)
                self.assertEqual(str(error),message)
                self.assertNotIn(str(root),str(error))
                self.assertNotIn('synthetic',str(error))
                self.assertNotIn('launch',events)
                self.assertIn('Publish one-use migration authorization',events)
                self.assertEqual(events.count('Withdraw unpublished migration authorization'),0)
                self.assertEqual(events.count('Inspect unpublished migration authorization'),2)
                self.assertEqual(events.count(
                    'Inspect unpublished migration authorization metadata'),1)
                self.assertEqual(markers,{'pending':False,'ready':True,'consumed':False})
                run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
                self.assertEqual(len(run_dirs),1)
                run=run_dirs[0]
                self.assertTrue((run/'receipt.ready').is_file())
                self.assertFalse((run/'receipt.pending').exists())
                self.assertFalse((run/'receipt.consumed').exists())
                ready_bytes=(run/'receipt.ready').read_bytes()
                before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in archive.rglob('*') if path.is_file()}
                retry_events,retry_archive,_,retry_markers=self.exercise(
                    root,archive_name='retry-archive',capture_error=True,capture_state=True)
                after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in archive.rglob('*') if path.is_file()}
                self.assertEqual(before,after)
                self.assertEqual(retry_events.count('launch'),1)
                self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
                self.assertTrue(retry_archive.is_dir())
                self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
                self.assertFalse((run/'receipt.pending').exists())
                self.assertFalse((run/'receipt.consumed').exists())
                self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_delayed_marker_metadata_fails_closed_without_withdrawal(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            events,archive,error,markers=self.exercise(
                root,failure='metadata_delayed',capture_error=True,capture_state=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertEqual(str(error),
                'Migration authorization handoff was interrupted before launch; marker metadata '
                'could not be verified; preserve the archive and inspect the migration run')
            self.assertNotIn(str(root),str(error))
            self.assertNotIn('synthetic',str(error))
            self.assertNotIn('launch',events)
            self.assertIn('Publish one-use migration authorization',events)
            self.assertEqual(events.count('Withdraw unpublished migration authorization'),0)
            self.assertEqual(events.count('Inspect unpublished migration authorization'),2)
            self.assertEqual(events.count(
                'Inspect unpublished migration authorization metadata'),1)
            self.assertEqual(markers,{'pending':False,'ready':True,'consumed':False})
            run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
            self.assertEqual(len(run_dirs),1)
            run=run_dirs[0]
            ready_bytes=(run/'receipt.ready').read_bytes()
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            retry_events,retry_archive,_,retry_markers=self.exercise(
                root,archive_name='retry-archive',capture_error=True,capture_state=True)
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)
            self.assertEqual(retry_events.count('launch'),1)
            self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
            self.assertTrue(retry_archive.is_dir())
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertFalse((run/'receipt.pending').exists())
            self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_brief_metadata_unavailability_after_failed_withdrawal_blocks_retry_mutation(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            events,archive,error,markers=self.exercise(
                root,failure='metadata_unavailable_once_after_failed_withdrawal',
                capture_error=True,capture_state=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertEqual(str(error),
                'Migration authorization handoff was interrupted before launch; marker metadata '
                'could not be verified; preserve the archive and inspect the migration run')
            self.assertNotIn(str(root),str(error))
            self.assertNotIn('synthetic',str(error))
            self.assertNotIn('launch',events)
            self.assertIn('Publish one-use migration authorization',events)
            self.assertEqual(events.count('Withdraw unpublished migration authorization'),1)
            self.assertEqual(events.count('Inspect unpublished migration authorization'),4)
            self.assertEqual(events.count(
                'Inspect unpublished migration authorization metadata'),2)
            self.assertEqual(markers,{'pending':False,'ready':True,'consumed':False})
            run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
            self.assertEqual(len(run_dirs),1)
            run=run_dirs[0]
            ready_bytes=(run/'receipt.ready').read_bytes()
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            retry_events,retry_archive,_,retry_markers=self.exercise(
                root,archive_name='retry-archive',capture_error=True,capture_state=True)
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)
            self.assertEqual(retry_events.count('launch'),1)
            self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
            self.assertTrue(retry_archive.is_dir())
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertFalse((run/'receipt.pending').exists())
            self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_metadata_interruption_during_recovery_reports_bounded_refusal_without_mutation(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            events,archive,error,markers=self.exercise(
                root,failure='metadata_interrupted',capture_error=True,capture_state=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertEqual(str(error),
                'Migration authorization handoff was interrupted before launch; marker metadata '
                'could not be verified; preserve the archive and inspect the migration run')
            self.assertNotIn(str(root),str(error))
            self.assertNotIn('synthetic',str(error))
            self.assertNotIn('launch',events)
            self.assertIn('Publish one-use migration authorization',events)
            self.assertEqual(events.count('Withdraw unpublished migration authorization'),0)
            self.assertEqual(events.count('Inspect unpublished migration authorization'),2)
            self.assertEqual(events.count(
                'Inspect unpublished migration authorization metadata'),1)
            self.assertEqual(markers,{'pending':False,'ready':True,'consumed':False})
            run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
            self.assertEqual(len(run_dirs),1)
            run=run_dirs[0]
            ready_bytes=(run/'receipt.ready').read_bytes()
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            retry_events,retry_archive,_,retry_markers=self.exercise(
                root,archive_name='retry-archive',capture_error=True,capture_state=True)
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)
            self.assertEqual(retry_events.count('launch'),1)
            self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
            self.assertTrue(retry_archive.is_dir())
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertFalse((run/'receipt.pending').exists())
            self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_withdrawal_interruption_reads_back_state_without_retrying_mutation(self):
        from cli import guarded_migration as host
        cases=(
            ('withdraw_interrupted_ready',
             'Migration authorization handoff was interrupted before launch; authorization remains '
             'in ready (published) state; preserve the archive and inspect the migration run',
             {'pending':False,'ready':True,'consumed':False},'receipt.ready'),
            ('withdraw_interrupted_pending',
             'Migration authorization handoff was interrupted before launch; authorization is in '
             'pending (withdrawn) state; preserve the archive and inspect the migration run',
             {'pending':True,'ready':False,'consumed':False},'receipt.pending'),
            ('withdraw_interrupted_consumed',
             'Migration authorization handoff was interrupted before launch; authorization receipt '
             'marker is in consumed state; preserve the archive and inspect the migration run',
             {'pending':False,'ready':False,'consumed':True},'receipt.consumed'),
            ('withdraw_interrupted_unsafe',
             'Migration authorization handoff was interrupted before launch; migration marker '
             'ownership or type is unsafe; preserve the archive and inspect the migration run',
             {'pending':False,'ready':True,'consumed':False},'receipt.ready'),
        )
        for failure,message,expected_markers,marker_file in cases:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                events,archive,error,markers=self.exercise(
                    root,failure=failure,capture_error=True,capture_state=True)
                self.assertIsInstance(error,host.guard.MigrationRefused)
                self.assertEqual(str(error),message)
                self.assertNotIn(str(root),str(error))
                self.assertNotIn('synthetic',str(error))
                self.assertNotIn('launch',events)
                self.assertIn('Publish one-use migration authorization',events)
                self.assertEqual(events.count('Withdraw unpublished migration authorization'),1)
                self.assertEqual(events.count('Inspect unpublished migration authorization'),3)
                self.assertEqual(events.count(
                    'Inspect unpublished migration authorization metadata'),2)
                self.assertEqual(markers,expected_markers)
                run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
                self.assertEqual(len(run_dirs),1)
                run=run_dirs[0]
                for name in ('receipt.pending','receipt.ready','receipt.consumed'):
                    self.assertEqual((run/name).exists(),name==marker_file)
                marker_bytes=(run/marker_file).read_bytes()
                before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in archive.rglob('*') if path.is_file()}
                retry_events,retry_archive,_,retry_markers=self.exercise(
                    root,archive_name='retry-archive',capture_error=True,capture_state=True)
                after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in archive.rglob('*') if path.is_file()}
                self.assertEqual(before,after)
                self.assertEqual(retry_events.count('launch'),1)
                self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
                self.assertTrue(retry_archive.is_dir())
                for name in ('receipt.pending','receipt.ready','receipt.consumed'):
                    self.assertEqual((run/name).exists(),name==marker_file)
                self.assertEqual((run/marker_file).read_bytes(),marker_bytes)
                self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_unsafe_marker_change_after_failed_withdrawal_is_not_retried(self):
        from cli import guarded_migration as host
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            events,archive,error,markers=self.exercise(
                root,failure='withdraw_fails_then_marker_unsafe',
                capture_error=True,capture_state=True)
            self.assertIsInstance(error,host.guard.MigrationRefused)
            self.assertEqual(str(error),
                'Migration authorization handoff was interrupted before launch; migration marker '
                'ownership or type is unsafe; preserve the archive and inspect the migration run')
            self.assertNotIn(str(root),str(error))
            self.assertNotIn('synthetic',str(error))
            self.assertNotIn('launch',events)
            self.assertIn('Publish one-use migration authorization',events)
            self.assertEqual(events.count('Withdraw unpublished migration authorization'),1)
            self.assertEqual(events.count('Inspect unpublished migration authorization'),4)
            self.assertEqual(events.count(
                'Inspect unpublished migration authorization metadata'),2)
            self.assertEqual(markers,{'pending':False,'ready':True,'consumed':False})
            run_dirs=[path for path in (root/'volume').iterdir() if path.is_dir()]
            self.assertEqual(len(run_dirs),1)
            run=run_dirs[0]
            ready_bytes=(run/'receipt.ready').read_bytes()
            before={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in archive.rglob('*') if path.is_file()}
            retry_events,retry_archive,_,retry_markers=self.exercise(
                root,archive_name='retry-archive',capture_error=True,capture_state=True)
            after={path.relative_to(archive).as_posix():hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in archive.rglob('*') if path.is_file()}
            self.assertEqual(before,after)
            self.assertEqual(retry_events.count('launch'),1)
            self.assertEqual(retry_markers,{'pending':False,'ready':True,'consumed':False})
            self.assertTrue(retry_archive.is_dir())
            self.assertEqual((run/'receipt.ready').read_bytes(),ready_bytes)
            self.assertFalse((run/'receipt.pending').exists())
            self.assertEqual(list(root.glob('.migration-snapshot-*')),[])

    def test_backup_native_verification_publish_then_launch_and_archive_retained(self):
        with tempfile.TemporaryDirectory() as directory:
            events,archive=self.exercise(Path(directory))
            self.assertLess(events.index('backup'),events.index('Validate native migration dump'))
            self.assertLess(events.index('Verify staged migration dump'),events.index('Publish one-use migration authorization'))
            self.assertLess(events.index('Publish one-use migration authorization'),events.index('launch'))
            self.assertTrue((archive/'database.dump').is_file())


class GuardedMigrationMetadataIntegrityTests(unittest.TestCase):
    """Ambiguous Docker/database metadata must never authorize a guarded migration."""
    def _service_outputs(self, overrides):
        from cli import guarded_migration as host
        values = {
            'labels': json.dumps({'com.docker.compose.service': 'migrate'}).encode(),
            'mounts': json.dumps([{
                'Type': 'volume',
                'Name': 'synthetic_migration_backups',
                'Destination': host.VOLUME_PATH,
            }]).encode(),
            'volume_labels': json.dumps({
                'com.docker.compose.project': 'synthetic',
                'com.docker.compose.volume': 'migration-backups',
            }).encode(),
            'image': b'sha256:' + b'a' * 64,
        }
        values.update(overrides)
        order = iter(('labels', 'mounts', 'volume_labels', 'image'))
        return values, lambda command, **kwargs: values[next(order)]

    def test_duplicate_docker_inspection_keys_are_refused(self):
        from cli import guarded_migration as host
        cases = {
            'service_label': {
                'labels': ('{"com.docker.compose.service":"other",'
                           '"com.docker.compose.service":"migrate"}').encode(),
            },
            'mount_destination': {
                'mounts': ('[{"Type":"volume","Destination":"/other",'
                           '"Destination":"' + host.VOLUME_PATH + '",'
                           '"Name":"synthetic_migration_backups"}]').encode(),
            },
            'volume_owner': {
                'volume_labels': ('{"com.docker.compose.project":"other",'
                                  '"com.docker.compose.project":"synthetic",'
                                  '"com.docker.compose.volume":"migration-backups"}').encode(),
            },
        }
        for name, overrides in cases.items():
            with self.subTest(name=name):
                values, run = self._service_outputs(overrides)
                with patch.object(host.backup, '_container', return_value='synthetic-container'), \
                        patch.object(host.backup, '_run', side_effect=run):
                    with self.assertRaisesRegex(host.guard.MigrationRefused, 'ambiguous'):
                        host.inspect_service('synthetic', 'migrate', {})

    def test_duplicate_database_identity_and_anchor_keys_are_refused(self):
        from cli import guarded_migration as host
        pg = {'container': 'f' * 64, 'image': 'sha256:' + 'a' * 64,
              'volumes': {'migration-backups': 'synthetic_migration_backups',
                          'database': 'synthetic_database'}}
        valid_identity = '{"system_identifier":"123","database":"mjobs_test","database_oid":42}'
        valid_heads = '["old"]'
        valid_rows = ('[{"id":"workspace","operation_mode":"PERSONAL",'
                      '"bound_at":"2026-10-17T00:00:00Z"}]')
        cases = {
            'identity': (
                '{"system_identifier":"123","database":"other",'
                '"database":"mjobs_test","database_oid":42}',
                valid_heads, valid_rows),
            'anchor': (
                valid_identity, valid_heads,
                '[{"id":"workspace","operation_mode":"FIXTURE",'
                '"operation_mode":"PERSONAL","bound_at":"2026-10-17T00:00:00Z"}]'),
        }
        for name, outputs in cases.items():
            with self.subTest(name=name), \
                    patch.object(host, 'inspect_service', return_value=pg), \
                    patch.object(host.backup, '_sql', side_effect=list(outputs)):
                with self.assertRaisesRegex(host.guard.MigrationRefused, 'ambiguous'):
                    host._state('synthetic', {})

    def test_duplicate_windows_acl_metadata_keys_are_refused(self):
        from cli import migration_precondition as guard
        cases = {
            'owner': ('{"user":"S-1-5-21-synthetic","rows":[{"owner":"S-1-5-18",'
                      '"owner":"S-1-5-21-synthetic","rules":[]}]}'),
            'allow': ('{"user":"S-1-5-21-synthetic","rows":[{"owner":"S-1-5-21-synthetic",'
                      '"rules":[{"sid":"S-1-5-21-other","allow":true,"allow":false,'
                      '"rights":1,"inherited":false,"inheritance":0,"propagation":0}]}]}'),
        }
        for name, raw in cases.items():
            with self.subTest(name=name), patch.object(
                    guard.subprocess, 'run',
                    return_value=MagicMock(stdout=raw.encode())):
                with self.assertRaises(guard.MigrationRefused):
                    guard._check_windows_parent(Path('synthetic'))


if __name__=='__main__': unittest.main()
