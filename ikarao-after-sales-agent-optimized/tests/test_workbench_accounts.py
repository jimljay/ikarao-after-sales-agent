"""Real local account/session logic with synthetic Gmail and passwords only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from fastapi.testclient import TestClient
from app import main, review_routes
from app.workbench_users import UserStore, AccountError, password_matches
from tests import test_api, test_workbench

ORIGIN = {'Origin': 'http://testserver'}
PASSWORD = 'synthetic-password-123'


class TestAccountStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = UserStore(str(Path(self.tmp.name)/'users.db'))
    def tearDown(self):
        self.tmp.cleanup()
    def initialize(self):
        self.store.setup(self.store.grant_setup(),'test.admin','Admin',PASSWORD)
        return self.store.users()[0]
    def test_one_admin_setup_is_atomic_and_grant_is_single_use(self):
        token = self.store.grant_setup()
        def create(n):
            try:
                return self.store.setup(token, 'test.admin'+str(n), 'Admin', PASSWORD)
            except AccountError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, range(2)))
        self.assertEqual(sum(bool(r) for r in results),1)
        self.assertEqual(len(self.store.users()),1)
    def test_password_hash_revocation_and_last_admin(self):
        actor = self.initialize()
        with self.store.connection() as db:
            hashed = db.execute('SELECT password FROM users').fetchone()[0]
        self.assertNotIn(PASSWORD,hashed)
        self.assertTrue(password_matches(PASSWORD,hashed))
        (token,_),_ = self.store.login('TEST.ADMIN', PASSWORD, 'test')
        self.assertEqual(self.store.session(token)['role'],'admin')
        with self.assertRaises(AccountError):
            self.store.update(actor,actor['id'],'Admin','staff',True)
        self.store.change_password(actor,PASSWORD,'new-synthetic-password')
        self.assertIsNone(self.store.session(token))
        self.assertIsNone(self.store.login('test.admin',PASSWORD,'test')[0])
    def test_parallel_failures_cannot_bypass_login_throttle(self):
        self.initialize()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda n:self.store.login('test.admin','wrong','test'),range(8)))
        self.assertEqual(sum(limited for _,limited in results),2)
        self.assertTrue(self.store.login('test.admin',PASSWORD,'test')[1])
    def test_unknown_user_and_inactive_account_are_not_sessions(self):
        actor = self.initialize()
        self.assertIsNone(self.store.login('missing',PASSWORD,'test')[0])
        self.store.add(actor,'test.staff','Staff',PASSWORD,'staff')
        staff = next(u for u in self.store.users() if u['role']=='staff')
        (token,_),_ = self.store.login(staff['username'],PASSWORD,'test')
        self.store.update(actor,staff['id'],'Staff','staff',False)
        self.assertIsNone(self.store.session(token))
        self.assertIsNone(self.store.login(staff['username'],PASSWORD,'test')[0])


class TestWorkbenchAccounts(unittest.TestCase):
    ready = test_api.TestAPI.ready
    def setUp(self):
        test_workbench.TestWorkbench.setUp(self)
        self.store = review_routes.users()
        self.store.setup(self.store.grant_setup(),'test.admin','Admin',PASSWORD)
        actor = self.store.users()[0]
        self.store.add(actor,'test.staff','Staff',PASSWORD,'staff')
    def tearDown(self):
        test_workbench.TestWorkbench.tearDown(self)
    def login(self, client, username='test.staff'):
        response=client.post('/review/connect',headers=ORIGIN,json={'username':username,'password':PASSWORD})
        self.assertEqual(response.status_code,200)
        return response
    def test_staff_can_edit_but_all_account_admin_endpoints_reject_it(self):
        self.login(self.client)
        self.assertEqual(self.client.get('/review/status').json()['user']['role'],'staff')
        for path in ['/review/users','/review/account-audit']:
            self.assertEqual(self.client.get(path).status_code,403)
        payload={'username':'test.new','name':'New','password':PASSWORD,'role':'admin'}
        self.assertEqual(self.client.post('/review/users',headers=ORIGIN,json=payload).status_code,403)
        uid=self.store.users()[0]['id']
        self.assertEqual(self.client.put('/review/users/'+uid,headers=ORIGIN,json={
            'name':'Hacked','role':'staff','active':False}).status_code,403)
        response=self.client.put('/review/drafts/r1',headers=ORIGIN,json={'revision':test_workbench.REV,'body':'Safe edited reply'})
        self.assertEqual(response.status_code,200)
        event=self.client.get('/review/history/t1').json()['events'][0]
        self.assertEqual(event['data']['actor'],'test.staff')
        self.gmail.send_review_draft.assert_not_called()
    def test_cookie_origin_and_logout_revoke_copied_session(self):
        self.login(self.client)
        token=self.client.cookies.get(review_routes.COOKIE)
        response=self.client.put('/review/drafts/r1',json={'revision':test_workbench.REV,'body':'Unsafe'})
        self.assertEqual(response.status_code,403)
        self.assertEqual(self.client.post('/review/disconnect',headers=ORIGIN).status_code,200)
        other=TestClient(main.app);other.cookies.set(review_routes.COOKIE,token)
        self.assertEqual(other.get('/review/drafts').status_code,401)
        self.gmail.update_review_draft.assert_not_called()
    def test_legacy_shared_secret_login_cookie_and_launch_cannot_bypass_accounts(self):
        self.client.cookies.set(review_routes.COOKIE,'old-shared-cookie.invalid')
        self.assertEqual(self.client.get('/review/drafts').status_code,401)
        self.assertEqual(self.client.post('/review/connect',headers=ORIGIN,json={'secret':test_api.SECRET}).status_code,401)
        link=self.client.post('/review/start-link',headers=test_api.HEADERS).json()['path']
        self.assertEqual(link,'/workbench')
        self.assertEqual(self.client.post('/review/setup',headers=ORIGIN,json={
            'username':'attacker','name':'Attacker','password':PASSWORD}).status_code,409)
    def test_admin_account_changes_invalidate_other_staff_sessions(self):
        staff=TestClient(main.app);self.login(staff)
        self.login(self.client,'test.admin')
        data=self.client.get('/review/users').json()['users']
        self.assertNotIn('password',str(data))
        uid=next(u['id'] for u in data if u['role']=='staff')
        result=self.client.put('/review/users/'+uid,headers=ORIGIN,json={
            'name':'Staff','role':'staff','active':False})
        self.assertEqual(result.status_code,200)
        self.assertEqual(staff.get('/review/drafts').status_code,401)
        self.assertTrue(self.client.get('/review/account-audit').json()['events'])
    def test_account_admin_is_available_before_gmail_setup(self):
        self.login(self.client,'test.admin')
        main._settings=replace(main._settings,gmail_client_id='',gmail_client_secret='',gmail_refresh_token='')
        response=self.client.get('/review/status')
        self.assertEqual(response.status_code,200)
        self.assertFalse(response.json()['mailbox_connected'])
        self.assertEqual(response.json()['user']['role'],'admin')
        self.assertEqual(self.client.get('/review/users').status_code,200)
    def test_send_confirmation_is_bound_to_the_reviewing_account(self):
        self.login(self.client)
        preview=self.client.post('/review/drafts/r1/prepare-send',headers=ORIGIN,json={
            'revision':test_workbench.REV,'thread_revision':test_workbench.THREAD})
        self.assertEqual(preview.status_code,200)
        confirmation={'token':preview.json()['token'],'confirmed':True}
        admin=TestClient(main.app);self.login(admin,'test.admin')
        result=admin.post('/review/drafts/r1/send',headers=ORIGIN,json=confirmation)
        self.assertEqual(result.status_code,409)
        self.gmail.send_review_snapshot.assert_not_called()
        result=self.client.post('/review/drafts/r1/send',headers=ORIGIN,json=confirmation)
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.json()['status'],'sent')
        self.gmail.send_review_snapshot.assert_called_once()
    def test_stale_autosave_does_not_overwrite_another_edit(self):
        self.login(self.client)
        first=self.client.put('/review/drafts/r1',headers=ORIGIN,json={'revision':test_workbench.REV,'body':'First staff reply'})
        self.assertEqual(first.status_code,200)
        second=self.client.put('/review/drafts/r1',headers=ORIGIN,json={'revision':test_workbench.REV,'body':'Stale other reply'})
        self.assertEqual(second.status_code,409)
        self.assertEqual(self.data['body'],'First staff reply')


class TestWorkbenchOperator(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    prepare = test_workbench.TestWorkbench.prepare

    def test_legacy_operator_can_prepare_and_send_without_accounts(self):
        self.assertFalse(review_routes.users().initialized())
        preview = self.prepare()
        self.assertEqual(preview.status_code, 200)
        response = self.client.post('/review/drafts/r1/send', headers=test_api.HEADERS,
                                    json={'token': preview.json()['token'], 'confirmed': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'sent')
        self.gmail.send_review_snapshot.assert_called_once()

    def test_initialized_accounts_block_operator_preview_and_confirmation(self):
        preview = self.prepare()
        self.assertEqual(preview.status_code, 200)
        store = review_routes.users()
        store.setup(store.grant_setup(), 'test.admin', 'Admin', PASSWORD)
        self.gmail.read_review_draft.reset_mock()
        for cookie in ('', 'invalid-session'):
            with self.subTest(cookie=cookie):
                if cookie:
                    self.client.cookies.set(review_routes.COOKIE, cookie)
                self.assertEqual(self.prepare().status_code, 403)
                response = self.client.post('/review/drafts/r1/send', headers=test_api.HEADERS,
                                            json={'token': preview.json()['token'], 'confirmed': True})
                self.assertEqual(response.status_code, 403)
        self.gmail.read_review_draft.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

        self.assertEqual(self.client.put('/review/drafts/r1', headers=test_api.HEADERS,
                                        json={'revision': test_workbench.REV, 'body': 'Edited reply'}).status_code, 403)
        self.assertEqual(self.client.post('/cron/scan-inbox', headers=test_api.HEADERS).status_code, 202)
        self.assertEqual(self.client.post('/debug/simulate', headers=test_api.HEADERS,
                                         json={'mode': 'live', 'body': 'Help'}).status_code, 200)
        self.assertEqual(self.client.post('/review/automation/initialize', headers=test_api.HEADERS,
                                         json={'confirmed': True}).status_code, 200)
