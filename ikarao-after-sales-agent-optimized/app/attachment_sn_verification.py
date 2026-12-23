"""Resolve a ticket's device serial from the persisted reading of its actual customer photo."""
from app import sn_device


def observation(view, inquiry, profile, turns):
    """Return (one source-bound serial, conflict). OCR quality is not a field admission rule."""
    from app.customer_inquiry import clean, presales_inquiry
    from app.company_device_lookup import registry_key
    from app.image_evidence import INSTRUCTION, is_image

    mid = inquiry.get('latest_message_id')
    if not turns or not mid or turns[-1].get('id') != mid:
        return None, False
    source = profile.get('sources', {}).get('serial_number', {})
    manual = inquiry.get('sn_manual')
    # A sourced lock belongs to the edited message, even during a stale lookup.
    if source.get('method') == 'manual' and source.get('thread_id') == view['thread_id']:
        edited_mid = source.get('message_id')
        if edited_mid == mid or (not edited_mid and manual is not False):
            return None, False
    if not source and (manual is True or 'serial_number' in profile.get('locked_fields', [])):
        return None, False
    turn = turns[-1]
    if presales_inquiry(turn):
        return None, False
    models = inquiry.get('models', [])
    if (len(models) > 1 or inquiry.get('sn_conflict') or inquiry.get('status') == 'comparison'
            or sn_device.multiple_devices(clean(turn.get('body','')))):
        return None, False

    files = turn.get('attachments') or []
    observed = {}
    for row in view.get('attachment_readings') or []:
        index = row.get('index')
        if (row.get('thread_id',view['thread_id']) != view['thread_id'] or row.get('message_id') != mid or
                row.get('status') != 'read' or type(index) is not int or not 0 <= index < len(files)):
            continue
        file = files[index]
        if not isinstance(file,dict) or not is_image(file) or not file.get('filename') or file['filename'] != row.get('filename'):
            continue
        item = row.get('image_evidence') or {}
        if (item.get('message_id',mid) != mid or item.get('index',index) != index or
                item.get('filename',file['filename']) != file['filename']):
            continue
        if row.get('barcode_conflict') or row.get('serial_conflict'):
            return None, True
        facts = [*item.get('facts',[]), *item.get('candidates',[])]
        if not item:  # Older local OCR records can predate the structured image projection.
            facts = [dict(field='serial_number', value=match[0], method='ocr')
                     for match in sn_device.matches('\n'.join(line if not INSTRUCTION.search(line) else '[redacted]'
                         for line in (row.get('text') or '').splitlines()),complete=True)]
        for fact in facts:
            value = fact.get('value')
            if (fact.get('field') != 'serial_number' or fact.get('message_id',mid) != mid or
                    fact.get('index',index) != index or not isinstance(value,str) or
                    not sn_device.BARE_SERIAL.fullmatch(value)):
                continue
            hints = sn_device.hints(value, mid, 'attachment_ocr',serial_field=True)
            if models and hints and not sn_device.compatible(models[0], hints[0]['model']):
                return None, True
            observed.setdefault(registry_key(value), dict(value=value, message_id=mid, index=index,
                                attachment=file['filename'], thread_id=view['thread_id'], method='attachment_format',
                                reading_status='read', evidence_method=fact.get('method')))
    if len(observed)==1:
        return next(iter(observed.values())), False
    return None, len(observed)>1
