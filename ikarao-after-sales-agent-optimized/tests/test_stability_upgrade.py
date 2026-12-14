"""In-memory Docker daemon with real local deployment journal. Never contact ECS."""
import copy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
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
