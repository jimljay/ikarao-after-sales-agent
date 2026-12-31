"""Offline language evidence for the supported workbench languages.

Only authored prose is scored. No network, training data, thread storage or
writes. Individual shared words (e.g. "die", "de", "en") cannot win a vote.
"""
import re
import unicodedata
from email.utils import parseaddr

from app.customer_inquiry import clean
from app.email_parser import parse_website_form_submission, is_website_support_form

_WORDS = {
    'nl': 'ik u uw wij we ze hij je jij jullie mijn ons onze mij dit deze dat die het een de en als aan van op bij met naar binnen uit om voor ook maar of niet geen meer nog wel nu weer wat wanneer waar hoe waarom wil graag heb hebt had heeft ben bent zijn is was kan kunt zal zou moet krijg krijgt gekregen gekocht nodig werkt lukt doet gaat staat zit blijft steeds kunnen helpen controleren proberen sturen ontvangen laten weten bedankt dankjewel beste groeten gelieve hoor horen niets zie zien lukt altijd opnieuw scherm laden laadt begrijpen bestelling verbinding apparaat bericht geluid fout aansluiting bijlage foto probleem gedaan fijn',
    'en': 'a an the my i you your we our me us it its he she is are am was were be being been have has had do does did will would should can could cannot may must not no never still now after before if for so as this these those that there here and or but with without in on to at of from when what which how why where all also again any then only once more during need want try check help tell let know send thanks thank please hello hi sorry glad serial number black color indicates appreciate welcome problem issue device screen sound working works work broken reset charging attached received yes',
    'de': 'der die das dem den des und oder mit für nicht kein keine noch auch aber auf von aus bei sich nach zu zum zur dass wenn ich du sie mein meine meinen meiner wir mir ihnen ihr ihre uns unser ist sind habe hat haben wird wurde war eine ein einen einem kann können könnten möchte funktioniert geht mehr wie was warum bitte fragen werden danke vielen guten tag hallo leider gerät prüfen helfen versuchen senden nachricht brauche hilfe ton bildschirm bleibt schwarz verbindung unterbrochen wiedergabe lädt',
    'fr': 'le la les un une des de du et en pour dans sur par avec sans que qui ce cette au aux je ai il elle ma mes mon vous votre vos nous notre j ne pas plus rien est suis avez avons pouvez pourriez peut quand comment pourquoi faire aider vérifier envoyer appareil fonctionne problème toujours encore bonjour merci désolé bien cordialement pièce jointe se coupe coupures écran connexion déconnecte lecture redémarre',
    'es': 'el la los las un una del al y es está que qué cómo para con sin en por se mi mis me su sus nos alegra haber podido ayudarte tengo quiero puedo puede podría podemos hay he ha no más todavía sigue funciona hacer ayudar enviar necesito pedido dispositivo problema gracias hola favor siento revisar adjunto buen días aplicación detiene cortes reproducción hice pruebas situación pantalla conexión reinicia',
    'it': 'il lo la le gli un una al del della di e per con che come questo io ho è sono si non mi mio mia nostro posso può potete avete vorrei fare aiutare inviare ancora più funziona dispositivo problema buongiorno grazie ciao prego allegato verificare messaggio',
    'pt': 'o a os as um uma do da de dos das ao e em que para por com sem no na meu minha seu sua não mais ainda está é tenho pode poderia posso gostaria fazer ajudar verificar enviar preciso funciona aparelho problema obrigado obrigada olá bom favor anexo mensagem vocês nós',
}
_WORDS = {k: frozenset(v.split()) for k, v in _WORDS.items()}
_STRONG = {
    'nl': 'bedankt dankjewel graag alsjeblieft alstublieft gelieve geen niet werkt lukt krijg ontvangen helaas',
    'de': 'danke dankeschön bitte funktioniert nicht leider können',
    'en': 'hello thanks please sorry cannot charging broken working',
    'fr': 'merci bonjour fonctionne désolé pourriez',
    'es': 'hola gracias necesito puedo quiero ayudar detiene reproducción',
    'it': 'grazie buongiorno ciao prego vorrei posso aiutare',
    'pt': 'olá obrigado obrigada não gostaria preciso',
}
_STRONG = {k: frozenset(v.split()) for k, v in _STRONG.items()}
_SHORT = {'thank you':'en','yes':'en','no':'en','hello':'en','cancel order':'en','cancel my order':'en','order cancellation':'en','vielen dank':'de',
          'dank u':'nl','dank je':'nl','dank je wel':'nl','dank u wel':'nl',
          'goedemorgen':'nl','graag gedaan':'nl','merci beaucoup':'fr','muchas gracias':'es',
          'sehr gerne':'de','avec plaisir':'fr','you re welcome':'en','ja danke':'de'}
