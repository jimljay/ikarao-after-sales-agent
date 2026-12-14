"""The browser outbox uses only synthetic data, with the normal edit ACL and send fence."""
import unittest
from unittest.mock import patch
from tests import test_api, test_workbench
from app import feature_routes

class AutosaveRoutes(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown

    def test_upload_replay_and_author(self):
        route='/review/drafts/r1/uploads?filename=offline.txt'
        headers={**test_api.HEADERS,'X-Upload-Request':'3302851e-6e23-4eb4-bf41-72381c9ba7b0','X-Workbench-Actor':'operator'}
        denied=self.client.post(route,headers={**headers,'X-Workbench-Actor':'other'},content=b'Synthetic')
        self.assertEqual(denied.status_code,403)
        first=self.client.post(route,headers=headers,content=b'Synthetic')
        second=self.client.post(route,headers=headers,content=b'Synthetic')
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(second.status_code,200,second.text)
        self.assertEqual(first.json()['id'],second.json()['id'])
        self.assertEqual(len(feature_routes.store().upload_rows('r1')),1)

    def test_terminal_receipts_block_autosave_before_gmail(self):
        headers={**test_api.HEADERS,'X-Workbench-Actor':'operator'}
        for state in ('sending','unknown','sent'):
            with self.subTest(state=state),patch('app.operations.OperationsStore.human_send_status',return_value={'state':state}):
                result=self.client.put('/review/drafts/r1',headers=headers,json={'revision':test_workbench.REV,'body':'Local edit'})
                self.assertEqual(result.status_code,409,result.text)
                self.assertEqual(result.headers.get('X-Send-State'),state)
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_draft.assert_not_called()

    def test_partial_working_text_requires_matching_actor_and_version(self):
        headers={**test_api.HEADERS,'X-Workbench-Actor':'operator'}
        slot='9ab15029-2933-43db-b118-fccd87713a31'
        key='e4fd5f65-0e48-4ffc-beb7-a1d719ddb888'
        new='56529d6d-af4e-4f53-b35b-31ddfc8771ee'
        path='/review/working-text/'+slot
        data=dict(edit_id=key,body='',cc='unfinished')
        for _ in range(2):
            self.assertEqual(self.client.put(path,headers=headers,json=data).status_code,200)
        self.assertEqual(self.client.get(path,headers=headers).json()['cc'],'unfinished')
        self.assertEqual(self.client.get(path,headers={**headers,'X-Workbench-Actor':'other'}).status_code,403)
        self.assertEqual(self.client.put(path,headers=headers,json={**data,'edit_id':new}).status_code,409)
        self.assertEqual(self.client.put(path,headers=headers,json={**data,'previous':key,'edit_id':new}).status_code,200)
        self.assertFalse(self.client.delete(path+'?edit='+key,headers=headers).json()['removed'])
        self.assertTrue(self.client.delete(path+'?edit='+new,headers=headers).json()['removed'])
        self.gmail.update_review_draft.assert_not_called()
