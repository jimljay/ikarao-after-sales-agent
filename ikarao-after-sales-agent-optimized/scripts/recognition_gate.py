"""Run only in the networkless, disposable candidate image via upgrade_ecs.py."""
import asyncio
import base64
import io
from collections import Counter
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from PIL import Image, ImageDraw, ImageFont
import zxingcpp as zx


def jpeg(image, *, sideways=False):
    out = io.BytesIO()
    exif = Image.Exif()
    if sideways:
        image = image.transpose(Image.Transpose.ROTATE_90)
        exif[274] = 6
    image.convert('RGB').save(out, format='JPEG', exif=exif, quality=94)
    return out.getvalue()


def about(token, *, small=False, model=False):
    screen = Image.new('RGB', (1120, 1450), '#36302d')
    draw = ImageDraw.Draw(screen)
    draw.rectangle((20, 372, 1100, 1000), fill='#102b51')
    draw.rectangle((100, 464, 1040, 954), fill='#224b85')
    size = 22 if small else 28
    try:
        font = ImageFont.truetype('DejaVuSans.ttf', size)
    except OSError:
        font = ImageFont.load_default(size=size)
    draw.text((495, 390), 'About', font=font, fill='white')
    rows = [('Brand Name', 'Ikarao'), ('Serial Number', token),
            ('App Version', '3.8.2'), ('Device Version', '1.4.1')]
    if model:
        rows.insert(1, ('Model Name', 'Ikarao X2'))
    for index, (key, value) in enumerate(rows):
        y = 490 + 78 * index
        draw.text((130, y), key, font=font, fill='white')
        draw.text((650, y), value, font=font, fill='white')
        draw.line((130, y+49, 1010, y+49), fill='#5376a0')
    if model:
        exif = Image.Exif()
        exif[274] = 6
        out = io.BytesIO()
        screen.transpose(Image.Transpose.ROTATE_90).save(
            out, format='MPO', exif=exif, quality=94, save_all=True,
            append_images=[Image.new('RGB', (300, 240), 'gray')])
        return out.getvalue()
    return jpeg(screen, sideways=small)


def label(token, angle):
    code = zx.create_barcode(token, zx.BarcodeFormat.Code128).to_image(scale=3)
    bars = Image.frombytes('L', (code.shape[1], code.shape[0]), bytes(code))
    sheet = Image.new('L', (880, 560), 255)
    sheet.paste(bars, (100, 170))
    ImageDraw.Draw(sheet).text((140, 334), 'SN: ' + token, fill=0, font=ImageFont.load_default(size=28))
    return jpeg(sheet.rotate(angle, expand=True, fillcolor=20, resample=Image.Resampling.BICUBIC))


def wide_label(token):
    bars = zx.create_barcode(token,zx.BarcodeFormat.Code128).to_image(scale=4)
    raster = Image.frombytes('L',(bars.shape[1],bars.shape[0]),bytes(bars))
    sheet = Image.new('L',(4000,1848),102)
    x=2010
    y=700
    draw=ImageDraw.Draw(sheet)
    draw.rectangle((x-50,y-100,x+raster.width+50,y+raster.height+110),fill=255)
    sheet.paste(raster,(x,y))
    draw.text((x+95,y+raster.height+8),'SN: '+token,fill=0,font=ImageFont.load_default(size=46))
    exif=Image.Exif()
    exif[274]=3
    out=io.BytesIO()
    sheet.transpose(Image.Transpose.ROTATE_180).save(out,format='JPEG',quality=94,exif=exif)
    return out.getvalue()


async def select_current_facts(**kwargs):
    # Stand in for remote topic selection only. No expected values enter this answer.
    data = json.loads(kwargs['user_prompt'])
    return SimpleNamespace(raw_text=json.dumps(dict(models=[], issue='help', reason='current mail',
                                                    fact_ids=list(data['facts']))))


