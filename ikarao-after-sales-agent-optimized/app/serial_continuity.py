"""Recover evidence for the same device when a customer's last turn is only an acknowledgement."""
import re

from app import sn_device

_SWITCH = re.compile(
    r'(?i)\b(?:second.hand|used unit|bought (?:it )?used|different|another|new|replacement)'
    r'\s+(?:unit|device|model|speaker|machine|karaoke system)\b'
    r'|\b(?:serial number|s/?n)\b.{0,45}\b(?:from|on) (?:the |its )?(?:shipping )?(?:box|packaging)\b'
    r'|二手|另一台|更换(?:设备|机器)|换新')
_POSSIBLE_REPLACEMENT = re.compile(
    r"(?i)\b(?:can|could|may|might|would) (?:be able to )?"
    r"(?:offer|arrange|consider|discuss|send|provide)\s+(?:(?:you|with|a|the|your)\s+)*$")
_ARRANGED_REPLACEMENT = re.compile(
    r"(?i)\b(?:arranged|scheduled|set up|created|ordered)\s+"
    r"(?:(?:you|a|an|the|your|new)\s+)*$")
_ACTUAL_REPLACEMENT = re.compile(
    r"(?i)\breplacement(?: (?:unit|machine|speaker|device))?\b[ \t]*"
    r"(?:(?:has|was|been|already)\s+){0,3}(?:shipped|sent|dispatched|delivered|arrived)\b"
    r"|\b(?:shipped|dispatched|sent|delivered|received)\s+"
    r"(?:(?:you|a|an|the|your|our|new)\s+)*replacement\b")
_ACK = re.compile(
    r"(?is)(?:[A-Za-z][A-Za-z' -]{0,25},\s*)?"
    r"(?:(?:I (?:am|[’']m) |I[’']m )?(?:so |very |really )?happy[,!. ]+)?"
    r"(?:thank you|thanks)(?: so much| very much)?"
    r"(?:[,!. ]+(?:thank you|thanks)(?: so much| very much)?)?"
    r"(?: for (?:all (?:your |the )?)?(?:your )?(?:[a-z]+ )?(?:help|support|reply|response|assistance|explanation|information|time|patience|efforts))?"
    r"(?:[,!. ]+(?:you too|much appreciated|happy holidays|merry christmas|have a great day))?"
    r"[!. ,😊☺️🙏]*")


def acknowledgement(body):
    from app.reply_quality import reply_text, thanks_only

    text = " ".join(reply_text(body).split())
    if thanks_only(text):
        return True
    if not text or len(text)>150 or '?' in text or '？' in text:
        return False
    if _ACK.fullmatch(text):
        return True
    # A short, explicitly happy thank-you and holiday greeting can carry the
    # prior case. Reject language that could introduce a request or another device.
    return (bool(re.fullmatch(
        r"(?is)(?:[A-Za-z][A-Za-z' -]{0,25},\s*)?I(?: am|[’']m) (?:so |very )?happy[,! .]+"
        r"(?:thank you|thanks)[,! .]+(?:thank you|thanks) for [a-z ]{3,45}[.! ]+"
        r"(?:happy holidays|merry christmas)[.! 😊☺️🙏]*",text))
        and not re.search(r"(?i)\b(?:but|need|want|send|replace|order|charge|refund|please|could|would|should)\b",text))



def scope(view, turns, inquiry, profile, mailbox, *, saved_subject=False):
    """Use only a continuous, single-customer portion of the current thread."""
    from app.customer_inquiry import _has_device_swap, _SERIAL_CORRECTION, clean
    from app.customer_profiles import _customer_email

    if len(turns)<2 or inquiry.get('sn_conflict') or inquiry.get('sn_manual'):
        return ()
    staff=profile.get('sources',{}).get('serial_number',{})
    if (staff.get('method')=='manual' and staff.get('thread_id')==view['thread_id']
            or 'serial_number' in profile.get('locked_fields',[])
            or len(inquiry.get('models',[]))>1 or inquiry.get('status')=='comparison'):
        return ()
    last=turns[-1]
    if (last.get('id')!=inquiry.get('latest_message_id') or last.get('attachments')
            or not acknowledgement(last.get('body',''))):
        return ()
    # Walk only the latest contiguous device discussion; don't cross a sender,
    # a request about a replacement/second device, or a corrected serial.
    turns=turns[-8:]
    first_id,wanted=turns[0].get('id'),_customer_email(last,mailbox)
    whole=view.get('turns',())
    start=next((i for i,t in enumerate(whole) if t.get('id')==first_id),len(whole))
    end=next((i for i,t in enumerate(whole) if t.get('id')==last.get('id')),len(whole))
    for t in whole[start:end+1]:
        author=_customer_email(t,mailbox)
        if author and author!=wanted:
            return ()
        text=clean(t.get('body',''))
        if _has_device_swap(text) or _SERIAL_CORRECTION.search(text):
            return ()
        for change in _SWITCH.finditer(text):
            clause=re.split(r'[.!?。！？\n]',text[:change.start()])[-1]
            support=not author and (t.get('is_support') or t.get('role')=='support')
            if not support or _ACTUAL_REPLACEMENT.search(text):
                return ()
            if _POSSIBLE_REPLACEMENT.search(clause):
                continue
            # A service arrangement without evidence of shipment/receipt is
            # eligible only for reading a previously stored exact binding.
            if not (saved_subject and _ARRANGED_REPLACEMENT.search(clause)):
                return ()
    return turns


