"""Synthetic phone About photo. No network, mailbox or private image fixture."""
import asyncio
import base64
import io
import unittest
from unittest.mock import call, patch

from PIL import Image, ImageDraw, ImageFont, ImageOps

import test_api
import test_workbench
from app import document_reading as docs, feature_routes, image_evidence, mail_sync, review_attachments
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

    def test_scoped_attachment_retry_enriches_only_requested_file(self):
        other = dict(filename='other.png', mime_type='image/png')
        target = dict(filename='target.png', mime_type='image/png')
        first, = self.data['turns']
        first.update(id='m-t1', attachments=[other, target])
        self.data['turns'].append({**first, 'id': 'm-t2', 'attachments': [other, other]})
        requested = dict(**target, message_id='m-t1', index=1)
        reading = dict(**requested, status='read')

        with (patch.object(feature_routes, 'customer_view', wraps=feature_routes.customer_view) as customer_view,
              patch.object(docs, 'profile_readings', return_value=([], False)) as profile_readings,
              patch.object(docs, 'enrich', return_value={'attachment_readings': [reading]}) as enrich):
            response = self.client.post('/review/threads/t1/retry-attachments', headers=test_api.HEADERS,
                                        json={'confirmed': True, 'message_id': 'm-t1', 'index': 1})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'attachment_readings': [reading]})
        customer_view.assert_awaited_once_with('t1', include_readings=False, stored_only=False)
        profile_readings.assert_not_called()
        enrich.assert_awaited_once()
        self.assertEqual(enrich.await_args.args[0]['attachments'], [requested])

    def test_attachment_retry_rejects_index_without_message_id(self):
        with patch.object(docs, 'enrich') as enrich:
            response = self.client.post('/review/threads/t1/retry-attachments', headers=test_api.HEADERS,
                                        json={'confirmed': True, 'index': 0})

        self.assertEqual(response.status_code, 422, response.text)
        enrich.assert_not_called()

    def test_scoped_attachment_retry_returns_not_found_for_missing_pair(self):
        self.data['turns'][0].update(id='m-t1', attachments=[dict(filename='photo.png', mime_type='image/png')])
        with patch.object(docs, 'enrich') as enrich:
            response = self.client.post('/review/threads/t1/retry-attachments', headers=test_api.HEADERS,
                                        json={'confirmed': True, 'message_id': 'm-t1', 'index': 1})

        self.assertEqual(response.status_code, 404, response.text)
        enrich.assert_not_called()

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

    def test_v2_local_reread_preserves_vision_and_draft_use(self):
        archive = mail_sync.store()
        file = dict(message_id='m-t1', filename='settings.jpeg', index=0, mime_type='image/jpeg')
        source = dict(message_id='m-t1', index=0)
        vision_fact = dict(field='appearance', value='display', method='vision', **source)
        vision_candidate = dict(field='appearance', value='power light on', method='vision', **source)
        legacy = dict(**file, status='read', kind='image', image_engine='image-observations-v1',
                      used_for_draft=True, image_used_facts=[vision_fact],
                      image_evidence=dict(kind='about', status='partial', limitations='', methods=['ocr', 'vision'],
                                          facts=[vision_fact], candidates=[vision_candidate]))
        archive.save_message_reading('t1', docs.ENGINE, legacy)

        ocr = docs._ocr_result([{'text': 'Model Name Ikarao S02', 'confidence': .96}], 'tesseract')
        with patch.object(docs, 'ocr_image', return_value=ocr) as adapter:
            result = docs.inspect_files(self.data, [{**file, 'data': about_mpo()}], archive=archive)

        adapter.assert_called_once()
        returned, = result['attachment_readings']
        stored, = archive.message_readings('t1', docs.ENGINE)
        for location, row in [('returned', returned), ('archived', stored)]:
            with self.subTest(location=location):
                self.assertEqual(row['image_engine'], docs.IMAGE_ENGINE)
                self.assertIs(row['used_for_draft'], True)
                self.assertEqual(row['image_used_facts'], [vision_fact])
                evidence = row['image_evidence']
                self.assertCountEqual(evidence['methods'], ['ocr', 'vision'])
                self.assertCountEqual(evidence['facts'], [
                    vision_fact, dict(field='product', value='Shell S2', method='ocr', **source)])
                self.assertEqual(evidence['candidates'], [vision_candidate])

    def test_profile_image_upgrade_backs_off_after_missing_bytes_or_decode_failure(self):
        archive = mail_sync.store()
        missing = dict(filename='missing.jpeg', mime_type='image/jpeg')
        corrupt = dict(filename='corrupt.jpeg', mime_type='image/jpeg')
        corrupt_bytes = b'not a JPEG'
        latest = self.data['turns'][0]
        latest.update(id='m-t1', attachments=[missing, corrupt])
        raw = {'messages': [{'id': 'm-t1', 'threadId': 't1', 'payload': {'parts': [
            {'filename': missing['filename'], 'mimeType': missing['mime_type'],
             'body': {'attachmentId': 'remote-only'}},
            {'filename': corrupt['filename'], 'mimeType': corrupt['mime_type'],
             'body': {'data': base64.urlsafe_b64encode(corrupt_bytes).decode()}}]}}]}
        archive.save(self.data, {'reply_state': 'pending', 'customer': 'alex@example.com'}, [], raw)
        legacy = [dict(**file, message_id='m-t1', index=index, status='read', kind='image',
                       image_engine='image-observations-v1') for index, file in enumerate(latest['attachments'])]
        for row in legacy:
            archive.save_message_reading('t1', docs.ENGINE, row)

        now = 1_700_000_000
        with (patch.object(docs, 'time', return_value=now) as clock,
              patch.object(review_attachments, 'cached_attachment',
                           wraps=review_attachments.cached_attachment) as cache_lookup,
              patch.object(docs, 'read_document', wraps=docs.read_document) as decode,
              patch.object(docs, 'ocr_image') as ocr,
              patch('app.main.get_gmail_client') as gmail):
            async def check_backoff():
                rows, pending = await docs.profile_readings(archive, self.data, latest)
                while pending:
                    rows, pending = await docs.profile_readings(archive, self.data, latest)
                expected = [{**row, 'image_upgrade_retry_after': now + 300} for row in legacy]
                self.assertEqual(rows, expected)
                self.assertEqual(archive.message_readings('t1', docs.ENGINE), expected)
                self.assertEqual(cache_lookup.call_args_list, [
                    call(archive.mailbox, 't1', 'm-t1', 0), call(archive.mailbox, 't1', 'm-t1', 1)])
                decode.assert_called_once_with(corrupt_bytes, corrupt['filename'], corrupt['mime_type'])

                cache_lookup.reset_mock()
                decode.reset_mock()
                clock.return_value = now + 1
                self.assertEqual(await docs.profile_readings(archive, self.data, latest), (expected, False))
                cache_lookup.assert_not_called()
                decode.assert_not_called()

            asyncio.run(asyncio.wait_for(check_backoff(), timeout=5))

        ocr.assert_not_called()
        gmail.assert_not_called()

    def test_brand_model_requires_valid_code_and_local_confidence(self):
        row = docs._ocr_result([{'text':'Zoom X2', 'confidence':.99}, {'text':'Ikarao X9', 'confidence':.98},
                                {'text':'Ikarao X02', 'confidence':.42}], 'tesseract')
        evidence = image_evidence.local({**row, 'status':'read'})['image_evidence']
        self.assertEqual(evidence['facts'], [])
        self.assertEqual([f['value'] for f in evidence['candidates']], ['Break X2'])


