"""Name-only membership, historical namespace conflicts and upgrade continuity."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient
import test_workbench_accounts as accounts
from app import main
from app.workbench_users import AccountError, UserStore, digest, password_hash

ORIGIN=accounts.ORIGIN
PW=accounts.PASSWORD


class NameLoginAPI(unittest.TestCase):
    ready=accounts.TestWorkbenchAccounts.ready
    setUp=accounts.TestWorkbenchAccounts.setUp
    tearDown=accounts.TestWorkbenchAccounts.tearDown
    login=accounts.TestWorkbenchAccounts.login

    def post_name(self,name,client=None):
        return (client or self.client).post('/review/connect',headers=ORIGIN,json={'name':name,'password':PW})

    def test_name_only_create_and_edit_supports_single_digit_and_chinese(self):
        self.login(self.client,'test.admin')
        r=self.client.post('/review/users',headers=ORIGIN,json={'name':'2','role':'staff','password':PW})
        self.assertEqual(r.status_code,200,r.text)
        member=TestClient(main.app)
        login=self.post_name('２',member);self.assertEqual(login.status_code,200)
        actor=login.json()['user']
        self.assertEqual(actor['role'],'staff')
        uid=actor['id']
        self.store.bind_approval('test-confirmation',uid)
        r=member.put('/review/account',headers=ORIGIN,json={'name':'  刘佳  ','revision':actor['revision']})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['user']['name'],'刘佳')
        self.assertEqual(member.get('/review/profile').json()['user']['id'],uid)
        self.assertTrue(self.store.owns_approval('test-confirmation',uid))
        self.assertEqual(self.post_name('2',TestClient(main.app)).status_code,401)
        self.assertEqual(self.post_name('刘佳',TestClient(main.app)).json()['user']['id'],uid)
        self.assertEqual(member.post('/review/users',headers=ORIGIN,json={'name':'其他人','role':'admin','password':PW}).status_code,403)
        r=self.client.put('/review/users/'+uid,headers=ORIGIN,json={'name':'鑫','active':True,'role':'staff','revision':r.json()['user']['revision']})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(member.get('/review/profile').status_code,401)
        self.assertEqual(self.post_name('鑫',TestClient(main.app)).json()['user']['id'],uid)
        self.assertFalse(self.store.login('刘佳',PW,'fixture')[0])
        self.gmail.send_review_draft.assert_not_called()

    def test_legacy_name_change_preserves_login_alias_and_account_ownership(self):
        self.login(self.client,'test.staff')
        actor=self.client.get('/review/profile').json()['user']
        updated=self.client.put('/review/account',headers=ORIGIN,json={'name':'张三','revision':actor['revision']})
        self.assertEqual(updated.status_code,200,updated.text)
        self.assertEqual(updated.json()['user']['username'],'test.staff')
        for login in ['张三','test.staff']:
            self.assertEqual(self.post_name(login,TestClient(main.app)).json()['user']['id'],actor['id'])
        self.assertEqual(self.post_name('Staff',TestClient(main.app)).status_code,401)
        self.assertEqual(self.store.login('test.staff',PW,'legacy')[0][1]['id'],actor['id'])

    def test_duplicate_name_or_other_alias_rejected_with_explicit_error(self):
        self.login(self.client,'test.admin')
        members=self.store.users()
        for value in ['  ＳＴＡＦＦ  ','ＴＥＳＴ.admin']:
            r=self.client.post('/review/users',headers=ORIGIN,json={'name':value,'password':PW,'role':'staff'})
            self.assertEqual(r.status_code,409,r.text)
            self.assertIn('姓名',r.json()['detail'])
        self.assertEqual(self.store.users(),members)

    def test_stale_admin_cannot_create_after_demotion(self):
        old=next(u for u in self.store.users() if u['role']=='admin')
        self.store.add(old,None,'Second Admin',PW,'admin')
        self.store.update(old,old['id'],old['name'],'staff',True)
        with self.assertRaises(AccountError):self.store.add(old,None,'Unauthorized',PW,'admin')

    def test_concurrent_add_resolves_equivalent_name_to_one_member(self):
        admin=next(u for u in self.store.users() if u['role']=='admin')
        def add(name):
            try:self.store.add(admin,None,name,PW,'staff');return True
            except AccountError:return False
        with ThreadPoolExecutor(max_workers=2) as ex:
            self.assertCountEqual(list(ex.map(add,['Jess','ＪＥＳＳ'])),[True,False])

    def test_attempt_limit_is_shared_between_legacy_alias_and_new_name(self):
        for n in range(6):
            self.store.login('Staff' if n%2 else 'test.staff','wrong','addr-'+str(n),by_name=True)
        self.assertTrue(self.store.login('test.staff',PW,'another')[1])


class LegacyCollisionUpgrade(unittest.TestCase):
    def test_name_only_setup_is_still_single_use_and_requires_setup_grant(self):
        with tempfile.TemporaryDirectory() as folder:
            store=UserStore(str(Path(folder)/'new.db'))
            with self.assertRaises(AccountError):
                store.setup('wrong',None,'管',PW)
            grant=store.grant_setup()
            uid=store.setup(grant,None,'管',PW)
            self.assertEqual(store.login('管',PW,'local',by_name=True)[0][1]['id'],uid)
            with self.assertRaises(AccountError):
                store.setup(grant,None,'另',PW)
            self.assertEqual(len(store.users()),1)

    def test_duplicate_old_names_alias_collisions_and_existing_session_survive(self):
        with tempfile.TemporaryDirectory() as folder:
            path=str(Path(folder)/'old.db')
            hashed=password_hash(PW)
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE users(id TEXT PRIMARY KEY,username TEXT UNIQUE NOT NULL,name TEXT NOT NULL,password TEXT NOT NULL,role TEXT NOT NULL,active INTEGER NOT NULL,created_at REAL NOT NULL)')
                db.executemany('INSERT INTO users VALUES (?,?,?,?,?,?,?)',[
                    ('a','first','Taken',hashed,'admin',1,0),('b','taken','Same',hashed,'staff',1,0),
                    ('c','third','Ｓａｍｅ',hashed,'staff',0,0)])
                db.execute('CREATE TABLE sessions(token TEXT PRIMARY KEY,user_id TEXT NOT NULL,expires REAL NOT NULL)')
                db.execute('INSERT INTO sessions VALUES (?,?,?)',(digest('live-token'),'a',9e9))
            store=UserStore(path)
            self.assertEqual(store.session('live-token')['id'],'a')
            for name in ['taken','Taken','same']:
                self.assertIsNone(store.login(name,PW,'local',by_name=True)[0])
            for alias,uid in [('first','a'),('TAKEN','b')]:
                self.assertEqual(store.login(alias,PW,'local')[0][1]['id'],uid)
            self.assertIsNone(store.login('third',PW,'local')[0])
            actor=store.session('live-token')
            store.update(actor,'c','不同姓名','staff',False)
            self.assertEqual(store.login('Same',PW,'local',by_name=True)[0][1]['id'],'b')
            with self.assertRaises(AccountError):store.add(actor,None,'不同姓名',PW,'staff')
            event=next(e for e in store.audit_log()['events'] if e['action']=='login')
            self.assertEqual(event['actor_id'],'b')
            self.assertEqual(event['target_id'],'b')