def _strict_serial(value):
    return bool(sn_device.BARE_SERIAL.fullmatch(value))


def body_serials(turn):
    from app.customer_inquiry import clean, external_serial_example

    body=clean(turn.get('body',''))
    return {m[0] for m in sn_device.matches(body,complete=True)
            if _strict_serial(m[0]) and not external_serial_example(turn,m[0])}


def photo_serials(view,turn):
    from app.image_evidence import bound_images

    for row,image in bound_images(view,turn):
        if row.get('barcode_conflict') or row.get('serial_conflict'):
            yield None
            continue
        for fact in image.get('facts',()):
            value=fact.get('value','')
            if (fact.get('field')=='serial_number' and fact.get('method') in ('ocr','barcode')
                    and fact.get('message_id',turn['id'])==turn['id'] and fact.get('index',row['index'])==row['index']
                    and _strict_serial(value)):
                yield {'value':value,'message_id':turn['id'],'index':row['index'],'attachment':row['filename']}
        # Older proven OCR may predate the structured evidence projection.
        if not image:
            bound={**view,'attachment_readings':[row]}
            for fact in sn_device.attachment_facts(bound,turn['id']):
                if _strict_serial(fact['value']):
                    yield {**fact,'index':row['index']}


def corroborated(view, turns, inquiry, profile, mailbox):
    """Require a written value and a trusted photo on the same older message."""
    from app.company_device_lookup import registry_key

    turns=scope(view,turns,inquiry,profile,mailbox)
    if not turns:
        return None
    values,confirmations=set(),{}
    for turn in turns[:-1]:
        authored={registry_key(sn):sn for sn in body_serials(turn)}
        values.update(authored)
        for photo in photo_serials(view,turn):
            if photo is None:
                return None
            key=registry_key(photo['value'])
            values.add(key)
            if key in authored:
                confirmations[key]={**photo,'value':authored[key],'thread_id':view['thread_id'],
                                    'method':'corroborated_prior_serial','current_message_id':turns[-1]['id']}
    if len(values)!=1 or len(confirmations)!=1:
        return None
    evidence=next(iter(confirmations.values()))
    models=inquiry.get('models',[])
    hints=sn_device.hints(evidence['value'],evidence['message_id'],'customer_mail',serial_field=True)
    if models and hints and not sn_device.compatible(models[0],hints[0]['model']):
        return None
    return evidence


def subject_values(view,turns,inquiry,profile,mailbox,email):
    """Possible old exact keys. By themselves these never establish a device."""
    from app.company_device_lookup import registry_key
    from app.customer_inquiry import external_serial_example, serial_subject

    turns=scope(view,turns,inquiry,profile,mailbox,saved_subject=True)
    if not turns:
        return ()
    values={}
    for turn in turns[:-1]:
        header=serial_subject(view,turn,mailbox,email,turns=turns)
        for match in sn_device.matches(header,complete=True):
            if _strict_serial(match[0]) and not external_serial_example({'body':header},match[0]):
                values.setdefault(registry_key(match[0]),set()).add(match[0])
    if len(values)!=1:
        return ()
    key,spellings=next(iter(values.items()))
    if any(registry_key(sn)!=key for turn in turns for sn in body_serials(turn)):
        return ()
    for turn in turns:
        if any(photo is None or registry_key(photo['value'])!=key for photo in photo_serials(view,turn)):
            return ()
    models=inquiry.get('models',[])
    if len(spellings)>4 or (models and any(
            not sn_device.compatible(models[0],hint['model']) for value in spellings
            for hint in sn_device.hints(value,'','customer_subject',serial_field=True))):
        return ()
    return sorted(spellings)