_NOISE = re.compile(r"(?i)https?://\S+|\S+@\S+|\b(?:ikarao|break|shell|micbox|karafun|youtube|spotify|google play|app store|android|bluetooth|wi-?fi|hdmi|usb|amazon|shopify|paypal|ios|iphone|ipad|karaoke|mic mode|echo tab|smart tv|[a-z]*\d[\w-]*)\b")
_SIGNATURE = re.compile(r'(?im)^[ \t]*(?:met vriendelijke groet(?:en)?|vriendelijke groet(?:en)?|mit freundlichen grüßen|cordialement|saludos(?: cordiales)?|cordiali saluti|atenciosamente|с уважением|отправлено с моего [^\n]*|best regards|kind regards|regards|sincerely|sent from my [^\n]*|envoyé depuis yahoo mail pour iphone|verzonden vanaf [^\n]*|get outlook for [^\n]*)[!, .]*$')
_HISTORY = re.compile(r'(?im)^[ \t]*(?:Op [^\n]{1,260}(?:\n[^\n]{0,200})?(?:schreef\b[^\n]{0,200}|het volgende geschreven)\s*:|Van:[^\n]+\n\s*(?:Verzonden|Datum):|[- ]{2,}(?:oorspronkelijk bericht|ursprüngliche nachricht|message d.origine|mensaje original|messaggio originale|mensagem original)[ -]{2,}|you received a new message from your online store.s contact form\s*$)')
# Require a full date plus attribution. A date in a customer's account of a
# fault or an undated label with a colon is not a history boundary.
_DATED_HISTORY = re.compile(
    r'(?im)^[ \t]*(?:'
    r'\d{4}年[ \t]*\d{1,2}月[ \t]*\d{1,2}日[^\n]{0,260}?'
    r'(?:写道|寫道|<[^<>\s]+@[^<>\s]+>|のメッセージ)'
    r'|\d{4}년[ \t]*\d{1,2}월[ \t]*\d{1,2}일[^\n]{0,260}?님이[ \t]*작성'
    r')[ \t]*[:：][ \t]*$'
)


_RUSSIAN_HISTORY = re.compile(
    r"(?im)^[ \t]*(?:[- ]{2,}(?:исходное|пересылаемое) сообщение[- ]*|"
    r"от:[^\n]+\n[ \t]*(?:отправлено|дата):|"
    r"(?=[^\n]{0,230}(?:@|\d{1,2}[./]\d{1,2}|\d{4}))[^\n]{1,250}(?:писал(?:а|и)?|написал(?:а|и)?)[ \t]*:)")


def without_history(text):
    text = (text or '').replace('\r\n','\n')
    text = _RUSSIAN_HISTORY.split(text, 1)[0]
    return _DATED_HISTORY.split(_HISTORY.split(text, 1)[0], 1)[0]


_TOKEN = re.compile(r"[^\W\d_]+")
_SENTENCES = re.compile(r'[.!?。！？\n]+')


def prose(value):
    value = re.sub(r'(?i)\b[^\s/<>]+\.(?:jpe?g|png|gif|webp|pdf|mp4|mov|heic)\b', ' ', value or '')
    return _NOISE.sub(' ', unicodedata.normalize('NFKC', value)).strip()


def latin_vote(text):
    tokens = _TOKEN.findall(text.casefold())
    phrase = ' '.join(tokens)
    if phrase in _SHORT:
        return _SHORT[phrase]
    words = set(tokens)
    if not words:
        return ''
    scores = sorted(((len(words & vocab) + 2 * len(words & _STRONG[code]), code)
                     for code, vocab in _WORDS.items()), reverse=True)
    (top, code), (second, _) = scores[:2]
    if top >= 3 and top >= second + 2:
        return code
    if top >= 2 and second == 0:
        return code
    return ''


