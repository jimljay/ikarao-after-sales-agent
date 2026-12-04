"""Transactional login-identity edits; synthetic passwords/accounts only."""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import test_workbench_accounts as accounts
from app import main,review_routes
from app.workbench_users import UserStore,AccountError,digest,password_hash

PASSWORD=accounts.PASSWORD
ORIGIN=accounts.ORIGIN


class RenameStore(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.s=UserStore(str(Path(self.tmp.name)/'users.db'))
        self.s.setup(self.s.grant_setup(),'test.admin','Admin',PASSWORD);self.admin=self.s.users()[0]
        self.s.add(self.admin,'test.staff','Staff',PASSWORD,'staff');self.staff=next(u for u in self.s.users() if u['role']=='staff')
    def tearDown(self):self.tmp.cleanup()
    def login(self,username):return self.s.login(username,PASSWORD,'synthetic')[0]
    def test_self_rename_keeps_id_role_password_and_new_username_really_logs_in(self):
        token,user=self.login('test.staff')
        new_token,updated=self.s.edit_profile(user,user['revision'],'NEW.STAFF','New Display',token)
        self.assertEqual(updated['id'],user['id']);self.assertEqual(updated['role'],'staff')
        self.assertEqual(updated['username'],'new.staff');self.assertEqual(updated['name'],'New Display')
        self.assertIsNotNone(self.s.session(new_token));self.assertIsNone(self.login('test.staff'))
        self.assertEqual(self.login('new.staff')[1]['id'],user['id'])
    def test_rotates_current_session_and_revokes_other_copies_without_changing_approval_owner(self):
        token,user=self.login('test.staff');other,_=self.login('test.staff');self.s.bind_approval('approval',user['id'])
        new_token,updated=self.s.edit_profile(user,user['revision'],'test.staff2','Name',token)
        self.assertIsNone(self.s.session(token));self.assertIsNone(self.s.session(other));self.assertEqual(self.s.session(new_token)['id'],user['id'])
        self.assertTrue(self.s.owns_approval('approval',updated['id']))
    def test_collision_rolls_back_user_session_and_audit(self):
        token,user=self.login('test.staff');before=self.s.users();events=len(self.s.audit_log()['events'])
        with self.assertRaises(AccountError):self.s.edit_profile(user,user['revision'],'TEST.ADMIN','Collision',token)
        self.assertEqual(self.s.users(),before);self.assertIsNotNone(self.s.session(token));self.assertEqual(len(self.s.audit_log()['events']),events)
    def test_stale_revision_cannot_overwrite_name_or_login_identity(self):
        token,user=self.login('test.staff');new_token,current=self.s.edit_profile(user,user['revision'],'first.staff','First',token)
        with self.assertRaises(AccountError):self.s.edit_profile(current,user['revision'],'second.staff','Stale',new_token)
        self.assertEqual(self.s.session(new_token)['username'],'first.staff')
    def test_parallel_same_new_username_has_one_winner_and_no_locked_loser(self):
        admin_token,admin=self.login('test.admin');staff_token,staff=self.login('test.staff')
        def rename(item):
            token,user=item
            try:return self.s.edit_profile(user,user['revision'],'same.login','Name',token),None
            except AccountError:return None,self.s.session(token)
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(rename,[(admin_token,admin),(staff_token,staff)]))
        self.assertEqual(sum(value is not None for value,_ in results),1)
        self.assertEqual(sum(value is not None for _,value in results),1)
        self.assertEqual(sum(u['role']=='admin' and u['active'] for u in self.s.users()),1)
    def test_admin_member_rename_revokes_sessions_preserves_uid_and_audit_association(self):
        token,user=self.login('test.staff')
        self.s.update(self.admin,user['id'],'Staff Renamed','staff',True,username='member.new',revision=user['revision'])
        self.assertIsNone(self.s.session(token));self.assertEqual(self.login('member.new')[1]['id'],user['id'])
        event=next(e for e in self.s.audit_log()['events'] if e['action']=='account_updated_sessions_revoked')
        self.assertEqual(event['actor_id'],self.admin['id']);self.assertEqual(event['target_id'],user['id'])
        self.assertEqual(event['details']['old_username'],'test.staff');self.assertEqual(event['details']['new_username'],'member.new')
    def test_last_admin_and_current_role_checks_remain_enforced(self):
        with self.assertRaises(AccountError):self.s.update(self.admin,self.admin['id'],'No Admin','staff',True,username='renamed.admin')
        self.assertIsNotNone(self.login('test.admin'))
        with self.assertRaises(AccountError):self.s.update(self.staff,self.admin['id'],'Hacked','staff',False)
    def test_login_failure_bucket_does_not_lock_a_successfully_renamed_username(self):
        for _ in range(6):self.s.login('fresh.staff','wrong','different-ip')
        token,user=self.login('test.staff');self.s.edit_profile(user,user['revision'],'fresh.staff','Name',token)
        result,limited=self.s.login('fresh.staff',PASSWORD,'synthetic');self.assertFalse(limited);self.assertIsNotNone(result)
    def test_legacy_db_migration_keeps_account_hash_id_session_and_old_audit_text(self):
        path=str(Path(self.tmp.name)/'legacy.db')
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE users(id TEXT PRIMARY KEY,username TEXT UNIQUE NOT NULL,name TEXT NOT NULL,password TEXT NOT NULL,role TEXT NOT NULL,active INTEGER NOT NULL,created_at REAL NOT NULL)')
            db.execute('INSERT INTO users VALUES (?,?,?,?,?,?,?)',('stable-id','legacy.user','Legacy',password_hash(PASSWORD),'admin',1,1))
            db.execute('CREATE TABLE account_audit(id TEXT PRIMARY KEY,actor TEXT NOT NULL,action TEXT NOT NULL,target TEXT NOT NULL,created_at REAL NOT NULL)')
            db.execute('INSERT INTO account_audit VALUES (?,?,?,?,?)',('old','legacy.user','old_action','legacy.user',1))
        s=UserStore(path);token,user=s.login('legacy.user',PASSWORD,'synthetic')[0]
        newer,renamed=s.edit_profile(user,0,'new.legacy','Renamed',token)
        self.assertEqual(renamed['id'],'stable-id');self.assertIsNotNone(s.session(newer))
        self.assertTrue(any(e['actor']=='legacy.user' and e['action']=='old_action' for e in s.audit_log()['events']))


