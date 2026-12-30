"""In-memory Docker daemon with real local deployment journal. Never contact ECS."""
import copy
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import uuid
from scripts import recognition_gate as gate
from scripts import upgrade_ecs as u


class Upgrade(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.volume=root/'data'
        self.volume.mkdir()
        self.backup=root/'backup'
        self.old={'Id':'old','Name':'/ikarao-agent','State':{'Running':True},
                  'Config':{'Env':['CRON_SHARED_SECRET=synthetic','MAIL_SYNC_ENABLED=false'],'Cmd':['work']},
                  'HostConfig':{'RestartPolicy':{'Name':'always'},'NetworkMode':'bridge','PortBindings':{}},
                  'Mounts':[{'Source':str(self.volume),'Destination':'/app/.data','Type':'bind','RW':True}]}
        self.rows={'old':self.old}
        self.fail=None
        self.unready=False
        self.commands=[]
        self.candidate='sha256:'+'1'*64
        self.probe_output='RECOGNITION_OK 1.8.0'
        self.draft_probe_output='DRAFT_RUNTIME_OK policies=5 kb_ready=43 synthetic_provider_calls=1'
        self.created_image=self.candidate
        for mock in [patch.object(u,'CURRENT',root/'current'),patch.object(u,'docker',self.docker),
                     patch.object(u,'protected_https'),patch.object(u,'probe',self.probe),
                     patch.object(u.time,'sleep'),patch.object(u.subprocess,'run',self.run_local),
                     patch.object(u.shutil,'disk_usage',return_value=SimpleNamespace(free=20*1024**3)),
                     patch.object(sys,'argv',['upgrade','--domain','fake.invalid','--image','fake','--backup-dir',str(self.backup)])]:
            mock.start()
            self.addCleanup(mock.stop)

    def run_local(self,cmd,**kwargs):
        if cmd[:2]==['docker','run'] and 'IKARAO_ISOLATED_GATE=1' in cmd:
            self.assertEqual(cmd[cmd.index('--network')+1],'none')
            self.assertIn('--read-only',cmd)
            self.assertNotIn('--env-file',cmd)
            self.assertNotIn('--mount',cmd)
            self.assertIn(self.candidate,cmd)
            self.assertIn('customer-profile',kwargs['input'])
            return SimpleNamespace(stdout=self.probe_output,returncode=0)
        if cmd[:3] == ['docker', 'run', '--name'] and cmd[3].startswith('ikarao-upgrade-product-import-'):
            return SimpleNamespace(returncode=0, stdout=self.product_receipt, stderr='')
        if cmd[0]=='tar' and '-czf' in cmd:(self.backup/'private-data.tar.gz').write_bytes(b'synthetic')
        return SimpleNamespace(returncode=0,stdout='',stderr='')

    def probe(self,path):
        if path=='healthz':return {'status':'ok','version':'1.7.11' if self.old['State']['Running'] else '1.8.0'}
        return {'status':'ready','checks':{k:not(self.unready and k=='queue') for k in ('worker','queue','databases','disk','sync')}}

    def docker(self,op,*args,**kwargs):
        self.commands.append(op)
        def lookup(name):
            return next(r for r in self.rows.values() if name in (r['Id'],r['Name'].lstrip('/')))
        value=''
        if op=='ps':value=' '.join(k for k,r in self.rows.items() if args[0]=='-aq' or r['State']['Running'])
        elif op=='image':value=self.candidate
        elif op=='run' and args[-2:]==('-m','scripts.draft_runtime_gate'):
            self.assertIn(self.candidate,args)
            self.assertEqual(args[args.index('--network')+1],'none')
            self.assertIn('--read-only',args)
            self.assertNotIn('--mount',args)
            self.assertNotIn('--env-file',args)
            value=self.draft_probe_output
        elif op=='inspect':value=json.dumps([lookup(a) for a in args])
        elif op=='stop':lookup(args[-1])['State']['Running']=False
        elif op=='start':lookup(args[-1])['State']['Running']=True
        elif op=='rename':lookup(args[0])['Name']='/'+args[1]
        elif op=='update':lookup(args[-1])['HostConfig']['RestartPolicy']['Name']=args[0].split('=')[1]
        elif op=='create':
            new=copy.deepcopy(self.old)
            new.update(Id='new',Name='/ikarao-agent',Image=self.created_image)
            new['Config']['Labels']=dict([args[args.index('--label')+1].split('=')])
            self.rows['new']=new
            value='new'
        elif op=='rm':self.rows.pop(args[0])
        else:raise AssertionError(op)
        if self.fail==op:
            self.fail=None
            raise subprocess.TimeoutExpired('simulated lost acknowledgement',1)
        return SimpleNamespace(stdout=value)

    def check_restore(self):
        self.assertEqual(list(self.rows),['old'])
        self.assertTrue(self.old['State']['Running'])
        self.assertEqual(self.old['Name'],'/ikarao-agent')
        self.assertEqual(u.policy(self.old),'always')
        self.assertEqual(json.loads((self.backup/'upgrade.json').read_text())['phase'],'rolled_back')

    def lost(self,op):
        self.fail=op
        with self.assertRaises(subprocess.TimeoutExpired):u.upgrade()
        self.check_restore()

    def test_missing_gate_receipt_keeps_live_writer_and_skips_backup(self):
        self.probe_output='PASS about'
        with self.assertRaisesRegex(RuntimeError,'recognition gate'):
            u.upgrade()
        self.assertNotIn('stop',self.commands)
        self.assertFalse(self.backup.exists())
        self.assertTrue(self.old['State']['Running'])

    def test_missing_draft_gate_receipt_keeps_live_writer_and_skips_backup(self):
        self.draft_probe_output='no draft'
        with self.assertRaisesRegex(RuntimeError,'Draft runtime smoke gate'):
            u.upgrade()
        self.assertNotIn('stop',self.commands)
        self.assertFalse(self.backup.exists())
        self.assertTrue(self.old['State']['Running'])

    def test_different_image_cannot_start_after_verification(self):
        self.created_image='sha256:'+'2'*64
        with self.assertRaisesRegex(RuntimeError,'image changed'):
            u.upgrade()
        self.check_restore()

    def test_lost_stop(self):self.lost('stop')
    def test_lost_rename(self):self.lost('rename')
    def test_lost_create(self):self.lost('create')
    def test_lost_start(self):self.lost('start')

    def test_health_ok_queue_not_ready(self):
        self.unready=True
        with self.assertRaises(RuntimeError):u.upgrade()
        self.check_restore()

    def test_verified_and_recover_twice(self):
        u.upgrade()
        self.assertEqual(json.loads(u.CURRENT.read_text())['version'],'1.8.0')
        self.assertIn('MAIL_SYNC_ENABLED=false',(self.backup/'runtime.env').read_text())
        self.assertNotIn('synthetic',(self.backup/'upgrade.json').read_text())
        u.restore(self.backup)
        u.restore(self.backup)
        self.check_restore()

    def test_never_remove_other_container(self):
        u.upgrade()
        self.rows['new']['Config']['Labels']={}
        with self.assertRaises(RuntimeError):u.restore(self.backup)
        self.assertNotIn('rm',self.commands)
        self.assertFalse(self.old['State']['Running'])

    def test_extra_writer_stops_switch(self):
        self.rows['alien']=dict(self.old,Id='alien',Name='/other')
        with self.assertRaises(RuntimeError):u.upgrade()
        self.assertNotIn('stop',self.commands)

    def test_inflight_blocks_upgrade(self):
        db=sqlite3.connect(self.volume/'operations.db')
        with db:
            db.execute('CREATE TABLE operations(kind,data)')
            db.execute("INSERT INTO operations VALUES ('human_send',?)",(json.dumps({'state':'sending','updated_at':time.time()}),))
        db.close()
        with self.assertRaises(RuntimeError):u.upgrade()
        self.assertNotIn('stop',self.commands)

    def configure_paddle(self):
        env = {'PADDLE_LOCAL_PYTHON': '/ocr/bin/python', 'PADDLE_LOCAL_MODELS': '/models',
               'PADDLE_LOCAL_PAIR': '1'}
        self.old['Config']['Env'].extend(f'{k}={v}' for k, v in env.items())
        self.old['Mounts'].extend([
            dict(Type='bind', Source='/runtime', Destination='/ocr', RW=False),
            dict(Type='volume', Name='weights', Destination='/models', RW=False),
            dict(Type='bind', Source='/other', Destination='/unrelated', RW=False),
        ])
        return env

    def gate_command(self):
        # Capture the isolated probe separately from helpers that need runtime.env.
        commands = []

        def run(cmd, **kwargs):
            if 'IKARAO_ISOLATED_GATE=1' in cmd:
                commands.append(cmd)
                return SimpleNamespace(stdout=self.probe_output, returncode=0)
            return self.run_local(cmd, **kwargs)

        with patch.object(u.subprocess, 'run', run):
            u.upgrade()
        self.assertEqual(len(commands), 1)
        return commands[0]

    def test_gate_forwards_only_readonly_paddle_mounts_and_selected_env(self):
        env = self.configure_paddle()
        old_env = dict(entry.split('=', 1) for entry in self.old['Config']['Env'])
        selected, mounts = u.paddle_gate_config(old_env, self.old['Mounts'])
        self.assertEqual(selected, env)
        self.assertCountEqual(mounts, self.old['Mounts'][1:3])
        cmd = self.gate_command()
        self.assertNotIn('--env-file', cmd)
        self.assertCountEqual([cmd[i+1] for i, arg in enumerate(cmd) if arg == '-e'],
                              ['IKARAO_ISOLATED_GATE=1', 'GATE_VERSION=1.8.0',
                               *(f'{k}={v}' for k, v in env.items())])
        self.assertCountEqual([cmd[i+1] for i, arg in enumerate(cmd) if arg == '--mount'], [
            'type=bind,source=/runtime,target=/ocr,readonly',
            'type=volume,source=weights,target=/models,readonly',
        ])

    def test_gate_rejects_nested_writable_paddle_mount_before_stop(self):
        self.configure_paddle()
        self.old['Mounts'].append(dict(Type='bind', Source='/writable', Destination='/ocr/bin', RW=True))
        with patch.object(u, 'verify_recognition') as verify:
            with self.assertRaisesRegex(RuntimeError, 'backed by a writable mount'):
                u.upgrade()
            verify.assert_not_called()
        self.assertNotIn('stop', self.commands)

    def test_gate_rejects_even_readonly_data_mounts_covering_paddle(self):
        data = dict(self.old['Mounts'][0], RW=False)
        env = {'PADDLE_LOCAL_PYTHON': '/app/.data/python', 'PADDLE_LOCAL_MODELS': '/app/.data/models'}
        for dest in ('/app/.data', '/app/.data/models'):
            with self.subTest(dest=dest), self.assertRaisesRegex(
                    RuntimeError, r'PaddleOCR mount cannot reside inside /app/\.data'):
                u.paddle_gate_config(env, [dict(data, Destination=dest)])
        # Also check the command builder's independent filter.
        u.verify_recognition('fake', '1.8.0', paddle_env=env, paddle_mounts=[data, *self.old['Mounts']])

    def test_missing_paddle_does_not_implicitly_disable_gate(self):
        self.assertNotIn('GATE_REQUIRE_PADDLE=0', self.gate_command())

    def test_allow_no_paddle_forwarded_for_unconfigured_service(self):
        sys.argv.append('--allow-no-paddle')
        cmd = self.gate_command()
        self.assertEqual(cmd.count('GATE_REQUIRE_PADDLE=0'), 1)
        self.assertEqual(cmd[cmd.index('GATE_REQUIRE_PADDLE=0') - 1], '-e')

    def test_allow_no_paddle_rejected_for_configured_service(self):
        self.configure_paddle()
        sys.argv.append('--allow-no-paddle')
        with patch.object(u, 'verify_recognition') as verify:
            with self.assertRaisesRegex(RuntimeError, '--allow-no-paddle'):
                u.upgrade()
            verify.assert_not_called()
        self.assertNotIn('stop', self.commands)

    def test_helper_timeout_removes_exact_named_container(self):
        timeout = subprocess.TimeoutExpired('docker run', 60)
        with patch.object(u.subprocess, 'run', side_effect=[timeout, None]) as run:
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                u.run_release_helper(self.candidate, [], self.backup / 'runtime.env',
                                     'release', 'queue-recovery', 'pass', 60)
        self.assertIs(raised.exception, timeout)
        launch, cleanup = run.call_args_list
        cmd = launch.args[0]
        self.assertIn('ikarao.upgrade=release', cmd)
        self.assertIn('ikarao.upgrade.role=helper', cmd)
        self.assertEqual(cleanup.args[0], ['docker', 'rm', '-f', cmd[cmd.index('--name') + 1]])

    def prepare_restore(self, phase, running=False):
        self.backup.mkdir(exist_ok=True)
        state = dict(phase=phase, original='old', name='ikarao-agent', previous='previous',
                     original_version='1.7.11', policy='always', release='current', root=str(self.volume.resolve()))
        u.atomic_json(self.backup / 'upgrade.json', state)
        self.old['State']['Running'] = running
        if not running:
            self.old['Name'] = '/previous'
            self.old['HostConfig']['RestartPolicy']['Name'] = 'no'

    def test_restore_sweeps_only_matching_helper_before_writer_check(self):
        self.prepare_restore('renamed')
        for name, release, role in [('leaked', 'current', 'helper'), ('other', 'different', 'helper'),
                                    ('peer', 'current', 'worker')]:
            labels = {'ikarao.upgrade': release, 'ikarao.upgrade.role': role}
            self.rows[name] = dict(Id=name, Name='/'+name, Config={'Labels': labels},
                                   State={'Running': True}, Mounts=self.old['Mounts'] if name == 'leaked' else [])
        writers = u.writers

        def check_writers(root, expected=None):
            self.assertNotIn('leaked', self.rows)
            writers(root, expected)

        with patch.object(u, 'writers', side_effect=check_writers) as checks, \
                patch.object(u, 'docker', wraps=self.docker) as docker:
            u.restore(self.backup)
        self.assertEqual(checks.call_args_list[0].args, ([self.volume.resolve()], None))
        self.assertEqual([(c.args[0], c.args[-1]) for c in docker.call_args_list
                          if c.args[0] in ('stop', 'rm', 'start')],
                         [('stop', 'leaked'), ('rm', 'leaked'), ('start', 'old')])
        for name in ('other', 'peer'):
            self.assertTrue(self.rows.pop(name)['State']['Running'])
        self.check_restore()

    def request_product_import(self):
        source = self.volume.parent / 'source.xlsx'
        source.write_bytes(b'synthetic workbook')
        expected_sha = hashlib.sha256(source.read_bytes()).hexdigest()
        self.product_receipt = json.dumps({'source_sha': expected_sha})
        sys.argv.extend(['--product-source', str(source), '--product-sha256', expected_sha])

    def test_product_files_snapshot_rejects_regular_file_before_import(self):
        self.request_product_import()
        target = self.volume / 'product-files'
        target.write_bytes(b'original')
        with patch.object(u, 'run_release_helper') as helper:
            with self.assertRaisesRegex(RuntimeError, 'Expected directory for offline migration snapshot'):
                u.upgrade()
            helper.assert_not_called()
        self.assertEqual(target.read_bytes(), b'original')
        self.check_restore()

    def check_failed_migration(self, fail_step, existing):
        databases = {'product-import': 'product-knowledge.db', 'customer-repair': 'workbench-features.db'}
        if fail_step == 'product-import' or not existing:
            self.request_product_import()
        if fail_step == 'customer-repair':
            sys.argv.append('--repair-customer-records')
        for filename in existing:
            db = sqlite3.connect(self.volume / filename)
            db.execute('CREATE TABLE original (id INTEGER)')
            db.close()
            (self.volume / (filename + '-shm')).write_bytes(b'original shm')

        def files():
            return {p.name: p.read_bytes() for p in self.volume.glob('*.db*')}

        before = files()
        steps = []

        def migrate(image, mounts, env_file, release, step, program, **kwargs):
            self.assertFalse(self.old['State']['Running'])
            steps.append(step)
            for suffix in ('', '-wal', '-shm'):
                (self.volume / (databases[step] + suffix)).write_bytes(b'mutated')
            stdout = self.product_receipt if step == 'product-import' and step != fail_step else ''
            return SimpleNamespace(returncode=int(step == fail_step), stdout=stdout, stderr='')

        def check_before_start(op, *args, **kwargs):
            if op == 'start' and args[-1] == 'old':
                self.assertEqual(files(), before)
            return self.docker(op, *args, **kwargs)

        error = 'Private product import' if fail_step == 'product-import' else 'Customer record repair'
        with patch.object(u, 'run_release_helper', migrate), patch.object(u, 'docker', check_before_start):
            with self.assertRaisesRegex(RuntimeError, error):
                u.upgrade()
        self.assertEqual(steps, [fail_step] if existing else list(databases))
        self.assertEqual(files(), before)
        self.check_restore()

    def test_failed_product_import_restores_prior_files_before_restart(self):
        self.check_failed_migration('product-import', ['product-knowledge.db'])

    def test_failed_customer_repair_restores_prior_files_before_restart(self):
        self.check_failed_migration('customer-repair', ['workbench-features.db'])

    def test_failed_repair_removes_new_databases_including_successful_import(self):
        self.check_failed_migration('customer-repair', [])

    def test_restore_preserves_live_changes_after_start_or_with_running_original(self):
        db = self.volume / 'product-knowledge.db'
        wal = self.volume / 'product-knowledge.db-wal'
        self.backup.mkdir()
        db.write_bytes(b'pre-migration')
        u.snapshot_offline_targets(self.backup, [db])
        for phase, running in [('starting', False), ('started', False), ('verified', False),
                               ('backed_up', True)]:
            with self.subTest(phase=phase, running=running):
                self.prepare_restore(phase, running)
                db.write_bytes(b'live changes')
                wal.write_bytes(b'live wal')
                u.restore(self.backup)
                self.assertEqual(db.read_bytes(), b'live changes')
                self.assertEqual(wal.read_bytes(), b'live wal')
                self.check_restore()

    def test_migration_programs_reject_auto_drafting_mismatch_before_writes(self):
        self.request_product_import()
        sys.argv.extend(['--repair-customer-records', '--expected-auto-drafting', 'enabled'])
        with patch.object(u, 'run_release_helper', wraps=u.run_release_helper) as helper:
            u.upgrade()
        programs = {c.args[4]: c.args[5] for c in helper.call_args_list}
        for step in ('product-import', 'customer-repair'):
            with self.subTest(step=step):
                main = Mock()
                main.get_operations.return_value.auto_scan.return_value = {'enabled': False}
                product, customers = Mock(), Mock()
                with patch.dict(sys.modules, {'app.main': main, 'app.product_knowledge': product,
                                              'app.customer_profiles': customers}):
                    with self.assertRaisesRegex(RuntimeError, 'Automatic drafting differs'):
                        exec(programs[step], {})
                main.get_operations.return_value.auto_scan.assert_called_once()
                product.store.assert_not_called()
                customers.store.assert_not_called()
                customers.migrate_tick.assert_not_called()

    def test_queue_recovery_uses_settings_default_when_path_omitted(self):
        from app.config import Settings
        from app.operations import OperationsStore

        with patch.object(u, 'run_release_helper', return_value=SimpleNamespace(returncode=0, stdout='')) as helper:
            u.upgrade()
        self.assertEqual(helper.call_args.args[4], 'queue-recovery')
        program = helper.call_args.args[5]
        with patch.dict(u.os.environ, {}, clear=True), patch('dotenv.load_dotenv'), \
                patch('app.config.PROJECT_ROOT', self.volume.parent), \
                patch.object(Settings, 'from_env', wraps=Settings.from_env) as load, \
                patch('app.operations.OperationsStore', wraps=OperationsStore) as store:
            path = str(self.volume.parent / '.data' / 'operations.db')
            ops = OperationsStore('sqlite', path)
            self.addCleanup(ops.close)
            ops.enqueue('synthetic', {})
            self.assertIsNotNone(ops.claim('old-worker', 3))
            exec(program, {})
            load.assert_called_once_with()
            store.assert_called_once_with('sqlite', path)
            self.assertEqual(ops.jobs()[0]['status'], 'queued')

    def test_invalid_operations_paths_fail_before_stop(self):
        # A non-.db name keeps the generic verify_idle scan from masking the path guard.
        (self.volume / 'linked').symlink_to(self.volume / 'operations.db')
        for path, error in [('/unmapped/operations.db', 'writable persistent mount'),
                            ('/app/.data/linked', 'non-symlink')]:
            with self.subTest(path=path):
                env = self.old['Config']['Env']
                with patch.dict(self.old['Config'], Env=env + ['OPERATIONS_DB_PATH=' + path]):
                    with self.assertRaisesRegex(RuntimeError, 'OPERATIONS_DB_PATH.*' + error):
                        u.upgrade()
                self.assertNotIn('stop', self.commands)
                self.assertTrue(self.old['State']['Running'])

    def test_2b_1_second_restore_preserves_post_rollback_writes(self):
        self.prepare_restore('renamed')
        db = self.volume / 'operations.db'
        db.write_bytes(b'original')
        u.snapshot_offline_targets(self.backup, [db])
        manifest = self.backup / 'pre-migration' / 'manifest.json'
        recorded = manifest.read_bytes()
        db.write_bytes(b'migrated')

        u.restore(self.backup)
        self.check_restore()
        self.assertEqual(db.read_bytes(), b'original')
        self.assertFalse(manifest.exists())
        self.assertEqual(manifest.with_name('manifest.applied.json').read_bytes(), recorded)

        db.write_bytes(b'new work after rollback')
        self.old['State']['Running'] = False  # A running writer alone would prevent replay.
        u.restore(self.backup)
        self.assertEqual(db.read_bytes(), b'new work after rollback')
        self.check_restore()

    def test_2b_2_separate_operations_writer_blocks_upgrade_and_restore(self):
        ops = self.volume.parent / 'ops'
        ops.mkdir()
        mount = dict(Type='bind', Source=str(ops), Destination='/queue', RW=True)
        self.old['Mounts'].append(mount)
        self.old['Config']['Env'].append('OPERATIONS_DB_PATH=/queue/operations.db')
        peer = dict(Id='peer', Name='/peer', State={'Running': True}, Config={},
                    Mounts=[dict(mount, Destination='/other')])
        self.rows['peer'] = peer
        with self.assertRaisesRegex(RuntimeError, 'Unexpected data volume writer'):
            u.upgrade()
        self.assertNotIn('stop', self.commands)

        del self.rows['peer']
        u.upgrade()
        self.rows['peer'] = peer
        with self.assertRaisesRegex(RuntimeError, 'Unexpected data volume writer'):
            u.restore(self.backup)
        self.assertFalse(self.old['State']['Running'])
        self.assertTrue(peer['State']['Running'])
        del self.rows['peer']
        u.restore(self.backup)
        self.check_restore()

    def test_2b_3_symlink_parent_rejected_before_stop_snapshot_and_rollback(self):
        parent = self.volume / 'queue'
        parent.mkdir()
        db = parent / 'operations.db'
        db.write_bytes(b'original')
        self.backup.mkdir()
        u.snapshot_offline_targets(self.backup, [(db, self.volume)])
        # Swap the parent after snapshot, keeping the resolved path inside the mount.
        real = self.volume / 'real'
        parent.rename(real)
        parent.symlink_to(real, target_is_directory=True)
        db.write_bytes(b'protected')
        self.old['Config']['Env'].append('OPERATIONS_DB_PATH=/app/.data/queue/operations.db')
        with self.assertRaisesRegex(RuntimeError, 'symlink inside persistent mount'):
            u.upgrade()
        self.assertNotIn('stop', self.commands)
        with self.assertRaisesRegex(RuntimeError, 'symlink inside persistent mount'):
            u.snapshot_offline_targets(self.backup, [(parent / 'another.db', self.volume)])
        with self.assertRaisesRegex(RuntimeError, 'symlink inside persistent mount'):
            u.rollback_offline_migrations(self.backup)
        self.assertEqual((real / db.name).read_bytes(), b'protected')

    def test_2b_4_readonly_paddle_cannot_expose_production_data(self):
        env = self.configure_paddle()
        mounts = self.old['Mounts']
        for source in (self.volume, self.volume.parent, self.volume / 'models'):
            with self.subTest(source=source), patch.dict(mounts[1], Source=str(source)):
                with self.assertRaisesRegex(RuntimeError, 'overlaps a writable production data path'):
                    u.paddle_gate_config(env, mounts)
        with patch.dict(mounts[1], Destination='/app/.data/ocr'):
            env['PADDLE_LOCAL_PYTHON'] = '/app/.data/ocr/bin/python'
            with self.assertRaisesRegex(RuntimeError, r'cannot reside inside /app/\.data'):
                u.paddle_gate_config(env, mounts)

    def test_2b_5_failed_queue_recovery_restores_operations_db(self):
        db = self.volume / 'operations.db'
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('CREATE TABLE jobs (status TEXT)')
            conn.execute("INSERT INTO jobs VALUES ('running')")

        def recover(image, mounts, env_file, release, step, program, **kwargs):
            self.assertEqual(step, 'queue-recovery')
            self.assertFalse(self.old['State']['Running'])
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("UPDATE jobs SET status='queued'")
            return SimpleNamespace(returncode=1, stdout='', stderr='')

        with patch.object(u, 'run_release_helper', recover):
            with self.assertRaisesRegex(RuntimeError, 'Queue recovery failed'):
                u.upgrade()
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute('SELECT status FROM jobs').fetchall(), [('running',)])
        self.check_restore()

    def test_2b_6_failed_repair_removes_only_new_product_files(self):
        self.request_product_import()
        sys.argv.append('--repair-customer-records')
        folder = self.volume / 'product-files'
        folder.mkdir()
        existing = folder / uuid.uuid4().hex
        existing.write_bytes(b'previous source')
        added = folder / uuid.uuid4().hex

        def migrate(image, mounts, env_file, release, step, program, **kwargs):
            if step == 'product-import':
                added.write_bytes(b'imported source')
                return SimpleNamespace(returncode=0, stdout=self.product_receipt, stderr='')
            self.assertEqual(step, 'customer-repair')
            self.assertTrue(added.is_file())
            return SimpleNamespace(returncode=1, stdout='', stderr='')

        with patch.object(u, 'run_release_helper', migrate):
            with self.assertRaisesRegex(RuntimeError, 'Customer record repair failed'):
                u.upgrade()
        self.assertEqual(list(folder.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b'previous source')
        self.check_restore()

    def test_2b_8_product_digest_checked_before_parse_and_in_host_receipt(self):
        self.request_product_import()
        for case, receipt in [('missing', {}), ('mismatched', {'source_sha': '0' * 64})]:
            with self.subTest(case=case), patch.object(self, 'backup', self.volume.parent / case):
                sys.argv[sys.argv.index('--backup-dir') + 1] = str(self.backup)
                result = SimpleNamespace(returncode=0, stdout=json.dumps(receipt), stderr='')
                with patch.object(u, 'run_release_helper', return_value=result) as helper:
                    with self.assertRaisesRegex(RuntimeError, 'import digest missing or mismatched'):
                        u.upgrade()
                helper.assert_called_once()
                self.assertEqual(helper.call_args.args[4], 'product-import')
                self.assertFalse((self.backup / 'product-import-verification.json').exists())
                self.check_restore()

        program = helper.call_args.args[5]
        main, product = Mock(), Mock()
        main.get_operations.return_value.auto_scan.return_value = {'enabled': False}
        namespace = {}
        original = (self.volume.parent / 'source.xlsx').read_bytes()
        with patch.dict(sys.modules, {'app.main': main, 'app.product_knowledge': product}), \
                patch.object(Path, 'read_bytes', return_value=b'changed after host check') as read:
            with self.assertRaisesRegex(RuntimeError, 'source digest changed before import'):
                exec(program, namespace)
            self.assertEqual(namespace['expected_product_sha256'], json.loads(self.product_receipt)['source_sha'])
            product.parse_workbook.assert_not_called()
            product.store.assert_not_called()
            product.store.return_value.import_source.assert_not_called()

            read.return_value = original
            product.parse_workbook.side_effect = ValueError('reached parser')
            with self.assertRaisesRegex(ValueError, 'reached parser'):
                exec(program, {})
            product.parse_workbook.assert_called_once_with(original)

    def test_2b_p1_1_restore_rejects_swapped_mount_parent_symlink(self):
        root = self.volume.parent
        a, b, link = root / 'A', root / 'B', root / 'current-mount'
        for parent in (a, b):
            (parent / 'data').mkdir(parents=True)
        link.symlink_to(a, target_is_directory=True)
        self.volume = link / 'data'
        self.old['Mounts'][0]['Source'] = str(self.volume)
        self.prepare_restore('renamed')
        db = self.volume / 'operations.db'
        db.write_bytes(b'original A')
        u.snapshot_offline_targets(self.backup, [(db, self.volume)])

        other_db = b / 'data' / db.name
        other_db.write_bytes(b'protected B')
        link.unlink()
        link.symlink_to(b, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, 'Persistent mount identity changed before rollback'):
            u.restore(self.backup)
        self.assertEqual(other_db.read_bytes(), b'protected B')
        self.assertNotIn('start', self.commands)

    def test_2b_p1_2_separate_product_files_mount_checks_writers_and_rolls_back(self):
        self.request_product_import()
        folder = self.volume.parent / 'products'
        folder.mkdir()
        existing = folder / 'existing.xlsx'
        existing.write_bytes(b'previous source')
        added = folder / 'new.xlsx'
        mount = dict(Type='bind', Source=str(folder), Destination='/app/.data/product-files', RW=True)
        self.old['Mounts'].append(mount)
        self.rows['peer'] = dict(Id='peer', Name='/peer', State={'Running': True},
                                 Mounts=[dict(mount, Destination='/other')])
        with self.assertRaisesRegex(RuntimeError, 'Unexpected data volume writer'):
            u.upgrade()
        self.assertNotIn('stop', self.commands)
        del self.rows['peer']

        def fail_import(image, mounts, env_file, release, step, program, **kwargs):
            self.assertEqual(step, 'product-import')
            entries = json.loads((self.backup / 'pre-migration' / 'manifest.json').read_text())
            directories = [e for e in entries if e.get('kind') == 'directory']
            self.assertEqual([(e['target'], e['mount_root'], e['existing_entries']) for e in directories],
                             [(str(folder), str(folder), [existing.name])])
            added.write_bytes(b'partial import')
            return SimpleNamespace(returncode=1, stdout='', stderr='')

        with patch.object(u, 'run_release_helper', fail_import):
            with self.assertRaisesRegex(RuntimeError, 'Private product import/setting verification failed'):
                u.upgrade()
        self.assertFalse(added.exists())
        self.assertEqual(existing.read_bytes(), b'previous source')
        self.check_restore()

    def test_2b_p1_3_rollback_restores_recorded_owner_and_mode(self):
        db = self.volume / 'operations.db'
        db.write_bytes(b'original')
        db.chmod(0o600)
        original = db.stat()
        self.backup.mkdir()
        u.snapshot_offline_targets(self.backup, [db])
        directory = self.backup / 'pre-migration'
        entry = next(e for e in json.loads((directory / 'manifest.json').read_text())
                     if e['target'] == str(db))
        self.assertEqual((entry['uid'], entry['gid'], entry['mode']),
                         (original.st_uid, original.st_gid, 0o600))
        # Ensure copy2 alone cannot reproduce the recorded mode.
        (directory / entry['snapshot']).chmod(0o644)
        db.write_bytes(b'migrated')
        db.chmod(0o644)
        with patch('os.chown') as chown:
            u.rollback_offline_migrations(self.backup)
        chown.assert_called_once()
        self.assertEqual(chown.call_args.args[1:], (entry['uid'], entry['gid']))
        self.assertEqual(db.stat().st_mode & 0o7777, 0o600)
        self.assertEqual(db.read_bytes(), b'original')

    def test_2b_p2_1_inflight_send_in_operations_sqlite_blocks_upgrade_and_restore(self):
        self.old['Config']['Env'].append('OPERATIONS_DB_PATH=/app/.data/operations.sqlite')
        db = self.volume / 'operations.sqlite'

        def start_send():
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute('CREATE TABLE IF NOT EXISTS operations(kind,data)')
                conn.execute("INSERT INTO operations VALUES ('human_send',?)",
                             (json.dumps({'state': 'sending', 'updated_at': time.time()}),))

        start_send()
        with self.assertRaisesRegex(RuntimeError, 'In-flight human send'):
            u.upgrade()
        self.assertNotIn('stop', self.commands)
        self.assertTrue(self.old['State']['Running'])

        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('DELETE FROM operations')
        u.upgrade()
        self.assertTrue(self.rows['new']['State']['Running'])
        start_send()
        self.commands.clear()
        with self.assertRaisesRegex(RuntimeError, 'In-flight human send'):
            u.restore(self.backup)
        self.assertNotIn('stop', self.commands)
        self.assertTrue(self.rows['new']['State']['Running'])
        self.assertFalse(self.old['State']['Running'])

    def test_2b_p2_2_readonly_models_rejects_nested_writable_detector(self):
        env = self.configure_paddle()
        mounts = self.old['Mounts']
        mounts.append(dict(Type='bind', Source='/detector', Destination='/models/det', RW=True))
        with self.assertRaisesRegex(RuntimeError, 'writable nested mount'):
            u.paddle_gate_config(env, mounts)

    def test_2b_p1_parent_traversal_rejected_before_stop(self):
        (self.volume / 'link').symlink_to(self.volume.parent, target_is_directory=True)
        path = '/app/.data/link/../operations.sqlite'
        self.old['Config']['Env'].append('OPERATIONS_DB_PATH=' + path)
        with self.assertRaisesRegex(RuntimeError, 'Parent directory traversal'):
            u.upgrade()
        self.assertNotIn('stop', self.commands)
        self.assertTrue(self.old['State']['Running'])
        self.assertFalse(self.backup.exists())

    def test_split_wal_operations_db_single_file_mount_fails_pre_stop(self):
        self.old['Mounts'].append(dict(Type='bind', Source='/srv/custom/ops.db',
                                       Destination='/app/.data/operations.db', RW=True))
        with patch.object(u, 'verify_idle') as idle:
            with self.assertRaisesRegex(RuntimeError, r'Split-mount operations\.db'):
                u.upgrade()
            idle.assert_not_called()
        self.assertNotIn('stop', self.commands)
        self.assertTrue(self.old['State']['Running'])

    def test_2b_p2_file_bind_restores_database_in_place_and_sidecars_before_restart(self):
        self.request_product_import()
        db = self.volume.parent / 'srv/custom/kb.db'
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('CREATE TABLE original (id INTEGER)')
        db.chmod(0o600)
        original = db.stat()
        self.old['Mounts'].append(dict(Type='bind', Source=str(db),
                                       Destination='/app/.data/product-knowledge.db', RW=True))
        wal = self.volume / 'product-knowledge.db-wal'
        shm = self.volume / 'product-knowledge.db-shm'
        wal.write_bytes(b'original wal')
        shm.write_bytes(b'original shm')
        before = {path: path.read_bytes() for path in (db, wal, shm)}

        def fail_import(image, mounts, env_file, release, step, program, **kwargs):
            self.assertEqual(step, 'product-import')
            self.assertFalse(self.old['State']['Running'])
            state = json.loads((self.backup / 'upgrade.json').read_text())
            self.assertIn(str(db.resolve()), state['roots'])
            directory = self.backup / 'pre-migration'
            entries = json.loads((directory / 'manifest.json').read_text())
            files = [e for e in entries if e.get('kind') != 'directory']
            self.assertCountEqual([(Path(e['target']), Path(e['mount_root']), e.get('file_mount', False))
                                   for e in files],
                                  [(db, db, True), (wal, self.volume, False), (shm, self.volume, False)])
            for entry in files:
                target = Path(entry['target'])
                self.assertEqual((directory / entry['snapshot']).read_bytes(), before[target])
                target.write_bytes(b'partial migration')
            db.chmod(0o644)
            return SimpleNamespace(returncode=1, stdout='', stderr='')

        def check_before_start(op, *args, **kwargs):
            if op == 'start' and args[-1] == 'old':
                self.assertEqual({path: path.read_bytes() for path in before}, before)
                restored = db.stat()
                self.assertEqual((restored.st_dev, restored.st_ino), (original.st_dev, original.st_ino))
                self.assertEqual(restored.st_mode & 0o7777, 0o600)
            return self.docker(op, *args, **kwargs)

        with patch.object(u, 'run_release_helper', fail_import), patch.object(u, 'docker', check_before_start):
            with self.assertRaisesRegex(RuntimeError, 'Private product import/setting verification failed'):
                u.upgrade()
        self.assertEqual(self.commands.count('start'), 1)
        self.check_restore()


class RecognitionGate(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import app
        from app.version import VERSION

        self.enterContext(patch.dict(gate.os.environ, {
            'IKARAO_ISOLATED_GATE': '1', 'GATE_VERSION': VERSION,
        }, clear=True))
        self.enterContext(patch.object(gate.logging, 'disable'))
        data = Mock()
        data.iterdir.return_value = iter(())
        self.worker = Mock()
        self.worker.is_file.return_value = True
        paths = {'/app/.data': data, '/app/scripts/sync_zoom_user_history.py': self.worker}
        self.enterContext(patch.object(gate, 'Path', side_effect=paths.__getitem__))
        self.tesseract = self.enterContext(patch.object(gate.subprocess, 'run'))
        self.paddle = Mock()
        self.paddle.enabled.return_value = False
        self.archive = Mock()
        self.enterContext(patch.multiple(
            app, create=True, main=Mock(), mail_sync=Mock(store=Mock(return_value=self.archive)),
            paddle_evidence=self.paddle, document_reading=SimpleNamespace(ENGINE='test', _photo_repairs={}),
            inquiry_resolution=Mock()))
        self.enterContext(patch.dict(sys.modules, {
            'app.gmail_client': SimpleNamespace(GmailServiceClient=Mock()),
            'app.inquiry_resolution': app.inquiry_resolution,
        }))

    def test_dockerfile_copies_zoom_history_worker(self):
        dockerfile = Path(__file__).resolve().parents[1] / 'Dockerfile'
        self.assertIn('COPY scripts/sync_zoom_user_history.py ./scripts/sync_zoom_user_history.py',
                      dockerfile.read_text(encoding='utf-8').splitlines())

    async def test_missing_zoom_history_worker_blocks_gate_even_without_paddle(self):
        gate.os.environ['GATE_REQUIRE_PADDLE'] = '0'
        self.worker.is_file.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'Missing 802 history sync worker'):
            await gate.run()
        self.worker.is_file.assert_called_once_with()
        self.tesseract.assert_not_called()

    async def test_missing_required_paddle_fails_before_tesseract(self):
        for value in (None, '1', 'false'):
            with self.subTest(require=value):
                if value is not None:
                    gate.os.environ['GATE_REQUIRE_PADDLE'] = value
                with self.assertRaisesRegex(RuntimeError, 'PaddleOCR runtime is not configured'):
                    await gate.run()
                self.tesseract.assert_not_called()
                self.archive.save.assert_not_called()

    async def test_optional_paddle_skips_only_paddle_checks(self):
        gate.os.environ['GATE_REQUIRE_PADDLE'] = '0'
        serial = 'BKX019876543210002'
        profile = {'profile': {'product_summary': {'serial_number': serial}}}
        client = Mock(get=AsyncMock(return_value=Mock(json=Mock(return_value=profile))))
        http = self.enterContext(patch.object(gate.httpx, 'AsyncClient'))
        http.return_value.__aenter__.return_value = client
        for name in ('about', 'label', 'wide_label', 'jpeg'):
            self.enterContext(patch.object(gate, name, return_value=b'photo'))
        output = self.enterContext(patch.object(gate, 'print', create=True))
        exercise = gate.exercise

        async def check_barcode(client, archive, case, **kwargs):
            # Keep the real reading, barcode and profile assertions for one photo case.
            if case == 'barcode':
                await exercise(client, archive, case, **kwargs)

        probe = self.enterContext(patch.object(gate, 'exercise', side_effect=check_barcode))
        reading = dict(status='read', verified_code128=serial)  # No text or layout pass.
        self.archive.message_readings.return_value = [reading]
        await gate.run()
        self.tesseract.assert_called_once()
        self.assertIn('--version', self.tesseract.call_args.args[0])
        self.archive.message_readings.assert_called_once_with('barcode', 'test')
        self.assertTrue(all(c.kwargs['verify_paddle'] is False for c in probe.await_args_list))
        self.assertIn('body-order', [c.args[2] for c in probe.await_args_list])
        self.assertEqual(output.call_args.args[0], 'RECOGNITION_OK')

        for invalid, reason in [([], 'attachment-count'), ([dict(reading, status='failed')], 'unread-photo'),
                                ([dict(reading, verified_code128='wrong')], 'barcode-not-verified')]:
            with self.subTest(reason=reason):
                output.reset_mock()
                self.archive.message_readings.return_value = invalid
                with self.assertRaisesRegex(SystemExit, 'Recognition regression: barcode$'):
                    await gate.run()
                self.assertTrue(any(reason in c.args[-1] for c in output.call_args_list
                                    if c.args[0] == 'FAIL'))
