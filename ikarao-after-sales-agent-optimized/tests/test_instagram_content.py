import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.instagram_content import kinds
from app.meta_messaging import message_refs
from app.operations import OperationsStore
from app.social_inbox import digest, save_message
from scripts.import_meta_history import convert


class InstagramContent(unittest.TestCase):
    def test_graph_projection(self):
        common = dict(id='m', created_time='2026-12-15T10:00:00Z',
                      **{'from': {'id':'peer'}, 'to': {'data':[{'id':'brand'}]}})
        for payload, expected in [
            ({'story':{'mention':{'id':'s'}}}, ['story_mention']),
            ({'story':{'reply_to':{'id':'s'}}}, ['story_reply']),
            ({'attachments':{'data':[{'image_data':{'id':'s'}}, {'mime_type':'video/mp4'}]}}, ['image','video']),
            ({'attachments':{'data':[{'generic_template':{'id':'s'}}]}}, ['template']),
            ({'is_unsupported':True}, ['unsupported']), ({}, []),
        ]:
            with self.subTest(expected=expected):
                record = convert('instagram','brand','page',{**common, **payload})
                self.assertEqual(record['content_types'],expected)
                self.assertEqual(record['text'],'')

    def test_real_time_replay_and_withdrawal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OperationsStore('sqlite',str(Path(tmp)/'test.db'))
            self.addCleanup(store.close)
            from app.meta_messaging import ASSETS
            def event(payload):
                body = {'object':'instagram','entry':[{'id':'brand','messaging':[
                    {'sender':{'id':'peer'},'recipient':{'id':'brand'},'timestamp':10,
                     'message':{'mid':'m',**payload}}]}]}
                with patch.dict(os.environ,{ASSETS['instagram']:'brand'}):
                    save_message(store,next(message_refs(body)))
            thread_id = digest('instagram','brand','peer')
            def message():
                return store.get('social-message:'+digest(thread_id,'m'))
            event({})
            self.assertEqual(message()['content_types'],['unknown'])
            event({'reply_to':{'story':{'id':'s'}}})
            self.assertEqual(message()['content_types'],['story_reply'])
            thread = store.get('social-thread:'+thread_id)
            self.assertEqual(thread['last_message'],'快拍回复')
            event({'reply_to':{'story':{'id':'s'}}})
            self.assertEqual(store.get('social-thread:'+thread_id)['message_version'],thread['message_version'])
            event({'is_deleted':True})
            event({'attachments':[{'type':'story_mention'}]})
            self.assertTrue(message()['withdrawn'])
            self.assertEqual(message()['content_types'],[])
