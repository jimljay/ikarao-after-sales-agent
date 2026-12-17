"""A locally available, human-editable first reply for a selected customer turn."""
import re
from pathlib import Path

from app.reply_quality import target_language, thanks_only, THANKS_REPLIES
from app.customer_inquiry import clean

RECEIVED={
'en':"Thank you for your message. We've received your question and will check the details before advising you on the next step.",
'zh':'您好，已收到您的来信。谢谢您联系我们，我们会核对您提到的情况，再向您说明下一步可以怎么处理。',
'de':'Vielen Dank für Ihre Nachricht. Wir prüfen Ihre Angaben und melden uns mit dem nächsten Schritt bei Ihnen.',
'fr':'Merci pour votre message. Nous allons vérifier les éléments que vous nous avez transmis avant de vous indiquer la prochaine étape.',
'es':'Gracias por su mensaje. Revisaremos los detalles que nos ha enviado para indicarle el siguiente paso.',
'it':'Grazie per il messaggio. Verificheremo le informazioni che ci ha inviato prima di indicarle il prossimo passo.',
'pt':'Obrigado pela mensagem. Vamos verificar os detalhes que nos enviou para indicar o próximo passo.',
'nl':'Bedankt voor uw bericht. We bekijken de informatie die u hebt gedeeld en laten u weten wat de volgende stap is.',
'ja':'お問い合わせありがとうございます。いただいた内容を確認のうえ、次の対応についてご案内いたします。',
'ko':'문의해 주셔서 감사합니다. 보내 주신 내용을 확인한 뒤 다음 단계를 안내해 드리겠습니다.'}

# Historical client/server placeholders. Match the complete authored text only;
# the caller separately checks machine provenance and explicit human saves.
_LEGACY_BODIES = (*RECEIVED.values(),
    "Hello, Thank you for getting in touch with Ikarao Support. We’ve received your message and will review your question.",
    "Hi there, Thank you for reaching out to Ikarao Support. We have received your message and a specialist is currently reviewing your case. We will get back to you shortly. Best regards, Ikarao Customer Support",
    "Hi there, Thank you for contacting Ikarao Support. We have received your message and our team is reviewing the details right now. We will follow up with you as soon as possible. Best regards, Ikarao Customer Support")


def _normalized(body):
    return ' '.join(body.replace('’',"'").split()).casefold()


_GENERIC = {_normalized(body) for body in _LEGACY_BODIES}
_GENERIC.update(_normalized(body.removesuffix(' Best regards, Ikarao Customer Support')) for body in _LEGACY_BODIES)


def is_generic_reply(body):
    from app.mail_display import split_quoted_content
    return _normalized(split_quoted_content(body or '')[0]) in _GENERIC


SERIAL_PHOTO_ACK = {
    'ru': 'Спасибо за фотографию серийного номера. Мы проверим её с учётом описанной вами проблемы.',
    'en': "Thanks for sending the serial-number photo. We’ll review it alongside the issue you described.",
    'zh': '谢谢您补发序列号照片。我们会结合您之前描述的问题核对这张照片。',
    'de': 'Danke für das Foto der Seriennummer. Wir prüfen es zusammen mit dem von Ihnen beschriebenen Problem.',
    'fr': 'Merci pour la photo du numéro de série. Nous allons l’examiner en tenant compte du problème que vous avez décrit.',
    'es': 'Gracias por la foto del número de serie. La revisaremos junto con el problema que nos describió.',
    'it': 'Grazie per la foto del numero di serie. La esamineremo tenendo conto del problema che ci ha descritto.',
    'pt': 'Obrigado pela foto do número de série. Vamos analisá-la juntamente com o problema que descreveu.',
    'nl': 'Bedankt voor de foto van het serienummer. We bekijken die samen met het probleem dat u beschreef.',
    'ja': 'シリアル番号の写真をお送りいただきありがとうございます。先ほどお知らせいただいた症状と併せて確認いたします。',
    'ko': '일련번호 사진을 보내 주셔서 감사합니다. 말씀해 주신 문제와 함께 확인하겠습니다.',
}

