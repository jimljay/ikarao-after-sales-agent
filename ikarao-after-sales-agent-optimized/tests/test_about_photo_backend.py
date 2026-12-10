"""Synthetic phone About photo. No network, mailbox or private image fixture."""
import base64
import io
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

import test_api
import test_workbench
from app import document_reading as docs, image_evidence, mail_sync
from test_photo_serial import SerialPhoto as _Photo

SERIAL = 'GDS02c12345678901'


def about_mpo():
    # A phone stores the first frame sideways, followed by an unrelated gain map.
    display = Image.new('RGB', (1000, 480), 'white')
    draw = ImageDraw.Draw(display)
    font = ImageFont.load_default(size=36)
    rows = [('About', ''), ('Model Name', 'Ikarao S02'), ('Serial Number', SERIAL),
            ('Firmware version', 'V1.2.3')]
    for i, (label, value) in enumerate(rows):
        draw.text((40, 24 + 96*i), label, fill='black', font=font)
        draw.text((480, 24 + 96*i), value, fill='black', font=font)
    draw.rectangle((0, 0, 16, 16), fill='red')
    auxiliary = Image.new('RGB', (128, 80), 'gray')
    exif = Image.Exif()
    exif[274] = 6
    encoded = io.BytesIO()
    display.transpose(Image.Transpose.ROTATE_90).save(encoded, format='MPO', exif=exif,
        save_all=True, append_images=[auxiliary], quality=95)
    return encoded.getvalue()


class AboutPhoto(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    profile = _Photo.profile

    def test_legacy_failed_photo_reopened_in_profile_and_draft(self):
        file = dict(message_id='m-t1', filename='settings.jpeg', index=0, mime_type='image/jpeg')
        self.data['turns'][0].update(id='m-t1', body='Please help me with the trial shown on this unit.',
                                     attachments=[dict(filename=file['filename'], mime_type=file['mime_type'])])
        data = about_mpo()
        with Image.open(io.BytesIO(data)) as original:
            self.assertEqual((original.format, original.n_frames, original.getexif().get(274)), ('MPO', 2, 6))
        raw = {'messages': [{'id': 'm-t1', 'threadId': 't1', 'payload': {'parts': [
            {'filename': file['filename'], 'mimeType': file['mime_type'],
             'body': {'data': base64.urlsafe_b64encode(data).decode()}}]}}]}
        archive = mail_sync.store()
        archive.save(self.data, {'reply_state':'pending','customer':'alex@example.com'}, [], raw)
        old = {**file, 'status':'failed', 'error':'图片文字识别可信度过低，请人工核对。'}
        archive.save_message_reading('t1', docs.ENGINE, old)

        def ocr(png):
            with Image.open(io.BytesIO(png)) as upright:
                self.assertEqual(upright.size, (1000, 480))
                r, g, b = upright.getpixel((7,7))
                self.assertTrue(r > 180 and g < 80 and b < 80)
            return docs._ocr_result([
                {'text':'noise', 'confidence':0.0}, {'text':'Model Name Ikarao S02', 'confidence':.96},
                {'text':'Serial Number '+SERIAL, 'confidence':.91}], 'tesseract')

        with patch.object(docs, 'ocr_image', side_effect=ocr) as adapter:
            result = self.profile()
            if result['inquiry'].get('sn_reading_pending'):
                result = self.profile()
            again = self.profile()
        adapter.assert_called_once()
        self.assertEqual(result['profile']['product_summary']['serial_number'], SERIAL)
        self.assertIn('Shell S2', result['inquiry']['models'])
        self.assertEqual(result['profile']['revision'], again['profile']['revision'])
        self.assertEqual(result['profile']['product_summary_sources']['serial_number']['message_id'], 'm-t1')
        draft = docs.available_for_draft(dict(self.data, attachments=[file], attachment_readings=[old]))
        reading, = draft['attachment_readings']
        self.assertEqual((reading['status'], reading['pages_read'], reading['pages']), ('read', 1, 1))
        self.assertEqual({f['value'] for f in draft['image_evidence']['facts']}, {SERIAL, 'Shell S2'})
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_brand_model_requires_valid_code_and_local_confidence(self):
        row = docs._ocr_result([{'text':'Zoom X2', 'confidence':.99}, {'text':'Ikarao X9', 'confidence':.98},
                                {'text':'Ikarao X02', 'confidence':.42}], 'tesseract')
        evidence = image_evidence.local({**row, 'status':'read'})['image_evidence']
        self.assertEqual(evidence['facts'], [])
        self.assertEqual([f['value'] for f in evidence['candidates']], ['Break X2'])


# Only borrow the profile helper, avoid rediscovering its source TestCase.
del _Photo
