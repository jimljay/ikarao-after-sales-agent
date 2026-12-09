from contextlib import closing
from datetime import date,timedelta
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from cryptography.exceptions import InvalidTag
from scripts import secure_backup as b


class Backup(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.root=self.base/'volume'
        self.out=self.base/'encrypted'
        self.root.mkdir()
        self.out.mkdir(mode=0o700)
        self.key=os.urandom(32)
        self.db=sqlite3.connect(self.root/'workbench-users.db')
        self.addCleanup(self.db.close)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE users(id INTEGER PRIMARY KEY,name TEXT)')
        self.db.execute("INSERT INTO users(name) VALUES ('synthetic')")
        self.db.commit()
        self.db.execute("INSERT INTO users(name) VALUES ('not committed')")
        (self.root/'mail-files').mkdir()
        (self.root/'mail-files'/'cached').write_bytes(b'temporary')
        (self.root/'composer-files').mkdir()
        (self.root/'composer-files'/'bound').write_bytes(b'preserve')
        with closing(sqlite3.connect(self.root/'operations.db')) as db:
            db.execute('CREATE TABLE operations(id)')

    def test_restore_wal_consistency_and_bound_file(self):
        self.assertEqual(b.backup(self.root,self.out,self.key),2)
        target=self.base/'restore'
        path=b.managed(self.out)[0]
        self.assertNotIn(b'synthetic',path.read_bytes())
        self.assertEqual(b.verify(path,self.key,self.out,target),2)
        with closing(sqlite3.connect(target/'workbench-users.db')) as db:
            self.assertEqual(db.execute('SELECT name FROM users').fetchall(),[('synthetic',)])
        self.assertFalse((target/'mail-files').exists())
        self.assertEqual((target/'composer-files'/'bound').read_bytes(),b'preserve')
        with self.assertRaises(RuntimeError):b.verify(path,self.key,self.out,self.root)

    def test_authentication_before_extract(self):
        b.backup(self.root,self.out,self.key)
        path=b.managed(self.out)[0]
        target=self.base/'restore'
        with self.assertRaises(InvalidTag):b.verify(path,os.urandom(32),self.out,target)
        with path.open('r+b') as stream:
            stream.seek(36)
            x=stream.read(1)
            stream.seek(36)
            stream.write(bytes([x[0]^1]))
        with self.assertRaises(InvalidTag):b.verify(path,self.key,self.out,target)
        self.assertFalse(target.exists())

    def test_no_rotation_on_low_space_corruption_or_offsite_failure(self):
        old=self.out/'legacy.tar.gz'
        old.write_bytes(b'old')
        with patch.object(b.shutil,'disk_usage',return_value=type('Space',(),{'free':1024})):
            with self.assertRaises(RuntimeError):b.backup(self.root,self.out,self.key)
        with self.assertRaises(RuntimeError):b.backup(self.root,self.out,self.key,self.base/'missing')
        (self.root/'bad.db').write_bytes(b'corrupt')
        with self.assertRaises(RuntimeError):b.backup(self.root,self.out,self.key)
        self.assertEqual(old.read_bytes(),b'old')
        self.assertEqual(b.managed(self.out),[])

    def test_mounted_copy_and_changed_file_abort(self):
        remote=self.base/'mounted'
        remote.mkdir()
        with patch.object(Path,'is_mount',return_value=True):
            b.backup(self.root,self.out,self.key,remote)
        self.assertEqual(b.managed(remote)[0].read_bytes(),b.managed(self.out)[0].read_bytes())
        original=b.shutil.copyfileobj
        def mutate(*a,**kw):
            original(*a,**kw)
            (self.root/'composer-files'/'bound').write_bytes(b'changed during snapshot')
        with patch.object(b.shutil,'copyfileobj',side_effect=mutate):
            with self.assertRaises(RuntimeError):b.backup(self.root,self.out,self.key)
        self.assertEqual(len(b.managed(self.out)),1)

    def test_owner_only_key_and_retention(self):
        path=self.base/'key'
        path.write_bytes(self.key)
        path.chmod(0o644)
        with self.assertRaises(RuntimeError):b.key_bytes(path)
        path.chmod(0o600)
        self.assertEqual(b.key_bytes(path),self.key)
        days=[date(2026,12,9)-timedelta(days=i) for i in range(40)]
        paths=[Path('ikarao-'+d.strftime('%Y%m%d')+'T030000Z-'+'f'*32+'.ika') for d in days]
        keep=set(paths)-set(b.expired(paths))
        self.assertTrue(set(paths[:7])<=keep)
        self.assertEqual(len({d.isocalendar()[:2] for d,p in zip(days,paths) if p in keep}),4)
