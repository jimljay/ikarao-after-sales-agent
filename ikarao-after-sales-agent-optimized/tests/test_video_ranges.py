"""Exercise authenticated incoming video playback with synthetic bytes only."""
import asyncio
import base64
import os
import tempfile
from unittest.mock import MagicMock, patch
import unittest

import test_api
import test_workbench
from app import video_preview


class VideoRanges(unittest.TestCase):
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    ready = test_api.TestAPI.ready
    url = '/review/threads/synthetic-video/messages/synthetic/attachments/0?inline_video=true'

    def test_ranges_reuse_original_and_validate(self):
        video_preview._cache.clear()
        data = bytes(range(256))*5001
        self.gmail.read_workbench_attachment = MagicMock(return_value={
            'filename':'test.mp4','mime_type':'video/mp4','data':data})
        def get(headers):
            return self.client.get(self.url, headers={**test_api.HEADERS, **headers})
        for requested, start, stop in [('0-',0,video_preview.BLOCK),('750000-750511',750000,750512),
                                       ('-19',len(data)-19,len(data)),('300000-1000000',300000,1000001)]:
            response = get({'Range':'bytes='+requested})
            self.assertEqual(response.status_code,206)
            self.assertEqual(response.headers['Content-Range'],f'bytes {start}-{stop-1}/{len(data)}')
            self.assertEqual(response.content,data[start:stop])
        self.assertEqual(get({'If-None-Match':response.headers['etag']}).status_code,304)
        self.assertEqual(get({'Range':'bytes=5-9','If-Range':'"outdated"'}).content,data)
        for invalid in ['bytes=-0','bytes=9999999-','bytes=20-10','bytes=','bytes=1,2']:
            rejected = get({'Range':invalid})
            self.assertEqual(rejected.status_code,416)
            self.assertEqual(rejected.headers['Content-Range'],f'bytes */{len(data)}')
        self.gmail.read_workbench_attachment.assert_called_once()
        self.assertEqual(get({}).content,data)
        self.client.cookies.clear()
        self.assertIn(self.client.get(self.url,headers={'Range':'bytes=0-'}).status_code,(401,403))

    def test_after_memory_eviction_disk_cache_avoids_a_second_gmail_download(self):
        from app.review_attachments import read_attachment
        backend = MagicMock()
        backend.support_email = 'test@example.invalid'
        api = backend.service.users.return_value.messages.return_value
        api.get.return_value.execute.return_value = {
            'id':'synthetic','threadId':'synthetic-video','payload':{'parts':[{
                'filename':'sample.mp4','mimeType':'video/mp4','body':{'attachmentId':'attached','size':2048}}]}}
        data = bytes(range(256))*8
        api.attachments.return_value.get.return_value.execute.return_value = {
            'data':base64.urlsafe_b64encode(data).decode()}
        self.gmail.read_workbench_attachment = lambda *args:read_attachment(backend,*args)
        video_preview._cache.clear()
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ,{'MAIL_ATTACHMENT_CACHE_DIR':folder}):
            for start in (10,40,1500):
                video_preview._cache.clear()
                response = self.client.get(self.url,headers={**test_api.HEADERS,'Range':f'bytes={start}-{start+9}'})
                self.assertEqual(response.status_code,206)
                self.assertEqual(response.content,data[start:start+10])
            api.attachments.return_value.get.assert_called_once()
            api.get.assert_called_once()

    def test_concurrent_ranges_only_share_the_same_mailbox(self):
        calls = []
        async def run():
            async def reader(box):
                calls.append(box)
                await asyncio.sleep(.01)
                return {'mime_type':'video/webm','data':box.encode()}
            keys = ['box-A','box-B','box-A','box-B','box-A']
            async def one(box):
                data, _, _ = await video_preview.source((box,'thread','message',0), lambda: reader(box))
                self.assertEqual(data,box.encode())
            await asyncio.gather(*(one(box) for box in keys))
        video_preview._cache.clear()
        asyncio.run(run())
        self.assertCountEqual(calls,['box-A','box-B'])