_RUSSIAN_WORDS = frozenset(
    "я мы вы вам ваш вы мне моё мой это что как когда куда можно пожалуйста спасибо здравствуйте "
    "привет добрый день вечер нет да ещё сейчас опять всегда иногда для если или уже при но "
    "не на по во из от за с её и в у он она они проблема работает работаете включается "
    "экран пустой пустая список страница исполнителя песни каталог перезагрузка серийный заказ номер видео звук приложение микрофон".split())
_RUSSIAN_SHORT = {'да', 'нет', 'хорошо', 'спасибо', 'здравствуйте', 'пожалуйста', 'привет'}


def russian_prose(text):
    words = re.findall(r"[а-яё]+", text.casefold())
    if not words or re.search("[іїєґўђјљњћџ]", text, re.I):
        return False
    if any(word in _RUSSIAN_SHORT for word in words):
        return True
    if re.search(r"\b(?:сломал(?:ся|ась|ось)|перезагру[жз]\w*|подскажите|включается|наушники|неисправ\w*|заряжается)\b", text, re.I):
        return True
    evidence = set(words) & _RUSSIAN_WORDS
    return bool(evidence and (len(evidence) >= 2 or len(words) >= 3 or words[0] in _RUSSIAN_SHORT))


def identify(text):
    text = prose(text)
    if russian_prose(text) and len(re.findall(r'[а-яё]', text, re.I)) >= len(re.findall(r'[a-z]', text, re.I)):
        return 'ru'
    if re.search('[ぁ-ヿ]', text):
        return 'ja'
    if re.search('[가-힣]', text):
        return 'ko'
    latin = re.findall(r"[A-Za-zÀ-ž]+", text)
    han = len(re.findall('[一-鿿]', text))
    western = latin_vote(' '.join(latin))
    if han and (not latin or han > 2 * len(latin)):
        return 'zh'
    return western


# Customer preferences must be in authored content, never in a forwarded
# receipt, UI setting, old support turn, email footer or product description.
_LANGUAGE_NAMES = {
    'english':'en','chinese':'zh','mandarin':'zh','中文':'zh','英文':'en','英语':'en',
    'dutch':'nl','nederlands':'nl','german':'de','deutsch':'de','french':'fr','français':'fr',
    'spanish':'es','español':'es','italian':'it','italiano':'it','portuguese':'pt','português':'pt',
    'russian':'ru','русски':'ru','английски':'en','немецки':'de','испански':'es','русском':'ru','俄语':'ru','俄文':'ru','английском':'en','немецком':'de','французском':'fr','испанском':'es','итальянском':'it','japanese':'ja','korean':'ko','日语':'ja','韩语':'ko','德语':'de','法语':'fr','西班牙语':'es','荷兰语':'nl',
    'anglais':'en','allemand':'de','espagnol':'es','italien':'it','portugais':'pt','néerlandais':'nl','chinois':'zh','russe':'ru','japonais':'ja','coréen':'ko',
    'englisch':'en','französisch':'fr','spanisch':'es','italienisch':'it','portugiesisch':'pt','niederländisch':'nl','russisch':'ru',
    'inglés':'en','francés':'fr','alemán':'de','holandés':'nl','ruso':'ru','japonés':'ja','portugués':'pt',
    'engels':'en','frans':'fr','duits':'de','spaans':'es','italiaans':'it','portugees':'pt',
    'inglese':'en','francese':'fr','tedesco':'de','spagnolo':'es','olandese':'nl','russo':'ru',
    'inglês':'en','francês':'fr','alemão':'de','espanhol':'es','holandês':'nl',
    '葡萄牙语':'pt','意大利语':'it','汉语':'zh','英語':'en','日本語':'ja','フランス語':'fr','한국어':'ko','영어':'en',
}
_REQUEST_LANGUAGE = re.compile(
    r"(?i)(?:^|[.!?。！？，,\n]\s*|\b(?:please|kindly|could you|can you|would you)\s+)"
    r"(?:please\s+)?(?:reply|respond|answer|write(?: back)?|email)(?:\s+to)?(?:\s+me)?\s+in\s+"
    r"([a-zÀ-ž]+)\b|(?:^|[。！？,，\n]\s*)(?:请|麻烦)?(?:使?用|以)([一-鿿]{2,5})(?:回答|回复|回信|答复)")