class RenameAPI(unittest.TestCase):
    ready=accounts.TestWorkbenchAccounts.ready
    setUp=accounts.TestWorkbenchAccounts.setUp
    tearDown=accounts.TestWorkbenchAccounts.tearDown
    login=accounts.TestWorkbenchAccounts.login
    def test_personal_edit_keeps_authenticated_page_and_never_touches_gmail_draft(self):
        self.login(self.client);old=self.client.get('/review/profile').json()['user']
        response=self.client.put('/review/account',headers=ORIGIN,json={'revision':old['revision'],'username':'staff.new','name':'显示姓名'})
        self.assertEqual(response.status_code,200,response.text);self.assertFalse(response.json()['reauthenticate'])
        status=self.client.get('/review/status');self.assertEqual(status.status_code,200)
        self.assertEqual(status.json()['user']['username'],'staff.new');self.assertEqual(status.json()['user']['id'],old['id'])
        self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()
        self.client.post('/review/disconnect',headers=ORIGIN)
        self.assertEqual(self.client.post('/review/connect',headers=ORIGIN,json={'username':'staff.new','password':PASSWORD}).status_code,200)
        self.assertEqual(self.client.get('/review/profile').json()['user']['role'],'staff')
    def test_personal_edit_cannot_set_privilege_other_uid_or_bypass_origin(self):
        self.login(self.client);user=self.client.get('/review/profile').json()['user'];payload={'revision':user['revision'],'username':'staff.new','name':'Name'}
        for extra in ({'role':'admin'},{'active':False},{'user_id':self.store.users()[0]['id']}):
            self.assertEqual(self.client.put('/review/account',headers=ORIGIN,json={**payload,**extra}).status_code,422)
        self.assertEqual(self.client.put('/review/account',headers={'Origin':'https://other.example'},json=payload).status_code,403)
        self.assertEqual(self.client.put('/review/users/'+self.store.users()[0]['id'],headers=ORIGIN,json={'name':'Admin','username':'hacked','role':'staff','active':False}).status_code,403)
    def test_duplicate_username_fails_without_destroying_open_session(self):
        self.login(self.client);user=self.client.get('/review/profile').json()['user']
        response=self.client.put('/review/account',headers=ORIGIN,json={'revision':user['revision'],'username':'test.admin','name':'Wrong'})
        self.assertEqual(response.status_code,409);self.assertEqual(self.client.get('/review/status').json()['user']['username'],'test.staff')
