"""Resolve a ticket's device serial from the persisted reading of its actual customer photo."""
from app import sn_device


def observation(view, inquiry, profile, turns):
    """Return (one source-bound serial, conflict). OCR quality is not a field admission rule."""
    from app.customer_inquiry import clean, owned_support_turn, presales_inquiry
    from app.company_device_lookup import registry_key
    from app.image_evidence import INSTRUCTION, bound_images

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
    if presales_inquiry(turn) and not owned_support_turn(turn):
        return None, False
    models = inquiry.get('models', [])
    if (len(models) > 1 or inquiry.get('sn_conflict') or inquiry.get('status') == 'comparison'
            or sn_device.multiple_devices(clean(turn.get('body','')))):
        return None, False

    observed = {}
    for row,item in bound_images(view,turn):
        index = row['index']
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
                                attachment=row['filename'], thread_id=view['thread_id'], method='attachment_format',
                                reading_status='read', evidence_method=fact.get('method')))
    if len(observed)==1:
        return next(iter(observed.values())), False
    return None, len(observed)>1