_LOCAL_REQUEST = re.compile(
    r"(?i)\b(?:"
    r"(?:répondez(?:-moi)?|(?:pourriez[- ]vous|pouvez[- ]vous|merci de|veuillez)\s+(?:me\s+répondre|répondre|m['’]écrire))\s+en"
    r"|(?:resp[oó]ndame|responda|conteste|(?:podr[ií]a(?:n)?|puede(?:n)?)\s+(?:responder(?:me)?|contestar(?:me)?))\s+en"
    r"|(?:antworten\s+sie(?:\s+mir)?|bitte\s+(?:mir\s+)?antworten)\s+(?:bitte\s+)?auf"
    r"|(?:reageer|antwoord|(?:kunt u|wilt u)\s+(?:antwoorden|reageren))\s+(?:alstublieft\s+)?in(?:\s+het)?"
    r"|(?:risponda|rispondetemi|(?:può|potrebbe|potete)\s+(?:rispondere|scrivermi))\s+in"
    r"|(?:responda(?:-me)?|(?:pode|poderia)\s+responder(?:-me)?)\s+em"
    r"|(?:ответьте|отвечайте|пишите|напишите)[, \t]+(?:мне\s+)?(?:пожалуйста[, \t]+)?(?:на|по-)"
    r")[- \t]*([a-zà-žа-яё]+)\b"
)
_EAST_ASIAN_REQUEST = re.compile(
    r"(日本語|英語|フランス語)で(?:ご)?(?:回答|返信)|"
    r"(한국어|영어)로\s*(?:답변|회신)"
)
_RECEIPT_START = re.compile(
    r'(?im)^[ \t]*(?:[-=]{3,}\s*(?:forwarded message|original message|原始邮件|转发邮件).*|begin forwarded message:|début du message transféré[ \t]*:.*|'
    r'(?:on|于) [^\n]{1,250}(?:wrote|写道)[:：]|'
    r'(?:订单摘要|订单概览|查看您的订单|感谢您的购买|order summary|view your order|thank you for your purchase)[!！:：.。 ]*|'
    r'(?:from|发件人)[:：][^\n]+\n[ \t]*(?:sent|date|发送时间|日期)[:：].*)$')


def authored_language_text(value):
    text = _RECEIPT_START.split(without_history(value),1)[0]
    return _SIGNATURE.split(text,1)[0]


_FRENCH_YAHOO_FORWARD = re.compile(
    r'(?i)^\s*envoyé depuis yahoo mail pour iphone\s*\n\s*début du message transféré[ \t]*:')


def _customer_samples(turns):
    """Walk backwards only within the same customer, excluding form labels and quotes."""
    identity = None
    for turn in reversed(turns or []):
        if (turn.get('is_support') or turn.get('role') in ('support','draft') or turn.get('is_draft')
                or turn.get('profile_file') or turn.get('profile_eligible') is False or turn.get('human_reply') is False):
            continue
        raw = (turn.get('body') or '').replace('\r\n','\n')
        headers = {'from':turn.get('sender') or turn.get('from',''), 'subject':turn.get('subject','')}
        gateway = is_website_support_form(headers)
        form = parse_website_form_submission(clean(raw)) if gateway else {}
        sender = (form.get('customer_email','') if gateway else parseaddr(headers['from'])[1]).casefold()
        if identity is not None and (identity != sender or (gateway and not sender)):
            break
        identity = sender
        raw = form.get('problem_description','') if gateway else raw
        # A forward with no new prose can supply a weak locale hint. Never
        # treat the forwarded body as a request or override same-buyer prose.
        hint = 'fr' if _FRENCH_YAHOO_FORWARD.match(raw) else ''
        raw = authored_language_text(raw)
        value = clean(raw)
        if not value and re.fullmatch(r'(?i)\s*(?:thank(?:s| you)|谢谢(?:您|你)?|多谢)[.!,！。 ]*\s*',raw):
            value = raw.strip()
        yield value, hint


def customer_samples(turns):
    for value, _ in _customer_samples(turns):
        yield value


def language_request(text):
    names = [match[1] or match[2] for match in _REQUEST_LANGUAGE.finditer(text)]
    names.extend(_LOCAL_REQUEST.findall(text))
    names.extend(match[1] or match[2] for match in _EAST_ASIAN_REQUEST.finditer(text))
    codes = {_LANGUAGE_NAMES.get(name.casefold()) for name in names} - {None}
    return next(iter(codes)) if len(codes) == 1 else ''