async def exercise(client, archive, case, *, subject='Speaker question', body='Can you help?',
                   photos=(), serial='', order='', manual=False, conflict=False, barcode=False,
                   verify_paddle=True):
    from app import document_reading as docs, mailboxes, main, stored_mail
    from app.gmail_client import GmailServiceClient
    email = case + '@example.test'
    mid = 'msg-' + case
    parts, attachments = [], []
    for index, data in enumerate(photos):
        name = f'picture-{index}.jpg'
        attachments.append(dict(filename=name, mime_type='image/jpeg'))
        parts.append(dict(filename=name, mimeType='image/jpeg',
                          body={'data': base64.urlsafe_b64encode(data).decode()}))
    turn = dict(id=mid, role='customer', sender=email, subject=subject, body=body, attachments=attachments,
                received_ms=int(time.time()*1000))
    view = dict(thread_id=case, subject=subject, turns=[turn], latest_customer_message_id=mid)
    raw = {'id':case, 'messages':[dict(id=mid, threadId=case, payload={'parts':parts})]}
    archive.save(view, dict(reply_state='pending', customer=email, latest_customer_message_id=mid), [], raw)
    if case == 'legacy-mpo':
        archive.save_message_reading(case, docs.ENGINE, dict(
            message_id=mid, index=0, filename=attachments[0]['filename'], mime_type='image/jpeg',
            status='failed', retryable=False, text='', error='Synthetic legacy reading'))
    path = '/review/threads/' + case + '/customer-profile'

    async def open_profile():
        response = await client.get(path)
        response.raise_for_status()
        return response.json()

    initial = await open_profile()
    if stored_mail.enabled():
        if docs._photo_repairs:
            raise ValueError('profile browsing started external or OCR work')
        if not await asyncio.to_thread(stored_mail.process,archive,queue_chinese=False):
            raise ValueError('stored text worker did not claim this case')

        async def prepare_candidate():
            # Each synthetic case represents a separate tick after the mailbox budget has elapsed.
            with archive.connection() as db:
                db.execute('DELETE FROM mail_history_summary_budget WHERE mailbox=? AND priority=?',
                           (archive.mailbox,stored_mail.PROFILE_BUDGET))
            await stored_mail.enrich_profile(archive)
            return True

        await mailboxes.each(prepare_candidate)
        if not photos:
            initial = await open_profile()
    if docs._photo_repairs:
        await asyncio.wait_for(asyncio.gather(*list(docs._photo_repairs.values())), 300)
    profile = await open_profile()
    readings = archive.message_readings(case, docs.ENGINE)
    problems = []
    if verify_paddle and photos and case != 'broken-photo':
        for row in readings:
            passes = row.get('paddle_passes', {})
            for branch in ('text', 'layout'):
                if passes.get(branch) not in ('read', 'empty'):
                    problems.append('missing-' + branch)
    if photos and case != 'broken-photo' and any(r.get('status') != 'read' for r in readings):
        problems.append('unread-photo')
    if case == 'broken-photo' and not any(r.get('status') == 'failed' for r in readings):
        problems.append('expected-decode-failure')
    if len(readings) != len(photos):
        problems.append('attachment-count')
    if barcode and not any(r.get('verified_code128') == serial for r in readings):
        problems.append('barcode-not-verified')
    if conflict and not (profile['inquiry'].get('sn_conflict') or
                         'serial_number' in profile['profile']['ambiguous_fields']):
        problems.append('missing-conflict')
    def compare(row, expected_sn, expected_order):
        summary = row['profile']['product_summary']
        for key, expected in [('serial_number', expected_sn), ('order_number', expected_order)]:
            actual = summary.get(key) or ''
            if actual != expected:
                problems.append(key + ('-wrong' if actual else '-missing'))
    if not photos:
        compare(initial, serial, order)
    compare(profile, serial, order)
    if manual:
        serial, order = 'GDX2b63527941836', 'IKA782913'
        response = await client.put(path, json=dict(email=email, confirmed=True,
            fields=dict(serial_number=serial, order_number=order),
            revision=profile['profile']['revision'], inquiry_revision=profile['inquiry']['revision']))
        response.raise_for_status()
    compare(await open_profile(), serial, order)
    if case == 'same-device':
        # Replay the real retry endpoint, substituting only Gmail's raw message response.
        gmail = object.__new__(GmailServiceClient)
        gmail.support_email = 'support@example.test'
        gmail._document_reader = gmail
        gmail.service = MagicMock()
        gmail.service.users().messages().get().execute.return_value = raw['messages'][0]
        with patch.object(main, 'get_gmail_client', return_value=gmail):
            retry = await client.post('/review/threads/' + case + '/retry-attachments', json={'confirmed': True})
        retry.raise_for_status()
        rows = retry.json()['attachment_readings']
        if len(rows) != len(photos) or not all(r.get('status') == 'read' for r in rows):
            problems.append('retry-unread')
        compare(await open_profile(), serial, order)
    if problems:
        raise ValueError(','.join(sorted(set(problems))))


