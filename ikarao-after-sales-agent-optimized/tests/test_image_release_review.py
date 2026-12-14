"""No client mail, no outside services. Paired recognition failure and in-flight profile/draft."""
import asyncio, unittest
from types import SimpleNamespace
from unittest.mock import patch
from app import document_reading as docs, main, paddle_evidence as pe

class LinuxPair(unittest.IsolatedAsyncioTestCase):
    async def test_reuse_specific_profile_work_before_draft(self):
        events=[]
        ctx={'thread_id':'same','attachments':[{'message_id':'m1'}]}
        async def other():
            await asyncio.sleep(5)
        async def repair():
            await asyncio.sleep(.03)
            events.append('read')
        async def enrich(context):
            events.append('enrich')
            return dict(attachment_readings=[])
        same=asyncio.create_task(repair())
        foreign=asyncio.create_task(other())
        jobs={('x','my.box','same','m1'):same, ('x','their.box','same','m1'):foreign,
              ('x','my.box','different','m1'):foreign,('x','my.box','same','m2'):foreign}
        with patch.object(docs,'_photo_repairs',jobs),patch.object(docs,'enrich',side_effect=enrich), \
                patch.object(pe,'enabled',return_value=True),patch.object(main,'get_settings',return_value=SimpleNamespace(support_email='my.box')), \
                patch('app.mail_sync.store'):
            await asyncio.wait_for(docs.finish_draft_readings(ctx),1)
            self.assertEqual(events,['read','enrich'])
            self.assertFalse(foreign.done())
        foreign.cancel()
    def test_both_and_independent_partial_returns(self):
        sn='GDX1b63872590184'
        row=dict(status='read',text='Serial Number: '+sn,kind='image',engine='tesseract')
        for keys in [('text','layout'),('layout',),('text',),()]:
            result={k:[('Serial Number: '+sn,.997 if k=='text' else None)] for k in keys}
            with patch.dict('os.environ',PADDLE_LOCAL_PAIR='1'),patch.object(pe,'infer',return_value=result) as spy:
                actual=pe.combine(b'pixels',row)
                spy.assert_called_once_with(b'pixels','pair')
                self.assertIn(sn,actual['text'])
                self.assertEqual(actual['paddle_passes'],{b:'read' if b in keys else 'unavailable' for b in ('text','layout')})
