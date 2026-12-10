"""Release regression using real image bytes and the production Tesseract subprocess."""
import asyncio
import base64
import io
import shutil
import unittest

from PIL import Image, ImageDraw, ImageFont
import httpx
import test_api
import test_workbench
from app import document_reading, mail_sync, main
from app.mail_archive import MailArchive

SERIAL = 'BKX2a47280361597'
FILE = 'synthetic-about.jpeg'
THREAD = 'case02'
MESSAGE = 'message02'


def device_photo():
    """Store a portrait About screen sideways, with an unrelated auxiliary plane."""
    image = Image.new('RGB', (1120, 1450), '#36302d')
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 372, 1100, 1000), fill='#102b51')
    draw.rectangle((100, 464, 1040, 954), fill='#224b85')
    try:
        font = ImageFont.truetype('DejaVuSans.ttf', 28)
    except OSError:
        font = ImageFont.load_default(size=28)
    draw.text((495, 390), 'About', font=font, fill='white')
    labels = [('Brand Name', 'Ikarao'), ('Model Name', 'Ikarao X2'),
              ('Serial Number', SERIAL), ('App Version', '3.8.2'),
              ('Device Version', '1.4.1')]
    for i, (name, value) in enumerate(labels):
        y = 490 + 78 * i
        draw.text((130, y), name, font=font, fill='white')
        draw.text((650, y), value, font=font, fill='white')
        draw.line((130, y+49, 1010, y+49), fill='#5376a0')
    raw = image.transpose(Image.Transpose.ROTATE_90)
    exif = Image.Exif()
    exif[274] = 6
    out = io.BytesIO()
    raw.save(out, format='MPO', exif=exif, quality=94, save_all=True,
             append_images=[Image.new('RGB', (300, 240), 'gray')])
    return out.getvalue()


class AboutScreenRelease(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown

    async def replay(self):
        data = device_photo()
        with Image.open(io.BytesIO(data)) as photo:
            self.assertEqual((photo.format, photo.n_frames, photo.getexif()[274]), ('MPO', 2, 6))
        view = self.data
        view.update(thread_id=THREAD, subject='Device settings')
        turn = view['turns'][0]
        turn.update(id=MESSAGE, sender='case02@example.test', subject='Device settings', body='Here is the settings screen.',
                    attachments=[{'filename':FILE, 'mime_type':'image/jpeg'}])
        part = {'filename': FILE, 'mimeType': 'image/jpeg',
                'body': {'data': base64.urlsafe_b64encode(data).decode()}}
        raw = {'id': THREAD, 'messages': [{'id':MESSAGE, 'threadId':THREAD, 'payload':{'parts':[part]}}]}
        archive = mail_sync.store()
        archive.save(view, {'reply_state':'pending', 'customer':'case02@example.test',
                            'latest_customer_message_id':MESSAGE}, [], raw)
        old = {'message_id':MESSAGE, 'index':0, 'filename':FILE, 'mime_type':'image/jpeg',
               'status':'failed', 'retryable':False, 'text':'', 'error':'Synthetic previous OCR failure'}
        archive.save_message_reading(THREAD, document_reading.ENGINE, old)
        other = MailArchive(archive.path, 'other@example.test')
        other.save_message_reading(THREAD, document_reading.ENGINE, old)
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url='http://testserver',
                                     headers=test_api.HEADERS) as client:
            async def open_profile():
                resp = await client.get('/review/threads/'+THREAD+'/customer-profile')
                self.assertEqual(resp.status_code, 200, resp.text[:200])
                return resp.json()
            first = await open_profile()
            repairs = list(document_reading._photo_repairs.values())
            if repairs:
                await asyncio.wait_for(asyncio.gather(*repairs), 90)
            reopened = await open_profile()
            fields = reopened['profile']['product_summary']
            self.assertEqual(fields.get('serial_number'), SERIAL)
            self.assertIn('Break X2', fields.get('product',''))
            self.assertEqual(reopened['profile']['product_summary_sources']['serial_number']['message_id'], MESSAGE)
            rows = archive.message_readings(THREAD, document_reading.ENGINE)
            self.assertTrue(any(row.get('status')=='read' and SERIAL in row.get('text','') for row in rows))
            self.assertEqual(other.message_readings(THREAD, document_reading.ENGINE), [old])
            self.gmail.update_review_draft.assert_not_called()
            self.gmail.send_review_snapshot.assert_not_called()
            self.gmail.read_review_thread.assert_not_called()
            return first, reopened

    @unittest.skipUnless(shutil.which('tesseract'), 'production Tesseract binary required')
    def test_reopen_failed_phone_photo_through_profile(self):
        asyncio.run(self.replay())