def customer_reply_preference(turns):
    sample = next(customer_samples(turns), '')
    return language_request(_WITHOUT_QUOTED_LABELS.sub(' ', sample))


# A file delivery can accompany an ongoing issue without switching its language.
# Match only the acknowledgement itself, so separate questions still count.
_MEDIA_NOTE = re.compile(
    r"(?i)(?:here (?:is|are)|i(?:\s+(?:have\s+)?|['’]ve\s+)attached|(?:please )?(?:see|find))\s+"
    r"(?:(?:the|my|a|an|some|two)\s+)?(?:photo|picture|image|video|screenshot|file)s?(?:\s+attached)?"
    r"|(?:voici|ci-joint)\s+(?:(?:la|le|les|une|un)\s+)?(?:photo|image|vid[ée]o|fichier)s?"
    r"|(?:hier is|hierbij)\s+(?:(?:de|het|een)\s+)?(?:foto|video|bestand)"
    r"|(?:anbei|hier ist)\s+(?:(?:das|die|der|ein|eine)\s+)?(?:foto|bild|video|datei)"
    r"|(?:adjunto|aquí (?:está|tiene))\s+(?:(?:el|la|una?)\s+)?(?:foto|imagen|video|archivo)"
)
_WITHOUT_QUOTED_LABELS = re.compile(r'["“«][^"”»\n]{1,100}["”»]')
_NEUTRAL_ANSWERS = {'ok', 'okay', 'yes', 'no'}


def customer_language(turns):
    fallback = ''
    for index, (sample, hint) in enumerate(_customer_samples(turns)):
        fallback = fallback or hint
        # Ignore English product/UI labels embedded in a substantive request.
        text = _WITHOUT_QUOTED_LABELS.sub(' ', sample)
        if index == 0:
            if requested := language_request(text):
                return requested
        # A greeting in another language is weaker evidence than the request.
        request = re.sub(r'(?i)^\s*(?:hi|hello|hallo|bonjour|hola|ciao|olá|beste|dear)(?: +(?:support|team|ikarao))*[ ,!:.\n]+', '', text)
        language = identify(request) or identify(text)
        weak_text = prose(request).casefold().strip(' .!')
        if weak_text in _NEUTRAL_ANSWERS or _MEDIA_NOTE.fullmatch(weak_text):
            fallback = fallback or language
            continue
        if language:
            return language
        # A short neutral update or an ambiguous greeting can inherit history.
        votes = {identify(part) for part in _SENTENCES.split(text) if len(part.split()) >= 3} - {''}
        if len(votes) == 1:
            return votes.pop()
    return fallback


def check_output(body, target):
    """Verify the outgoing text independently of the input, including minority sentences."""
    from app.mail_display import split_quoted_content, without_footer, DEFAULT_SIGNOFF
    authored = split_quoted_content(without_history(body))[0]
    text = prose(without_footer(authored, DEFAULT_SIGNOFF))
    if not text:
        return 'uncertain'
    if target != 'ru' and re.search(r'[\u0400-\u052f]{3,}',text):
        return 'mismatch' if russian_prose(text) else 'uncertain'
    if re.search(r'[\u0590-\u05ff\u0600-\u06ff\u0900-\u097f]{3,}',text):
        return 'uncertain'
    if target not in ('ja','zh') and re.search('[一-鿿]',text):
        return 'mismatch'
    if target != 'ja' and re.search('[ぁ-ヿ]',text):
        return 'mismatch'
    if target != 'ko' and re.search('[가-힣]',text):
        return 'mismatch'
    if target == 'ru' and not russian_prose(text):
        return 'mismatch' if identify(text) else 'uncertain'
    actual = identify(text)
    if actual and actual != target:
        return 'mismatch'
    for part in _SENTENCES.split(text):
        # Check foreign greetings even when attached to a longer sentence.
        greeting = re.match(r'(?i)^\s*(hello|bonjour|hola|ciao|olá|guten tag|goedemorgen)\b',part)
        if greeting and identify(greeting.group()) not in ('',target):
            return 'mismatch'
        other = identify(part)
        if other and other != target and not (target == 'ja' and other == 'zh'):
            return 'mismatch'
        if target in ('ja','ko','zh','ru'):
            latin = re.findall(r'[A-Za-zÀ-ž]+',part)
            if len(latin) >= 3 and latin_vote(' '.join(latin)):
                return 'mismatch'
    return 'match' if actual else 'uncertain'
