import os
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from fastapi.responses import Response
from app import instagram_media as media, social_inbox as inbox
from tests import test_meta_messaging as meta_tests


class MediaPreview(unittest.TestCase):
    def setUp(self):
        fixture = meta_tests.MetaConnection()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.client, self.store = fixture.client, fixture.db
        self.thread = inbox.digest('instagram','ig1','visitor')
        self.base = '/review/social/threads/'+self.thread
        self.record = dict(channel='instagram',asset_id='ig1',peer_id='visitor',direction='inbound',
                           message_id='webhook-mid',timestamp_ms=1767000000123,attachment_types=['image'])
        inbox.save_message(self.store,self.record)
        self.url = self.base+'/media/'+inbox.digest(self.thread,'webhook-mid')
        media._cache.clear()
        self.addCleanup(media._cache.clear)
        for name,value in [('configuration',('app','cfg','ig1','v27.0','callback')),
                          ('active_grant',{'app':'app','asset':'ig1','cipher':'fixture'}),
                          ('token_for','fixture')]:
            self.enterContext(patch.object(media.ig,name,return_value=value))
        self.get = self.enterContext(patch.object(media.ig,'graph',side_effect=self.graph))
        self.remote = dict(id='official-mid',created_time='2025-12-29T08:00:00+00:00',
                           **{'from':{'id':'visitor'},'to':{'data':[{'id':'ig1'}]}})
        from datetime import datetime,timezone
        self.remote['created_time']=datetime.fromtimestamp(self.record['timestamp_ms']//1000,timezone.utc).isoformat()
        self.messages=[self.remote]
        self.attachment={'image_data':{'url':'https://lookaside.fbsbx.com/img?private=secret',
                                                  'preview_url':'https://cdn.example.fbcdn.net/thumb?sig=test'}}

    def graph(self,version,method,path,params,token):
        self.assertEqual((version,method,token),('v27.0','GET','fixture'))
        if path=='ig1/conversations':
            return {'data':[{'id':'conv','participants':{'data':[{'id':'ig1'},{'id':'visitor'}]}}]}
        if path=='conv/messages':
            return {'data': self.messages}
        self.assertEqual(path,'official-mid')
        return {**self.remote,'attachments':{'data':[self.attachment]}}

    def test_manifest_and_binary_are_scoped(self):
        manifest = self.client.get(self.url).json()
        self.assertNotIn('https:', str(manifest))
        item = manifest['items'][0]
        self.assertTrue(item['thumbnail'])
        self.assertEqual(item['kind'],'image')
        self.assertEqual(self.client.get(self.url.replace(self.thread,'0'*64)).status_code,404)
        path = self.url+'/'+item['ref']+'/thumbnail?viewer='+manifest['viewer']
        with patch.object(media,'serve',return_value=Response(b'fixture',media_type='image/jpeg')) as stream:
            self.assertEqual(self.client.get(path).content,b'fixture')
            self.assertEqual(self.client.get(path.replace(manifest['viewer'],'wrong')).status_code,403)
            self.assertEqual(stream.call_count,1)
            inbox.save_message(self.store,{**self.record,'withdrawn':True})
            self.assertEqual(self.client.get(path).status_code,404)
            self.assertEqual(stream.call_count,1)

    def test_ephemeral_and_mixed_never_query_graph(self):
        record={**self.record,'message_id':'limited','attachment_types':['ephemeral','image']}
        inbox.save_message(self.store,record)
        rows=self.client.get(self.base).json()['messages']
        limited=next(m for m in rows if m['id']=='limited')
        self.assertTrue(limited['limited_media'])
        self.assertNotIn('media_ref',limited)
        url=self.base+'/media/'+inbox.digest(self.thread,'limited')
        self.assertEqual(self.client.get(url).status_code,404)
        self.get.assert_not_called()

    def test_fail_closed_when_ambiguous(self):
        self.messages.append({**self.remote,'id':'other'})
        self.assertEqual(self.client.get(self.url).status_code,424)
        self.assertFalse(any(c.args[2]=='official-mid' for c in self.get.call_args_list))
        self.messages.pop()
        media._cache.clear()
        inbox.save_message(self.store,{**self.record,'message_id':'second-local'})
        self.assertEqual(self.client.get(self.url).status_code,424)

    def test_cached_alias_rechecks_new_same_second_message(self):
        self.assertEqual(self.client.get(self.url).status_code,200)
        inbox.save_message(self.store,{**self.record,'message_id':'late-arrival'})
        self.assertEqual(self.client.get(self.url).status_code,424)

    def test_foreign_media_and_expired_grant(self):
        self.attachment['image_data']['url']='https://lookaside.fbsbx.com.example.net/image'
        self.assertEqual(self.client.get(self.url).status_code,424)
        with patch.object(media.ig,'active_grant',return_value={'asset':'other','app':'app'}):
            self.assertEqual(self.client.get(self.url).status_code,403)

    def test_stream_range_and_redirect(self):
        response=MagicMock()
        response.status=206
        headers={'Content-Length':'3','Content-Range':'bytes 0-2/10','Content-Type':'video/mp4'}
        response.getheader.side_effect=lambda k,default=None:headers.get(k,default)
        with patch.object(media.http.client,'HTTPSConnection') as connect:
            conn=connect.return_value
            conn.getresponse.return_value=response
            result=media.serve('https://lookaside.fbsbx.com/x','video','bytes=0-2')
            self.assertEqual(result.status_code,206)
            self.assertEqual(result.headers['cache-control'],'private, no-store')
            self.assertEqual(conn.request.call_args.kwargs['headers'],{'Range':'bytes=0-2','Accept':'video/*'})
            response.status=302
            headers['Location']='https://unrelated.example/file'
            with self.assertRaises(HTTPException):
                media.serve('https://lookaside.fbsbx.com/x','image',None)
            self.assertEqual(connect.call_count,2)