_PHOTO = r"(?:(?:the|a|my) )?(?:photo(?:graph)?s?|pictures?|images?)"
_SERIAL = r"(?:(?:the|my|its|device['’]s) )?(?:serial number|S/?N)(?: label)?"
_SERIAL_PHOTO_STATEMENT = re.compile(
    rf"(?:(?:I(?: have|['’]ve)? (?:attached|included|sent)|here(?: is| are|['’]s)|attached (?:is|are)) "
    rf"{_PHOTO} (?:of|with|showing) {_SERIAL}|{_PHOTO} (?:of|with|showing) {_SERIAL} "
    rf"(?:(?:is|are) )?(?:attached|enclosed))[.!]?", re.I
)


def pending_serial_photo(view,last):
    """A narrow acknowledgment of a submitted file, never an OCR result."""
    if not _SERIAL_PHOTO_STATEMENT.fullmatch(clean(last.get('body',''))):
        return False
    mid = last.get('id')
    files = [*last.get('attachments',[])]
    readings = [r for r in view.get('attachment_readings',[]) if mid and r.get('message_id')==mid]
    files.extend(a for a in view.get('attachments',[]) if mid and a.get('message_id')==mid)
    images = [f for f in files + readings if f.get('mime_type','').startswith('image/')
              or Path(f.get('filename','')).suffix.lower() in {'.png','.jpg','.jpeg','.webp','.heic','.heif','.tif','.tiff','.bmp','.gif'}]
    if not images:
        return False
    # A successful OCR pass can still return no serial number, or have low
    # confidence. Such a pass cannot substantiate a customer-facing SN claim.
    from app.workbench_features import extract_candidates
    for reading in readings:
        confidence=reading.get('confidence')
        if (reading in images and reading.get('status')=='read' and
                isinstance(confidence,(int,float)) and confidence>=.85 and reading.get('text')):
            facts=extract_candidates({'turns':[{'body':reading['text']}]})
            if any(f['field']=='serial_number' for f in facts):
                return False
    return True


def serial_photo_reply(language, inquiry, view):
    reply = SERIAL_PHOTO_ACK[language]
    models = inquiry.get('models') or []
    if language != 'en' or len(models) != 1:
        return reply
    from app.customer_inquiry import MODEL
    model = models[0]
    if not MODEL.fullmatch(model):
        return reply
    # A short subject may describe the existing support question. Use it only
    # when the resolver and the cited customer message corroborate its topic.
    subject = re.sub(r'^(?:re:\s*)+', '', view.get('subject',''),flags=re.I).strip()
    source_ids = set(inquiry.get('source_message_ids',[]))
    cited_text = ' '.join(clean(t.get('body','')) for t in view.get('turns',[])
                          if t.get('id') in source_ids and t.get('role')!='support' and not t.get('is_support'))
    words = set(re.findall(r'[a-z]+',subject.lower())) - {'the','for','and','help','with','question','support','problem','issue','option','mode','tab'}
    if (re.fullmatch(r'[A-Za-z]+(?: [A-Za-z]+){0,4}',subject) and words and
        words.issubset(re.findall(r'[a-z]+',cited_text.lower())) and
        words.issubset(re.findall(r'[a-z]+',inquiry.get('issue','').lower()))):
        return f'Thanks for sending the serial-number photo. We’ll review it as we look into your “{subject}” question about the {model}.'
    return f'Thanks for sending the serial-number photo. We’ll review it to follow up on the issue you described with your {model}.'


def first_reply(view, explicit='auto'):
    turns=[t for t in view['turns'] if not t.get('is_support') and t.get('role')!='support']
    last=turns[-1]
    language=target_language(turns,explicit)
    if pending_serial_photo(view,last):reply=SERIAL_PHOTO_ACK[language]
    elif thanks_only(last.get('body','')):reply=THANKS_REPLIES[language]
    else:reply=''
    return {'body':reply,'language':language,'message_id':last.get('id',''),'thread_revision':view.get('thread_revision','')}
