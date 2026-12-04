"""Independent login-name, identity and session-isolation acceptance."""
import unittest

from fastapi.testclient import TestClient
import test_workbench_accounts as accounts
from app import main, review_routes


class IndependentAccountEdit(unittest.TestCase):
    ready = accounts.TestWorkbenchAccounts.ready
    setUp = accounts.TestWorkbenchAccounts.setUp
    tearDown = accounts.TestWorkbenchAccounts.tearDown
    login = accounts.TestWorkbenchAccounts.login

    def test_self_rename_changes_actual_login_and_rotates_only_current_session(self):
        self.login(self.client)
        other = TestClient(main.app)
        self.login(other)
        before = self.client.get('/review/profile').json()['user']
        token = self.client.cookies.get(review_routes.COOKIE)
        response = self.client.put('/review/account', headers=accounts.ORIGIN,
                                   json={'revision': before['revision'], 'username': 'staff.renamed', 'name': 'New display name'})
        self.assertEqual(response.status_code, 200, response.text)
        current = self.client.get('/review/profile').json()['user']
        self.assertEqual((current['id'], current['role']), (before['id'], 'staff'))
        self.assertEqual((current['username'], current['name']), ('staff.renamed', 'New display name'))
        self.assertNotEqual(self.client.cookies.get(review_routes.COOKIE), token)
        copied = TestClient(main.app)
        copied.cookies.set(review_routes.COOKIE, token)
        self.assertEqual(copied.get('/review/profile').status_code, 401)
        self.assertEqual(other.get('/review/profile').status_code, 401)
        fresh = TestClient(main.app)
        self.assertEqual(fresh.post('/review/connect', headers=accounts.ORIGIN,
                                   json={'username': 'test.staff', 'password': accounts.PASSWORD}).status_code, 401)
        self.assertEqual(fresh.post('/review/connect', headers=accounts.ORIGIN,
                                   json={'username': 'staff.renamed', 'password': accounts.PASSWORD}).status_code, 200)
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_draft.assert_not_called()

    def test_duplicate_and_stale_rename_are_atomic_and_staff_cannot_manage_users(self):
        self.login(self.client)
        before = self.client.get('/review/profile').json()['user']
        duplicate = self.client.put('/review/account', headers=accounts.ORIGIN,
                                   json={'revision': before['revision'], 'username': 'TEST.ADMIN', 'name': 'Must not persist'})
        self.assertEqual(duplicate.status_code, 409, duplicate.text)
        self.assertEqual(self.client.get('/review/profile').json()['user'], before)
        good = self.client.put('/review/account', headers=accounts.ORIGIN,
                              json={'revision': before['revision'], 'username': 'staff.renamed', 'name': 'Renamed'})
        self.assertEqual(good.status_code, 200, good.text)
        stale = self.client.put('/review/account', headers=accounts.ORIGIN,
                               json={'revision': before['revision'], 'username': 'another.name', 'name': 'Stale'})
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(self.client.get('/review/profile').json()['user']['username'], 'staff.renamed')
        forbidden = self.client.put('/review/users/' + before['id'], headers=accounts.ORIGIN,
                                    json={'username': 'escape.name', 'name': 'Escalated', 'role': 'admin', 'active': True})
        self.assertEqual(forbidden.status_code, 403)

    def test_admin_member_rename_keeps_user_id_and_revokes_member_sessions(self):
        member = TestClient(main.app)
        self.login(member)
        old = member.get('/review/profile').json()['user']
        self.login(self.client, 'test.admin')
        response = self.client.put('/review/users/' + old['id'], headers=accounts.ORIGIN,
                                   json={'revision': old['revision'], 'username': 'admin.renamed.member',
                                         'name': 'Member new name', 'role': 'staff', 'active': True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(member.get('/review/profile').status_code, 401)
        new = next(u for u in self.client.get('/review/users').json()['users'] if u['id'] == old['id'])
        self.assertEqual((new['username'], new['role'], new['id']), ('admin.renamed.member', 'staff', old['id']))
        fresh = TestClient(main.app)
        self.assertEqual(fresh.post('/review/connect', headers=accounts.ORIGIN,
                                   json={'username': 'admin.renamed.member', 'password': accounts.PASSWORD}).status_code, 200)