class ImageDecoding(unittest.TestCase):
    def test_frame_count_rejects_two_frame_gif_with_limit_of_one(self):
        with (io.BytesIO() as encoded,
              Image.new('RGB', (2, 2), 'red') as first,
              Image.new('RGB', (2, 2), 'blue') as second):
            first.save(encoded, format='GIF', save_all=True, append_images=[second])
            encoded.seek(0)
            with Image.open(encoded) as image:
                self.assertEqual(image.n_frames, 2)
                with self.assertRaises(docs.DocumentError):
                    docs._image_frame_count(image, 1)

    def test_rgb_composites_transparency_on_white_when_exif_is_corrupt(self):
        with Image.new('RGBA', (2, 1), (0, 0, 0, 0)) as image:
            image.putpixel((1, 0), (10, 20, 30, 255))
            image.info['exif'] = b'Exif\x00\x00bad TIFF header'
            with image.copy() as corrupt:
                with self.assertRaises(SyntaxError):
                    ImageOps.exif_transpose(corrupt)

            with docs._image_rgb(image) as rgb:
                self.assertEqual(rgb.mode, 'RGB')
                self.assertEqual(rgb.getpixel((0, 0)), (255, 255, 255))
                self.assertEqual(rgb.getpixel((1, 0)), (10, 20, 30))


# Only borrow the profile helper, avoid rediscovering its source TestCase.
del _Photo