async def run():
    if os.environ.get('IKARAO_ISOLATED_GATE') != '1' or any(Path('/app/.data').iterdir()):
        raise RuntimeError('Requires an empty disposable data directory')
    if not Path('/app/scripts/sync_zoom_user_history.py').is_file():
        raise RuntimeError('Missing 802 history sync worker in candidate image')
    logging.disable(logging.WARNING)
    os.environ.update(CRON_SHARED_SECRET=secrets.token_hex(32), SUPPORT_EMAIL='support@example.test',
                      GMAIL_CLIENT_ID='fixture', GMAIL_CLIENT_SECRET='fixture', GMAIL_REFRESH_TOKEN='fixture',
                      LLM_API_KEY='fixture', WORKER_ENABLED='false')
    from app import main, mail_sync, paddle_evidence
    from app.version import VERSION
    if VERSION != os.environ['GATE_VERSION']:
        raise RuntimeError('Unexpected candidate version')
    require_paddle = os.environ.get('GATE_REQUIRE_PADDLE', '1') != '0'
    verify_paddle = paddle_evidence.enabled()
    if require_paddle and not verify_paddle:
        raise RuntimeError('PaddleOCR runtime is not configured (set PADDLE_LOCAL_PYTHON and '
                           'PADDLE_LOCAL_MODELS, or pass --allow-no-paddle for non-Paddle images)')
    subprocess.run([shutil.which('tesseract') or 'tesseract', '--version'], check=True, stdout=subprocess.DEVNULL)
    first, second = 'BKX2a47280361597', 'BKS1a36270581493'
    back = 'BKX019876543210002'
    cases = {
        'legacy-mpo': dict(photos=[about(first, model=True)], serial=first),
        'about': dict(photos=[about(first)], serial=first),
        'small-rotated': dict(photos=[about(second, small=True)], serial=second),
        'wide-label': dict(photos=[wide_label('GDX019876543210003')],serial='GDX019876543210003',barcode=True),
        'barcode': dict(photos=[label(back, 108)], serial=back, barcode=True),
        'same-device': dict(photos=[about('GDX1b63872590184'), label('GDX1b63872590184', 0)], serial='GDX1b63872590184', manual=True),
        'different-devices': dict(photos=[about('BKS2a85723619043'), label(back, 0)], conflict=True),
        'body-store-order': dict(body='Order #IKA573914 confirmed', order='IKA573914'),
        'body-order': dict(body='Amazon Order # 112-3279451-9021456. Can you help?', order='112-3279451-9021456'),
        'broken-photo': dict(body='Order #IKA640589. Please help.', photos=[b'corrupt image'], order='IKA640589'),
        'manual-reopen': dict(subject='Speaker assistance', body='SN: BKX2a65498723016. Order #IKA734589',
                              serial='BKX2a65498723016', order='IKA734589', manual=True),
        'ambiguous-orders': dict(body='Please compare order #IKA478627 and order #IKA921857.'),
        'serial-in-subject': dict(subject='SN: GDS02b38792156432', serial='GDS02b38792156432'),
        'no-identifiers': dict(body='MAC: 22:11:33:AA:BB:CC. App version 5.2.1.',
                               photos=[jpeg(Image.new('RGB', (560,320), '#cccccc'))]),
    }
    failures = []
    actual_infer = paddle_evidence.infer
    calls = Counter()

    def trace_infer(data, branch):
        result = actual_infer(data, branch)
        if branch=='pair':
            for key in result:
                calls[(data, key)] += 1
        else:
            calls[(data, branch)] += 1
        return result
    fake = SimpleNamespace(generate_with_tools=select_current_facts)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://testserver',
                                 headers={'x-cron-secret':os.environ['CRON_SHARED_SECRET']}) as client:
        with patch('app.inquiry_resolution.build_llm_provider', return_value=fake), \
                patch.object(paddle_evidence, 'infer', side_effect=trace_infer):
            for case, params in cases.items():
                try:
                    started=time.monotonic()
                    calls.clear()
                    await exercise(client, mail_sync.store(), case, verify_paddle=verify_paddle, **params)
                    if verify_paddle and case != 'broken-photo':
                        expected = Counter((data, branch) for data in params.get('photos', [])
                                           for branch in ('text', 'layout'))
                        if case == 'same-device':
                            expected += expected
                        if calls != expected:
                            raise ValueError('unexpected per-image inference count')
                except Exception as exc:
                    failures.append(case)
                    print('FAIL', case, type(exc).__name__, str(exc)[:160], flush=True)
                else:
                    print('PASS', case, 'processor calls:', sum(calls.values()), 'duration', round(time.monotonic()-started,2), flush=True)
    if failures:
        raise SystemExit('Recognition regression: ' + ', '.join(failures))
    print('RECOGNITION_OK', VERSION, flush=True)


if __name__ == '__main__':
    asyncio.run(run())
